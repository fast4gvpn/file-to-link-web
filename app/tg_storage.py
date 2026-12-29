"""True TeleDrive MTProto storage engine powered by Telethon.

Supports:
- Web-based Telegram user login (phone -> OTP -> optional 2FA -> StringSession in DB)
- Zero-disk chunked upload directly to Telegram Saved Messages or a private channel
- Automatic multi-volume splitting (> 1.5 GiB per Telegram message) for unlimited file sizes
- Streaming downloads with exact HTTP Range (206) support across single or multi-volume files
- Browsing & importing existing files directly from the user's Telegram storage chat
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Optional

from telethon import TelegramClient
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from telethon.tl.functions.channels import CreateChannelRequest
from telethon.tl.functions.upload import SaveBigFilePartRequest, SaveFilePartRequest
from telethon.tl.types import (
    Channel,
    Chat,
    DocumentAttributeFilename,
    InputFile,
    InputFileBig,
)

from db.database import Database

log = logging.getLogger(__name__)

MIB = 1024 * 1024
MTPROTO_PART_SIZE = 512 * 1024  # 512 KiB (maximum MTProto part size)
CLIENT_CHUNK_SIZE = 8 * MIB     # 8 MiB per HTTP chunk (= 16 * 512 KiB, exact multiple)
VOLUME_MAX_BYTES = 1536 * MIB   # 1.5 GiB per Telegram message (safe under 2 GiB free limit)
BIG_FILE_THRESHOLD = 10 * MIB   # MTProto uses SaveBigFilePart above 10 MiB
UPLOAD_CONCURRENCY = 6
DOWNLOAD_REQUEST_SIZE = 1024 * 1024  # 1 MiB per MTProto download chunk for higher throughput


class TelegramAuthError(Exception):
    def __init__(self, message: str, status_code: int = 400, need_2fa: bool = False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.need_2fa = need_2fa


def _parse_chat_target(chat_id: Optional[str]) -> Any:
    if not chat_id or str(chat_id).strip().lower() == "me":
        return "me"
    raw = str(chat_id).strip()
    try:
        return int(raw)
    except ValueError:
        return raw


def _extract_media_info(msg) -> Optional[dict[str, Any]]:
    if not msg or not msg.media:
        return None
    if msg.document:
        doc = msg.document
        name = None
        for attr in doc.attributes or []:
            if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                name = attr.file_name
                break
        if not name:
            ext = ""
            if getattr(doc, "mime_type", None) and "/" in doc.mime_type:
                ext = "." + doc.mime_type.split("/")[-1].split(";")[0]
            name = f"telegram_{msg.id}{ext or '.bin'}"
        return {
            "message_id": msg.id,
            "name": name,
            "size": int(doc.size or 0),
            "date": msg.date.isoformat() if msg.date else None,
            "mime_type": getattr(doc, "mime_type", "application/octet-stream"),
        }
    if msg.photo:
        sizes = getattr(msg.photo, "sizes", None) or []
        best = 0
        for s in sizes:
            sz = getattr(s, "size", 0) or 0
            if sz > best:
                best = sz
        return {
            "message_id": msg.id,
            "name": f"photo_{msg.id}.jpg",
            "size": int(best),
            "date": msg.date.isoformat() if msg.date else None,
            "mime_type": "image/jpeg",
        }
    return None


class TelegramVolumeUploadState:
    """Streams 8 MiB browser chunks straight into Telegram MTProto parts with 0 disk usage."""

    def __init__(
        self,
        client: TelegramClient,
        account_id: int,
        storage_chat_id: str,
        filename: str,
        total_size: int,
    ):
        self.client = client
        self.account_id = account_id
        self.storage_chat_id = storage_chat_id
        self.filename = filename
        self.total_size = total_size
        self.volumes: list[dict[str, Any]] = []
        self.total_volumes = max(1, math.ceil(total_size / VOLUME_MAX_BYTES))
        self.current_vol_index = 0
        self.received_bytes = 0
        self._vol_file_id: Optional[int] = None
        self._vol_total_parts: int = 0
        self._vol_is_big: bool = False
        self._vol_bytes_expected: int = 0
        self._vol_bytes_sent: int = 0
        self._vol_part_index: int = 0
        self._tail_buffer = bytearray()
        self._sem = asyncio.Semaphore(UPLOAD_CONCURRENCY)
        self._start_next_volume()

    def _start_next_volume(self):
        remaining = self.total_size - self.received_bytes
        if remaining <= 0:
            self._vol_file_id = None
            return
        self._vol_bytes_expected = min(VOLUME_MAX_BYTES, remaining)
        self._vol_total_parts = max(1, math.ceil(self._vol_bytes_expected / MTPROTO_PART_SIZE))
        self._vol_is_big = self._vol_bytes_expected > BIG_FILE_THRESHOLD
        self._vol_file_id = random.getrandbits(63)
        self._vol_bytes_sent = 0
        self._vol_part_index = 0
        self._tail_buffer.clear()

    async def _send_mtproto_part(self, part_idx: int, chunk: bytes):
        async with self._sem:
            for attempt in range(4):
                try:
                    if self._vol_is_big:
                        req = SaveBigFilePartRequest(
                            file_id=self._vol_file_id,
                            file_part=part_idx,
                            file_total_parts=self._vol_total_parts,
                            bytes=chunk,
                        )
                    else:
                        req = SaveFilePartRequest(
                            file_id=self._vol_file_id,
                            file_part=part_idx,
                            bytes=chunk,
                        )
                    ok = await self.client(req)
                    if not ok:
                        raise RuntimeError("Telegram từ chối nhận phân mảnh dữ liệu.")
                    return
                except FloodWaitError as exc:
                    wait_s = min(int(exc.seconds) + 1, 30)
                    log.warning("Telegram FloodWait %ss during upload part %s", wait_s, part_idx)
                    await asyncio.sleep(wait_s)
                except Exception:
                    if attempt >= 3:
                        raise
                    await asyncio.sleep(0.6 * (attempt + 1))

    async def _flush_volume_to_message(self):
        if self._tail_buffer:
            part_bytes = bytes(self._tail_buffer)
            self._tail_buffer.clear()
            await self._send_mtproto_part(self._vol_part_index, part_bytes)
            self._vol_part_index += 1
            self._vol_bytes_sent += len(part_bytes)

        vol_num = self.current_vol_index + 1
        vol_name = (
            f"{self.filename}.part{vol_num:03d}"
            if self.total_volumes > 1
            else self.filename
        )
        if self._vol_is_big:
            input_file = InputFileBig(
                id=self._vol_file_id,
                parts=self._vol_part_index,
                name=vol_name,
            )
        else:
            input_file = InputFile(
                id=self._vol_file_id,
                parts=self._vol_part_index,
                name=vol_name,
                md5_checksum="",
            )

        caption = (
            f"TeleDrive | {self.filename} (Phần {vol_num}/{self.total_volumes})"
            if self.total_volumes > 1
            else f"TeleDrive | {self.filename}"
        )
        entity = _parse_chat_target(self.storage_chat_id)
        msg = await self.client.send_file(
            entity,
            input_file,
            caption=caption,
            force_document=True,
            attributes=[DocumentAttributeFilename(vol_name)],
        )
        chat_ref = self.storage_chat_id if self.storage_chat_id else "me"
        self.volumes.append(
            {
                "chat_id": str(chat_ref),
                "message_id": int(msg.id),
                "size": int(self._vol_bytes_sent),
            }
        )
        self.current_vol_index += 1
        self._start_next_volume()

    async def feed_chunk(self, data: bytes):
        offset = 0
        total_len = len(data)
        while offset < total_len:
            if self._vol_file_id is None:
                break
            vol_remaining = self._vol_bytes_expected - (self._vol_bytes_sent + len(self._tail_buffer))
            take = min(total_len - offset, vol_remaining)
            self._tail_buffer.extend(data[offset : offset + take])
            offset += take
            self.received_bytes += take

            tasks = []
            while len(self._tail_buffer) >= MTPROTO_PART_SIZE:
                part_bytes = bytes(self._tail_buffer[:MTPROTO_PART_SIZE])
                del self._tail_buffer[:MTPROTO_PART_SIZE]
                part_idx = self._vol_part_index
                self._vol_part_index += 1
                self._vol_bytes_sent += len(part_bytes)
                tasks.append(asyncio.create_task(self._send_mtproto_part(part_idx, part_bytes)))

            if tasks:
                await asyncio.gather(*tasks)

            if self._vol_bytes_sent + len(self._tail_buffer) >= self._vol_bytes_expected:
                await self._flush_volume_to_message()

    async def finalize(self) -> dict[str, Any]:
        if self._vol_file_id is not None and (self._vol_bytes_sent > 0 or len(self._tail_buffer) > 0):
            await self._flush_volume_to_message()
        if not self.volumes:
            raise RuntimeError("Không có dữ liệu nào được lưu lên Telegram.")
        return {
            "account_id": self.account_id,
            "volumes": self.volumes,
        }


class TelegramDriveManager:
    def __init__(self):
        self._clients: dict[int, TelegramClient] = {}
        self._pending_logins: dict[str, dict[str, Any]] = {}
        self._msg_cache: dict[tuple[int, str, int], tuple[Any, float]] = {}
        self._lock = asyncio.Lock()

    async def close_all(self):
        for pend in list(self._pending_logins.values()):
            try:
                await pend["client"].disconnect()
            except Exception:
                pass
        self._pending_logins.clear()
        for client in list(self._clients.values()):
            try:
                await client.disconnect()
            except Exception:
                pass
        self._clients.clear()

    async def get_account_row(self, account_id: Optional[int] = None) -> Optional[dict[str, Any]]:
        if account_id is not None:
            row = await Database.pool.fetchrow(
                "SELECT * FROM tg_accounts WHERE id=$1 AND is_active=TRUE",
                account_id,
            )
            return dict(row) if row else None
        row = await Database.pool.fetchrow(
            "SELECT * FROM tg_accounts WHERE role='admin' AND is_active=TRUE ORDER BY id DESC LIMIT 1"
        )
        return dict(row) if row else None

    async def get_admin_account_row(self) -> Optional[dict[str, Any]]:
        return await self.get_account_row(None)

    async def get_client(self, account_id: Optional[int] = None) -> tuple[TelegramClient, dict[str, Any]]:
        acc = await self.get_account_row(account_id)
        if not acc:
            raise TelegramAuthError("Chưa có tài khoản Telegram nào được đăng nhập.", 401)

        acc_id = int(acc["id"])
        async with self._lock:
            client = self._clients.get(acc_id)
            if client is None:
                client = TelegramClient(
                    StringSession(acc["session_string"]),
                    int(acc["api_id"]),
                    str(acc["api_hash"]),
                    device_model="TeleDrive Web",
                    system_version="Linux",
                    app_version="2.0",
                )
                await client.connect()
                if not await client.is_user_authorized():
                    await client.disconnect()
                    raise TelegramAuthError(
                        "Phiên đăng nhập Telegram đã hết hạn. Vui lòng đăng nhập lại.",
                        401,
                    )
                self._clients[acc_id] = client
            elif not client.is_connected():
                await client.connect()
        return client, acc

    async def send_login_code(self, api_id: int, api_hash: str, phone: str, role: str = "admin") -> str:
        phone_clean = phone.strip()
        if not phone_clean.startswith("+") or len(phone_clean) < 8:
            raise TelegramAuthError("Số điện thoại phải gồm mã quốc gia (ví dụ: +84912345678).")

        client = TelegramClient(
            StringSession(),
            int(api_id),
            api_hash.strip(),
            device_model="TeleDrive Web",
            system_version="Linux",
            app_version="2.0",
        )
        await client.connect()
        try:
            sent = await client.send_code_request(phone_clean)
        except PhoneNumberInvalidError as exc:
            await client.disconnect()
            raise TelegramAuthError("Số điện thoại Telegram không hợp lệ.") from exc
        except FloodWaitError as exc:
            await client.disconnect()
            raise TelegramAuthError(
                f"Telegram đang tạm giới hạn gửi mã. Vui lòng thử lại sau {exc.seconds} giây.",
                429,
            ) from exc
        except Exception as exc:
            await client.disconnect()
            raise TelegramAuthError(f"Không thể gửi mã xác thực: {exc}") from exc

        token = uuid.uuid4().hex
        self._pending_logins[token] = {
            "client": client,
            "api_id": int(api_id),
            "api_hash": api_hash.strip(),
            "phone": phone_clean,
            "role": "admin" if role == "admin" else "user",
            "phone_code_hash": sent.phone_code_hash,
            "created_at": time.monotonic(),
        }
        return token

    async def _finalize_login(self, token: str, pend: dict[str, Any]) -> dict[str, Any]:
        client: TelegramClient = pend["client"]
        me = await client.get_me()
        session_str = client.session.save()
        now = datetime.now(timezone.utc)
        user_id = int(me.id)
        username = getattr(me, "username", None) or ""
        first_name = " ".join(
            p for p in (getattr(me, "first_name", None), getattr(me, "last_name", None)) if p
        ).strip() or f"User {user_id}"
        role = pend.get("role", "user")

        existing = await Database.pool.fetchrow(
            "SELECT id, role FROM tg_accounts WHERE user_id=$1",
            user_id,
        )
        if existing:
            acc_id = int(existing["id"])
            # Never downgrade an existing admin account to user
            final_role = "admin" if (existing.get("role") == "admin" or role == "admin") else "user"
            await Database.pool.execute(
                """
                UPDATE tg_accounts
                SET phone=$1, username=$2, first_name=$3, api_id=$4, api_hash=$5,
                    session_string=$6, role=$7, is_active=TRUE
                WHERE id=$8
                """,
                pend["phone"],
                username,
                first_name,
                pend["api_id"],
                pend["api_hash"],
                session_str,
                final_role,
                acc_id,
            )
        else:
            row = await Database.pool.fetchrow(
                """
                INSERT INTO tg_accounts
                  (phone, user_id, username, first_name, api_id, api_hash, session_string,
                   storage_chat_id, storage_chat_title, user_storage_chat_id, user_storage_chat_title,
                   role, is_active, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7,
                        'me', 'Tin nhắn đã lưu (Saved Messages)',
                        'me', 'Tin nhắn đã lưu (Saved Messages)',
                        $8, TRUE, $9)
                RETURNING id
                """,
                pend["phone"],
                user_id,
                username,
                first_name,
                pend["api_id"],
                pend["api_hash"],
                session_str,
                role,
                now,
            )
            acc_id = int(row["id"])

        async with self._lock:
            old = self._clients.pop(acc_id, None)
            if old and old is not client:
                try:
                    await old.disconnect()
                except Exception:
                    pass
            self._clients[acc_id] = client

        self._pending_logins.pop(token, None)
        acc = await self.get_account_row(acc_id)
        return acc  # type: ignore[return-value]

    async def verify_login_code(self, token: str, code: str) -> dict[str, Any]:
        pend = self._pending_logins.get(token)
        if not pend:
            raise TelegramAuthError("Phiên đăng nhập đã hết hạn. Vui lòng gửi lại mã xác thực.", 400)

        code_clean = code.strip().replace(" ", "").replace("-", "")
        if not code_clean:
            raise TelegramAuthError("Vui lòng nhập mã xác thực.")

        client: TelegramClient = pend["client"]
        try:
            await client.sign_in(
                phone=pend["phone"],
                code=code_clean,
                phone_code_hash=pend["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            raise TelegramAuthError(
                "Tài khoản của bạn có bật xác thực 2 bước (2FA). Vui lòng nhập mật khẩu đám mây Telegram.",
                401,
                need_2fa=True,
            )
        except PhoneCodeInvalidError as exc:
            raise TelegramAuthError("Mã xác thực không chính xác. Vui lòng kiểm tra lại.") from exc
        except PhoneCodeExpiredError as exc:
            await client.disconnect()
            self._pending_logins.pop(token, None)
            raise TelegramAuthError("Mã xác thực đã hết hạn. Vui lòng gửi mã mới.") from exc
        except Exception as exc:
            raise TelegramAuthError(f"Đăng nhập thất bại: {exc}") from exc

        return await self._finalize_login(token, pend)

    async def verify_login_2fa(self, token: str, password: str) -> dict[str, Any]:
        pend = self._pending_logins.get(token)
        if not pend:
            raise TelegramAuthError("Phiên đăng nhập đã hết hạn. Vui lòng đăng nhập lại.", 400)
        if not password:
            raise TelegramAuthError("Vui lòng nhập mật khẩu 2FA.")

        client: TelegramClient = pend["client"]
        try:
            await client.sign_in(password=password)
        except PasswordHashInvalidError as exc:
            raise TelegramAuthError("Mật khẩu xác thực 2 bước (2FA) không đúng.") from exc
        except Exception as exc:
            raise TelegramAuthError(f"Xác thực 2FA thất bại: {exc}") from exc

        return await self._finalize_login(token, pend)

    async def logout_account(self, account_id: int):
        async with self._lock:
            client = self._clients.pop(account_id, None)
            if client:
                try:
                    await client.log_out()
                except Exception:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
        await Database.pool.execute(
            "UPDATE tg_accounts SET is_active=FALSE WHERE id=$1",
            account_id,
        )

    async def list_storage_targets(self, account_id: int) -> list[dict[str, str]]:
        client, _ = await self.get_client(account_id)
        targets = [
            {
                "id": "me",
                "title": "Tin nhắn đã lưu (Saved Messages)",
                "type": "saved",
            }
        ]
        async for dialog in client.iter_dialogs(limit=80):
            entity = dialog.entity
            if isinstance(entity, Channel):
                if getattr(entity, "creator", False) or (
                    getattr(entity, "admin_rights", None) and getattr(entity.admin_rights, "post_messages", False)
                ) or getattr(entity, "megagroup", False):
                    targets.append(
                        {
                            "id": str(dialog.id),
                            "title": dialog.name or f"Channel {dialog.id}",
                            "type": "channel" if getattr(entity, "broadcast", False) else "group",
                        }
                    )
            elif isinstance(entity, Chat):
                targets.append(
                    {
                        "id": str(dialog.id),
                        "title": dialog.name or f"Group {dialog.id}",
                        "type": "group",
                    }
                )
        return targets

    async def set_storage_target(self, account_id: int, chat_id: str, title: str, scope: str = "admin"):
        if scope == "user":
            await Database.pool.execute(
                "UPDATE tg_accounts SET user_storage_chat_id=$1, user_storage_chat_title=$2 WHERE id=$3",
                chat_id,
                title,
                account_id,
            )
        else:
            await Database.pool.execute(
                "UPDATE tg_accounts SET storage_chat_id=$1, storage_chat_title=$2 WHERE id=$3",
                chat_id,
                title,
                account_id,
            )

    async def create_private_channel(self, account_id: int, title: str, about: str = "Kho lưu trữ TeleDrive") -> dict[str, str]:
        client, _ = await self.get_client(account_id)
        clean_title = title.strip()[:80]
        if not clean_title:
            raise TelegramAuthError("Vui lòng nhập tên kênh Telegram.")
        try:
            updates = await client(
                CreateChannelRequest(
                    title=clean_title,
                    about=about,
                    broadcast=True,
                )
            )
            chat = updates.chats[0]
            # Telethon dialog ID for supergroups/channels is -100{channel_id}
            full_id = f"-100{chat.id}"
            return {"id": full_id, "title": chat.title, "type": "channel"}
        except FloodWaitError as exc:
            raise TelegramAuthError(f"Telegram đang giới hạn tạo kênh. Thử lại sau {exc.seconds} giây.", 429) from exc
        except Exception as exc:
            raise TelegramAuthError(f"Không thể tạo kênh mới trên Telegram: {exc}") from exc

    async def list_telegram_files(
        self, account_id: int, limit: int = 30, chat_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        client, acc = await self.get_client(account_id)
        target_chat = str(chat_id or acc.get("storage_chat_id") or "me")
        entity = _parse_chat_target(target_chat)
        results: list[dict[str, Any]] = []
        async for msg in client.iter_messages(entity, limit=limit * 3):
            info = _extract_media_info(msg)
            if info and info["size"] > 0:
                info["chat_id"] = target_chat
                results.append(info)
                if len(results) >= limit:
                    break
        return results

    async def create_volume_uploader(
        self, account_id: int, filename: str, total_size: int, space: str = "user"
    ) -> TelegramVolumeUploadState:
        client, acc = await self.get_client(account_id)
        if space == "user":
            storage_chat_id = str(acc.get("user_storage_chat_id") or acc.get("storage_chat_id") or "me")
        else:
            storage_chat_id = str(acc.get("storage_chat_id") or "me")
        return TelegramVolumeUploadState(
            client=client,
            account_id=int(acc["id"]),
            storage_chat_id=storage_chat_id,
            filename=filename,
            total_size=total_size,
        )

    async def _get_cached_message(self, client: TelegramClient, account_id: int, chat_id: str, message_id: int):
        cache_key = (account_id, str(chat_id), int(message_id))
        cached = self._msg_cache.get(cache_key)
        now = time.monotonic()
        if cached and cached[1] > now:
            return cached[0]
        entity = _parse_chat_target(chat_id)
        msg = await client.get_messages(entity, ids=int(message_id))
        if msg and msg.media:
            self._msg_cache[cache_key] = (msg, now + 600)
        return msg

    async def stream_manifest(
        self,
        manifest: dict[str, Any],
        start: int,
        end: int,
    ) -> AsyncIterator[bytes]:
        account_id = manifest.get("account_id")
        volumes = manifest.get("volumes") or []
        client, acc = await self.get_client(int(account_id) if account_id else None)
        acc_id = int(acc["id"])

        remaining = end - start + 1
        cursor = 0

        for vol in volumes:
            vol_size = int(vol["size"])
            vol_start_global = cursor
            vol_end_global = cursor + vol_size - 1
            cursor += vol_size

            if vol_end_global < start:
                continue
            if remaining <= 0 or vol_start_global > end:
                break

            local_start = max(0, start - vol_start_global)
            local_end = min(vol_size - 1, end - vol_start_global)
            need_from_vol = local_end - local_start + 1

            msg = await self._get_cached_message(
                client, acc_id, str(vol["chat_id"]), int(vol["message_id"])
            )
            if not msg or not msg.media:
                raise RuntimeError("Không tìm thấy tệp gốc trên Telegram (có thể tin nhắn đã bị xóa).")

            # Telethon iter_download requires offset to be a multiple of 4096
            aligned_offset = (local_start // 4096) * 4096
            skip_prefix = local_start - aligned_offset
            sent_from_vol = 0

            async for raw in client.iter_download(
                msg.media,
                offset=aligned_offset,
                request_size=DOWNLOAD_REQUEST_SIZE,
            ):
                if skip_prefix > 0:
                    if len(raw) <= skip_prefix:
                        skip_prefix -= len(raw)
                        continue
                    raw = raw[skip_prefix:]
                    skip_prefix = 0

                left = need_from_vol - sent_from_vol
                if left <= 0:
                    break
                if len(raw) > left:
                    raw = raw[:left]

                if raw:
                    yield raw
                    sent_from_vol += len(raw)
                    remaining -= len(raw)

                if sent_from_vol >= need_from_vol:
                    break

    async def delete_manifest(self, manifest_json: str):
        try:
            manifest = json.loads(manifest_json)
        except Exception:
            return
        account_id = manifest.get("account_id")
        volumes = manifest.get("volumes") or []
        if not volumes:
            return
        try:
            client, _ = await self.get_client(int(account_id) if account_id else None)
        except Exception:
            return
        by_chat: dict[str, list[int]] = {}
        for vol in volumes:
            by_chat.setdefault(str(vol["chat_id"]), []).append(int(vol["message_id"]))
        for chat_id, ids in by_chat.items():
            try:
                await client.delete_messages(_parse_chat_target(chat_id), ids)
            except Exception:
                log.warning("Could not delete Telegram message(s) %s in %s", ids, chat_id)


tg_drive = TelegramDriveManager()
