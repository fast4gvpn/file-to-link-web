"""Remote URL & Google Drive File/Folder Transfer + Auto-Sync Engine.

Features:
- Auto-detects Google Drive folder links, Google Drive file links, and any direct HTTP/HTTPS URL
- Parses public Google Drive folders (with recursive subfolder traversal) without needing an API key
  (optionally uses GOOGLE_API_KEY when set for very large folders)
- Handles Google Drive large-file virus-scan confirmation forms automatically
- Streams downloaded bytes directly into Telegram MTProto Cloud (0 disk when size is known)
  or falls back safely to temporary file / local / S3 storage
- Background execution policy:
    * Admin & logged-in Telegram users: continues running in background even after closing browser
    * Anonymous guests: requires browser heartbeat every 5s (auto-cancels after 18s without heartbeat)
      and limits to 1 active job per IP to prevent abuse/spam
- Auto-Sync background loop: periodically checks watched Google Drive folders and syncs only newly added files
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from app.state import TEMP_PREFIX, UPLOAD_DIR, s3
from app.tg_storage import tg_drive
from config import AWS_S3_BUCKET_NAME, MAX_FILE_MB, STORAGE_BACKEND
from db.database import STORAGE_TARGET, Database, classify_filename

log = logging.getLogger(__name__)

MIB = 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
GUEST_HEARTBEAT_TIMEOUT_SEC = 18.0


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", (name or "")).strip()
    return cleaned if cleaned.strip(".") else ""


def _format_bytes(num: Optional[int]) -> str:
    size = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024.0
    return "0 B"


def detect_url_kind(url: str) -> tuple[str, Optional[str]]:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        raise ValueError("Đường dẫn phải bắt đầu bằng http:// hoặc https://")

    # Google Drive folder patterns
    m_folder = re.search(r"drive\.google\.com/(?:drive/(?:u/\d+/)?folders|folderview\?id=|embeddedfolderview\?id=)([A-Za-z0-9_-]{10,})", raw)
    if m_folder:
        return "gdrive_folder", m_folder.group(1)

    if "drive.google.com/drive/folders/" in raw:
        part = raw.split("drive.google.com/drive/folders/", 1)[1].split("?")[0].split("/")[0]
        if part:
            return "gdrive_folder", part

    # Google Drive file patterns
    m_file = re.search(r"drive\.google\.com/(?:file/d/|u/\d+/file/d/)([A-Za-z0-9_-]{10,})", raw)
    if m_file:
        return "gdrive_file", m_file.group(1)

    parsed = urlsplit(raw)
    if parsed.hostname and ("drive.google.com" in parsed.hostname or "drive.usercontent.google.com" in parsed.hostname):
        qs = parse_qs(parsed.query)
        if "id" in qs and qs["id"]:
            fid = qs["id"][0]
            if "folder" in parsed.path:
                return "gdrive_folder", fid
            return "gdrive_file", fid

    return "direct_url", None


def _filename_from_cd(header_val: str) -> str:
    if not header_val:
        return ""
    m_star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;\r\n]+)", header_val)
    if m_star:
        return _safe_filename(unquote(m_star.group(1).strip().strip('"')))
    m_plain = re.search(r'filename\s*=\s*"([^"]+)"', header_val)
    if m_plain:
        return _safe_filename(m_plain.group(1))
    m_bare = re.search(r"filename\s*=\s*([^;\r\n]+)", header_val)
    if m_bare:
        return _safe_filename(m_bare.group(1).strip().strip('"'))
    return ""


def _filename_from_url(url: str) -> str:
    path = unquote(urlsplit(url).path or "")
    base = path.rstrip("/").rsplit("/", 1)[-1] if "/" in path else path
    return _safe_filename(base)


async def list_gdrive_folder_entries(
    client: httpx.AsyncClient,
    folder_id: str,
    depth: int = 0,
    max_depth: int = 3,
    max_files: int = 200,
) -> tuple[str, list[dict[str, Any]]]:
    """List files inside a public Google Drive folder (supports subfolders)."""
    api_key = (os.getenv("GOOGLE_API_KEY") or "").strip()
    if api_key:
        return await _list_gdrive_folder_api(client, folder_id, api_key, depth, max_depth, max_files)

    url = f"https://drive.google.com/embeddedfolderview?id={folder_id}#list"
    resp = await client.get(url, follow_redirects=True)
    if resp.status_code != 200:
        raise RuntimeError(
            f"Không thể đọc thư mục Google Drive (HTTP {resp.status_code}). Hãy đảm bảo thư mục đang bật chia sẻ 'Bất kỳ ai có đường liên kết'."
        )
    text = resp.text

    title_m = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    folder_title = html.unescape(title_m.group(1)).strip() if title_m else f"Drive_{folder_id[:8]}"
    folder_title = re.sub(r"\s*-\s*Google Drive\s*$", "", folder_title, flags=re.IGNORECASE).strip() or f"Drive_{folder_id[:8]}"

    if "ServiceLogin" in str(resp.url) or "accounts.google.com" in str(resp.url):
        raise RuntimeError(
            "Thư mục Google Drive này đang ở chế độ riêng tư. Hãy bật chia sẻ công khai 'Bất kỳ ai có đường liên kết' trước."
        )

    items: list[dict[str, Any]] = []
    subfolders: list[tuple[str, str]] = []

    # Parse flip-entry blocks from embeddedfolderview
    entry_pattern = re.compile(
        r'<div[^>]+class="[^"]*flip-entry[^"]*"[^>]+id="entry-([A-Za-z0-9_-]+)"[^>]*>(.*?)</div>\s*</div>',
        re.IGNORECASE | re.DOTALL,
    )
    for match in entry_pattern.finditer(text):
        eid = match.group(1)
        block = match.group(2)
        name_m = re.search(r'class="flip-entry-title"[^>]*>(.*?)</div>', block, re.IGNORECASE | re.DOTALL)
        name = html.unescape(re.sub(r"<[^>]+>", "", name_m.group(1))).strip() if name_m else f"file_{eid}"
        if "/drive/folders/" in block or "/folderview" in block:
            subfolders.append((eid, name))
        else:
            items.append(
                {
                    "kind": "gdrive_file",
                    "drive_id": eid,
                    "url": f"https://drive.google.com/file/d/{eid}/view",
                    "name": _safe_filename(name) or f"drive_{eid}.bin",
                    "size": 0,
                    "key": f"gdrive:{eid}",
                }
            )
            if len(items) >= max_files:
                break

    # Fallback regex if Google slightly tweaks DOM structure
    if not items and not subfolders:
        seen = set()
        for m in re.finditer(
            r'href="https://drive\.google\.com/file/d/([A-Za-z0-9_-]{10,})/[^"]*"[^>]*>.*?(?:class="flip-entry-title"[^>]*>(.*?)</div>|title="([^"]+)")',
            text,
            re.IGNORECASE | re.DOTALL,
        ):
            eid = m.group(1)
            if eid in seen:
                continue
            seen.add(eid)
            raw_name = m.group(2) or m.group(3) or f"drive_{eid}"
            name = html.unescape(re.sub(r"<[^>]+>", "", raw_name)).strip()
            items.append(
                {
                    "kind": "gdrive_file",
                    "drive_id": eid,
                    "url": f"https://drive.google.com/file/d/{eid}/view",
                    "name": _safe_filename(name) or f"drive_{eid}.bin",
                    "size": 0,
                    "key": f"gdrive:{eid}",
                }
            )
            if len(items) >= max_files:
                break

    if depth < max_depth and len(items) < max_files:
        for sub_id, sub_name in subfolders:
            if len(items) >= max_files:
                break
            try:
                _, sub_items = await list_gdrive_folder_entries(
                    client, sub_id, depth=depth + 1, max_depth=max_depth, max_files=max_files - len(items)
                )
                for si in sub_items:
                    si["subfolder"] = sub_name
                    items.append(si)
            except Exception:
                log.warning("Skipping subfolder %s (%s)", sub_id, sub_name)

    return folder_title, items


async def _list_gdrive_folder_api(
    client: httpx.AsyncClient,
    folder_id: str,
    api_key: str,
    depth: int,
    max_depth: int,
    max_files: int,
) -> tuple[str, list[dict[str, Any]]]:
    meta_r = await client.get(
        f"https://www.googleapis.com/drive/v3/files/{folder_id}",
        params={"fields": "id,name", "key": api_key},
    )
    folder_title = meta_r.json().get("name", f"Drive_{folder_id[:8]}") if meta_r.status_code == 200 else f"Drive_{folder_id[:8]}"

    items: list[dict[str, Any]] = []
    subfolders: list[tuple[str, str]] = []
    page_token = None

    while len(items) < max_files:
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken, files(id, name, mimeType, size)",
            "pageSize": 100,
            "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        r = await client.get("https://www.googleapis.com/drive/v3/files", params=params)
        if r.status_code != 200:
            raise RuntimeError(f"Google Drive API lỗi HTTP {r.status_code}")
        data = r.json()
        for f in data.get("files", []):
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                subfolders.append((f["id"], f.get("name", "")))
            else:
                items.append(
                    {
                        "kind": "gdrive_file",
                        "drive_id": f["id"],
                        "url": f"https://drive.google.com/file/d/{f['id']}/view",
                        "name": _safe_filename(f.get("name", "")) or f"drive_{f['id']}.bin",
                        "size": int(f.get("size") or 0),
                        "key": f"gdrive:{f['id']}",
                    }
                )
        page_token = data.get("nextPageToken")
        if not page_token:
            break

    if depth < max_depth and len(items) < max_files:
        for sub_id, sub_name in subfolders:
            if len(items) >= max_files:
                break
            _, sub_items = await _list_gdrive_folder_api(
                client, sub_id, api_key, depth + 1, max_depth, max_files - len(items)
            )
            for si in sub_items:
                si["subfolder"] = sub_name
                items.append(si)

    return folder_title, items[:max_files]


async def _open_download_stream(
    client: httpx.AsyncClient,
    item: dict[str, Any],
) -> tuple[httpx.Response, str, int]:
    """Open an async streaming response for either a Google Drive file or any direct URL.

    Caller MUST close the returned response (`await resp.aclose()`).
    """
    if item["kind"] == "gdrive_file":
        fid = item["drive_id"]
        download_url = f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
        req = client.build_request("GET", download_url)
        resp = await client.send(req, stream=True, follow_redirects=True)

        ctype = (resp.headers.get("content-type") or "").lower()
        if resp.status_code == 200 and "text/html" in ctype and "attachment" not in (resp.headers.get("content-disposition") or "").lower():
            body = (await resp.aread()).decode("utf-8", errors="ignore")
            await resp.aclose()

            if "accounts.google.com" in str(resp.url) or "ServiceLogin" in body:
                raise RuntimeError("Tệp Google Drive đang để chế độ riêng tư (cần bật 'Bất kỳ ai có liên kết').")

            # Parse confirmation download form if Google asks for virus-scan confirmation
            action_m = re.search(r'<form[^>]+id="download-form"[^>]+action="([^"]+)"', body, re.IGNORECASE)
            if not action_m:
                action_m = re.search(r'<form[^>]+action="(https://drive\.usercontent\.google\.com/download[^"]*)"', body, re.IGNORECASE)
            if action_m:
                action_url = html.unescape(action_m.group(1))
                inputs = re.findall(r'<input[^>]+type="hidden"[^>]+name="([^"]+)"[^>]+value="([^"]*)"', body, re.IGNORECASE)
                params = {html.unescape(k): html.unescape(v) for k, v in inputs}
                req2 = client.build_request("GET", action_url, params=params)
                resp = await client.send(req2, stream=True, follow_redirects=True)
            else:
                raise RuntimeError("Không thể lấy luồng tải từ Google Drive (tệp có thể bị giới hạn quota hoặc bị xóa).")
    else:
        req = client.build_request("GET", item["url"])
        resp = await client.send(req, stream=True, follow_redirects=True)

    if resp.status_code >= 400:
        code = resp.status_code
        await resp.aclose()
        raise RuntimeError(f"Liên kết nguồn trả về lỗi HTTP {code}.")

    cd_name = _filename_from_cd(resp.headers.get("content-disposition", ""))
    final_name = cd_name or item.get("name") or _filename_from_url(str(resp.url)) or f"file_{uuid.uuid4().hex[:8]}.bin"
    final_name = _safe_filename(final_name) or f"file_{uuid.uuid4().hex[:8]}.bin"
    clen_raw = resp.headers.get("content-length")
    total_size = int(clen_raw) if (clen_raw and clen_raw.isdigit()) else int(item.get("size") or 0)
    return resp, final_name, total_size


class RemoteTransferManager:
    def __init__(self):
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()

    async def shutdown(self):
        for task in list(self._tasks.values()):
            task.cancel()
        for task in list(self._tasks.values()):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks.clear()

    def _serialize_job(self, job: dict[str, Any]) -> dict[str, Any]:
        return {
            "job_id": job["job_id"],
            "source_url": job["source_url"],
            "kind": job["kind"],
            "space": job["space"],
            "folder": job["folder"],
            "status": job["status"],  # queued | scanning | transferring | completed | failed | cancelled
            "background_allowed": job["background_allowed"],
            "current_file": job.get("current_file") or "",
            "completed_files": job["completed_files"],
            "total_files": job["total_files"],
            "downloaded_bytes": job["downloaded_bytes"],
            "total_bytes": job["total_bytes"],
            "downloaded_human": _format_bytes(job["downloaded_bytes"]),
            "total_human": _format_bytes(job["total_bytes"]) if job["total_bytes"] > 0 else "Đang tính...",
            "progress_pct": job["progress_pct"],
            "speed_bps": job["speed_bps"],
            "speed_human": f"{_format_bytes(job['speed_bps'])}/s" if job["speed_bps"] > 0 else "",
            "message": job.get("message") or "",
            "error": job.get("error") or "",
            "results": job["results"][-30:],
            "created_at": job["created_at"],
        }

    def list_jobs(
        self,
        *,
        is_admin: bool,
        space: str,
        owner_account_id: Optional[int],
        client_ip: str,
    ) -> list[dict[str, Any]]:
        out = []
        for job in sorted(self._jobs.values(), key=lambda j: j["created_ts"], reverse=True):
            if space == "admin":
                if not is_admin or job["space"] != "admin":
                    continue
            else:
                if job["space"] != "user":
                    continue
                if owner_account_id is not None:
                    if job.get("owner_account_id") != owner_account_id and job.get("client_ip") != client_ip:
                        continue
                elif not is_admin:
                    if job.get("client_ip") != client_ip:
                        continue
            out.append(self._serialize_job(job))
            if len(out) >= 25:
                break
        return out

    def heartbeat(self, job_id: str) -> Optional[dict[str, Any]]:
        job = self._jobs.get(job_id)
        if not job:
            return None
        job["last_heartbeat"] = time.monotonic()
        return self._serialize_job(job)

    def cancel_job(self, job_id: str, reason: str = "Đã hủy theo yêu cầu người dùng.") -> bool:
        job = self._jobs.get(job_id)
        if not job:
            return False
        job["cancel_reason"] = reason
        if job["status"] in {"queued", "scanning", "transferring"}:
            job["status"] = "cancelled"
            job["message"] = reason
        task = self._tasks.get(job_id)
        if task and not task.done():
            task.cancel()
        return True

    async def inspect_url(self, url: str) -> dict[str, Any]:
        kind, drive_id = detect_url_kind(url)
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=30.0) as client:
            if kind == "gdrive_folder" and drive_id:
                folder_title, items = await list_gdrive_folder_entries(client, drive_id, max_files=150)
                return {
                    "kind": "gdrive_folder",
                    "drive_id": drive_id,
                    "title": folder_title,
                    "total_files": len(items),
                    "files": [
                        {
                            "name": it["name"],
                            "size": it["size"],
                            "size_human": _format_bytes(it["size"]) if it["size"] else "Tự dò khi tải",
                            "drive_id": it["drive_id"],
                        }
                        for it in items[:50]
                    ],
                }
            if kind == "gdrive_file" and drive_id:
                resp, fname, fsize = await _open_download_stream(
                    client, {"kind": "gdrive_file", "drive_id": drive_id, "url": url, "name": ""}
                )
                await resp.aclose()
                return {
                    "kind": "gdrive_file",
                    "drive_id": drive_id,
                    "title": fname,
                    "total_files": 1,
                    "files": [
                        {
                            "name": fname,
                            "size": fsize,
                            "size_human": _format_bytes(fsize) if fsize else "Không rõ",
                            "drive_id": drive_id,
                        }
                    ],
                }

            # Direct HTTP/HTTPS URL
            resp, fname, fsize = await _open_download_stream(
                client, {"kind": "direct_url", "url": url, "name": ""}
            )
            await resp.aclose()
            return {
                "kind": "direct_url",
                "drive_id": None,
                "title": fname,
                "total_files": 1,
                "files": [
                    {
                        "name": fname,
                        "size": fsize,
                        "size_human": _format_bytes(fsize) if fsize else "Không rõ",
                    }
                ],
            }

    async def start_job(
        self,
        *,
        source_url: str,
        space: str,
        folder: str,
        ttl: int,
        is_public: bool,
        note: str,
        base_url: str,
        client_ip: str,
        is_admin: bool,
        tg_account: Optional[dict[str, Any]],
        owner_account_id: Optional[int],
        background_allowed: bool,
        watch_id: Optional[int] = None,
        skip_keys: Optional[set[str]] = None,
    ) -> dict[str, Any]:
        kind, drive_id = detect_url_kind(source_url)

        # Anti-spam for anonymous guests: max 1 active remote job per IP
        if not background_allowed:
            active_guest = [
                j
                for j in self._jobs.values()
                if not j["background_allowed"]
                and j["client_ip"] == client_ip
                and j["status"] in {"queued", "scanning", "transferring"}
            ]
            if active_guest:
                raise RuntimeError(
                    "Khách chưa đăng nhập chỉ được chạy 1 tiến trình chuyển link cùng lúc (hãy đợi xong hoặc đăng nhập Telegram để chạy nhiều tiến trình ngầm)."
                )

        job_id = uuid.uuid4().hex
        now = time.monotonic()
        job: dict[str, Any] = {
            "job_id": job_id,
            "source_url": source_url.strip(),
            "kind": kind,
            "drive_id": drive_id,
            "space": space,
            "folder": folder or "Mặc định",
            "ttl": ttl,
            "is_public": is_public,
            "note": note,
            "base_url": base_url,
            "client_ip": client_ip,
            "is_admin": is_admin,
            "tg_account": tg_account,
            "owner_account_id": owner_account_id,
            "background_allowed": background_allowed,
            "watch_id": watch_id,
            "skip_keys": set(skip_keys or ()),
            "status": "queued",
            "current_file": "",
            "completed_files": 0,
            "total_files": 1 if kind != "gdrive_folder" else 0,
            "downloaded_bytes": 0,
            "total_bytes": 0,
            "progress_pct": 0,
            "speed_bps": 0,
            "message": "Đang khởi tạo tiến trình...",
            "error": "",
            "results": [],
            "last_heartbeat": now,
            "created_ts": now,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "cancel_reason": "",
        }

        async with self._lock:
            # Prune old finished jobs (> 60)
            if len(self._jobs) > 60:
                finished = sorted(
                    [j for j in self._jobs.values() if j["status"] not in {"queued", "scanning", "transferring"}],
                    key=lambda x: x["created_ts"],
                )
                for old in finished[: max(0, len(self._jobs) - 45)]:
                    self._jobs.pop(old["job_id"], None)
            self._jobs[job_id] = job
            task = asyncio.create_task(self._run_job(job))
            self._tasks[job_id] = task
            task.add_done_callback(lambda _t, jid=job_id: self._tasks.pop(jid, None))

        return self._serialize_job(job)

    def _check_guest_alive(self, job: dict[str, Any]):
        if not job["background_allowed"]:
            if time.monotonic() - job["last_heartbeat"] > GUEST_HEARTBEAT_TIMEOUT_SEC:
                job["cancel_reason"] = "Người dùng đã đóng trang — đã tự hủy tiến trình để chống spam."
                raise asyncio.CancelledError(job["cancel_reason"])

    async def _transfer_one_item(
        self,
        client: httpx.AsyncClient,
        job: dict[str, Any],
        item: dict[str, Any],
        index: int,
        total_items: int,
    ) -> dict[str, Any]:
        self._check_guest_alive(job)
        job["status"] = "transferring"
        job["current_file"] = item.get("name") or item["url"]
        job["message"] = f"Đang kết nối tới nguồn ({index}/{total_items})..."
        job["downloaded_bytes"] = 0
        job["total_bytes"] = int(item.get("size") or 0)
        job["speed_bps"] = 0

        resp, filename, content_length = await _open_download_stream(client, item)
        try:
            job["current_file"] = filename
            job["total_bytes"] = content_length
            max_bytes = MAX_FILE_MB * MIB if MAX_FILE_MB is not None else None
            if max_bytes and content_length > max_bytes:
                raise RuntimeError(f"Tệp '{filename}' vượt giới hạn {MAX_FILE_MB} MB.")

            tg_account = job.get("tg_account")
            use_telegram = bool(tg_account)
            file_id = uuid.uuid4().hex
            started = time.monotonic()
            received = 0
            stored_path = ""
            backend = "telegram" if use_telegram else ("s3" if (STORAGE_BACKEND == "s3" and s3 is not None) else "local")
            target_id = "telegram:mtproto" if backend == "telegram" else STORAGE_TARGET

            if backend == "telegram" and content_length > 0:
                # Zero-disk direct streaming into Telegram MTProto!
                uploader = await tg_drive.create_volume_uploader(
                    int(tg_account["id"]), filename, content_length, space=job["space"]
                )
                job["message"] = f"Đang đẩy trực tiếp lên Telegram ({index}/{total_items}): {filename}"
                async for chunk in resp.aiter_bytes(chunk_size=512 * 1024):
                    self._check_guest_alive(job)
                    if not chunk:
                        continue
                    await uploader.feed_chunk(chunk)
                    received += len(chunk)
                    elapsed = max(0.2, time.monotonic() - started)
                    job["downloaded_bytes"] = received
                    job["speed_bps"] = int(received / elapsed)
                    if total_items == 1:
                        job["progress_pct"] = min(99, int((received / content_length) * 100))
                    else:
                        file_frac = min(1.0, received / content_length)
                        job["progress_pct"] = min(99, int(((index - 1 + file_frac) / total_items) * 100))
                manifest = await uploader.finalize()
                stored_path = json.dumps(manifest)
            else:
                # Stream to temp file (needed when remote Content-Length is unknown or backend is local/S3)
                UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=UPLOAD_DIR, prefix=TEMP_PREFIX) as tmpdir:
                    temp_path = Path(tmpdir) / "payload"
                    job["message"] = f"Đang tải từ nguồn ({index}/{total_items}): {filename}"
                    with open(temp_path, "wb") as out:
                        async for chunk in resp.aiter_bytes(chunk_size=512 * 1024):
                            self._check_guest_alive(job)
                            if not chunk:
                                continue
                            received += len(chunk)
                            if max_bytes and received > max_bytes:
                                raise RuntimeError(f"Tệp '{filename}' vượt giới hạn {MAX_FILE_MB} MB.")
                            await asyncio.to_thread(out.write, chunk)
                            elapsed = max(0.2, time.monotonic() - started)
                            job["downloaded_bytes"] = received
                            job["speed_bps"] = int(received / elapsed)
                            if content_length > 0:
                                file_frac = min(1.0, received / content_length)
                                job["progress_pct"] = min(95, int(((index - 1 + file_frac) / total_items) * 100))

                    if received <= 0:
                        raise RuntimeError(f"Tệp '{filename}' rỗng (0 byte).")

                    if backend == "telegram":
                        job["message"] = f"Đang đẩy lên Telegram ({index}/{total_items}): {filename}"
                        uploader = await tg_drive.create_volume_uploader(
                            int(tg_account["id"]), filename, received, space=job["space"]
                        )
                        with open(temp_path, "rb") as fh:
                            while True:
                                self._check_guest_alive(job)
                                buf = await asyncio.to_thread(fh.read, 4 * MIB)
                                if not buf:
                                    break
                                await uploader.feed_chunk(buf)
                        manifest = await uploader.finalize()
                        stored_path = json.dumps(manifest)
                    elif backend == "local":
                        key = uuid.uuid4().hex
                        stored_path = str(UPLOAD_DIR / key)
                        await asyncio.to_thread(os.replace, temp_path, stored_path)
                    else:
                        key = uuid.uuid4().hex
                        stored_path = key
                        await asyncio.to_thread(s3.upload_file, str(temp_path), AWS_S3_BUCKET_NAME, key)

            actual_size = received or content_length
            ttl = int(job["ttl"] or 0)
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl) if ttl > 0 else None
            created_at = datetime.now(timezone.utc)
            category = classify_filename(filename)
            target_folder = job["folder"] or "Mặc định"
            if item.get("subfolder") and job["space"] == "admin":
                target_folder = f"{target_folder}/{item['subfolder']}"[:60]

            await Database.pool.execute(
                """
                INSERT INTO files (file_id, path, backend, storage_target, name, file_size, expires_at, created_at,
                                   owner_account_id, space, folder, category, note, pinned, is_public)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, FALSE, $14)
                """,
                file_id,
                stored_path,
                backend,
                target_id,
                filename,
                actual_size,
                expires_at,
                created_at,
                job.get("owner_account_id"),
                job["space"],
                target_folder,
                category,
                job.get("note") or f"Đồng bộ từ nguồn: {job['kind']}",
                job["is_public"],
            )
            if job["space"] == "admin":
                await Database.pool.execute(
                    "INSERT INTO folders (space, name) VALUES ('admin', $1) ON CONFLICT (space, name) DO NOTHING",
                    target_folder,
                )

            base_url = job["base_url"]
            return {
                "file_id": file_id,
                "name": filename,
                "size_human": _format_bytes(actual_size),
                "category": category,
                "folder": target_folder,
                "backend": backend,
                "download_url": f"{base_url}/file/{file_id}",
                "share_url": f"{base_url}/f/{file_id}",
                "source_key": item.get("key") or "",
            }
        finally:
            await resp.aclose()

    async def _run_job(self, job: dict[str, Any]):
        try:
            async with httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=httpx.Timeout(connect=25.0, read=120.0, write=120.0, pool=30.0),
            ) as client:
                job["status"] = "scanning"
                job["message"] = "Đang phân tích đường dẫn nguồn..."
                self._check_guest_alive(job)

                items: list[dict[str, Any]] = []
                if job["kind"] == "gdrive_folder" and job["drive_id"]:
                    folder_title, found = await list_gdrive_folder_entries(client, job["drive_id"])
                    if job["folder"] in ("", "Mặc định") and job["space"] == "admin":
                        job["folder"] = _safe_filename(folder_title)[:60] or "Google Drive"
                    # Skip already synced Drive file IDs if part of an auto-sync watch
                    items = [it for it in found if it.get("key") not in job["skip_keys"]]
                    if not items:
                        job["status"] = "completed"
                        job["progress_pct"] = 100
                        job["message"] = (
                            "Thư mục không có tệp mới nào cần đồng bộ."
                            if job["skip_keys"]
                            else "Không tìm thấy tệp nào trong thư mục Google Drive (hãy kiểm tra quyền chia sẻ công khai)."
                        )
                        return
                elif job["kind"] == "gdrive_file" and job["drive_id"]:
                    items = [
                        {
                            "kind": "gdrive_file",
                            "drive_id": job["drive_id"],
                            "url": job["source_url"],
                            "name": "",
                            "size": 0,
                            "key": f"gdrive:{job['drive_id']}",
                        }
                    ]
                else:
                    items = [
                        {
                            "kind": "direct_url",
                            "url": job["source_url"],
                            "name": "",
                            "size": 0,
                            "key": f"url:{job['source_url']}",
                        }
                    ]

                job["total_files"] = len(items)
                synced_new_keys: list[str] = []

                for idx, item in enumerate(items, start=1):
                    self._check_guest_alive(job)
                    result = await self._transfer_one_item(client, job, item, idx, len(items))
                    job["results"].append(result)
                    job["completed_files"] = idx
                    job["progress_pct"] = int((idx / len(items)) * 100)
                    if result.get("source_key"):
                        synced_new_keys.append(result["source_key"])

                # Update auto-sync watch ledger if linked
                if job.get("watch_id") and synced_new_keys:
                    await self._record_watch_synced(int(job["watch_id"]), synced_new_keys)

                job["status"] = "completed"
                job["progress_pct"] = 100
                job["speed_bps"] = 0
                job["message"] = f"Hoàn tất đồng bộ {job['completed_files']}/{job['total_files']} tệp!"
        except asyncio.CancelledError:
            job["status"] = "cancelled"
            job["speed_bps"] = 0
            job["message"] = job.get("cancel_reason") or "Tiến trình đã bị hủy."
        except Exception as exc:
            log.exception("Remote transfer job %s failed", job["job_id"])
            job["status"] = "failed"
            job["speed_bps"] = 0
            job["error"] = str(exc)
            job["message"] = f"Lỗi: {exc}"
            if job.get("watch_id"):
                await Database.pool.execute(
                    "UPDATE sync_watches SET last_error=$1, last_checked_at=NOW() WHERE id=$2",
                    str(exc)[:300],
                    int(job["watch_id"]),
                )

    async def _record_watch_synced(self, watch_id: int, new_keys: list[str]):
        row = await Database.pool.fetchrow("SELECT synced_keys FROM sync_watches WHERE id=$1", watch_id)
        if not row:
            return
        try:
            existing = set(json.loads(row["synced_keys"] or "[]"))
        except Exception:
            existing = set()
        existing.update(new_keys)
        await Database.pool.execute(
            """
            UPDATE sync_watches
            SET synced_keys=$1, last_synced_count=$2, last_error='', last_checked_at=NOW()
            WHERE id=$3
            """,
            json.dumps(sorted(existing)),
            len(existing),
            watch_id,
        )

    async def trigger_watch_now(self, watch_id: int, base_url: str) -> Optional[dict[str, Any]]:
        row = await Database.pool.fetchrow("SELECT * FROM sync_watches WHERE id=$1", watch_id)
        if not row:
            return None
        w = dict(row)
        try:
            synced = set(json.loads(w.get("synced_keys") or "[]"))
        except Exception:
            synced = set()

        if w["space"] == "admin":
            tg_acc = await tg_drive.get_admin_account_row()
            owner_id = int(tg_acc["id"]) if tg_acc else None
        else:
            tg_acc = await tg_drive.get_account_row(w.get("owner_account_id"))
            owner_id = w.get("owner_account_id")

        await Database.pool.execute("UPDATE sync_watches SET last_checked_at=NOW() WHERE id=$1", watch_id)
        return await self.start_job(
            source_url=w["source_url"],
            space=w["space"],
            folder=w["target_folder"],
            ttl=0,
            is_public=bool(w.get("is_public", True)),
            note=f"Tự động đồng bộ Drive ({w.get('source_title') or w['drive_folder_id']})",
            base_url=base_url,
            client_ip="auto-sync",
            is_admin=(w["space"] == "admin"),
            tg_account=tg_acc,
            owner_account_id=owner_id,
            background_allowed=True,
            watch_id=watch_id,
            skip_keys=synced,
        )

    async def auto_sync_loop(self, default_base_url: str):
        while True:
            try:
                rows = await Database.pool.fetch("SELECT * FROM sync_watches WHERE enabled=TRUE")
                now_utc = datetime.now(timezone.utc)
                for row in rows:
                    w = dict(row)
                    wid = int(w["id"])
                    # Skip if a job for this watch is already running
                    already_running = any(
                        j.get("watch_id") == wid and j["status"] in {"queued", "scanning", "transferring"}
                        for j in self._jobs.values()
                    )
                    if already_running:
                        continue
                    last_chk = w.get("last_checked_at")
                    interval = max(5, int(w.get("interval_minutes") or 30))
                    if isinstance(last_chk, datetime):
                        if (now_utc - last_chk).total_seconds() < interval * 60:
                            continue
                    await self.trigger_watch_now(wid, default_base_url)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Auto-sync loop error")
            await asyncio.sleep(60)


remote_manager = RemoteTransferManager()
