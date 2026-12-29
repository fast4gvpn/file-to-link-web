# Hướng dẫn Deploy Online Lâu Dài (Miễn Phí, Lưu File Vĩnh Viễn)

Dự án đã được cấu hình sẵn `Dockerfile`, `render.yaml` và `railway.json` để deploy trực tuyến có HTTPS cố định.

---

## Bước 1: Deploy trang web lên Render (1-Click, Miễn phí)

1. Mở link sau (hoặc vào https://dashboard.render.com -> **New +** -> **Blueprint** và chọn repo `fast4gvpn/file-to-link-web`):
   - `https://render.com/deploy?repo=https://github.com/fast4gvpn/file-to-link-web`
2. Bấm **Apply** -> Render tự động build từ `Dockerfile` và cấp domain HTTPS vĩnh viễn dạng:
   - `https://file-to-link-web-xxxx.onrender.com`
3. Xem mật khẩu quản trị (`/admin`) trong mục **Environment** của service trên Render (`ADMIN_EMAIL` / `ADMIN_PASSWORD`), hoặc tự đặt lại theo ý muốn.

> Lưu ý: Nếu chưa gắn storage ngoài (`STORAGE_BACKEND=local`), gói Free của Render sẽ xóa ổ đĩa tạm khi container khởi động lại. Để **lưu file và link vĩnh viễn không bị mất**, làm thêm Bước 2 và Bước 3 bên dưới (đều miễn phí).

---

## Bước 2: Gắn Database vĩnh viễn (Neon PostgreSQL - Miễn phí)

1. Tạo tài khoản miễn phí tại https://neon.tech -> tạo 1 project mới -> copy **Connection string** (dạng `postgresql://user:pass@ep-xxx.aws.neon.tech/neondb?sslmode=require`).
2. Vào Render -> Service `file-to-link-web` -> **Environment** -> thêm biến:
   ```env
   DATABASE_URL=postgresql://user:pass@ep-xxx.aws.neon.tech/neondb?sslmode=require
   ```

---

## Bước 3: Gắn lưu trữ file vĩnh viễn (Cloudflare R2 - Miễn phí 10 GB, không giới hạn băng thông tải)

1. Vào https://dash.cloudflare.com -> **R2 Object Storage** -> **Create bucket** (ví dụ đặt tên `filelink`).
2. Vào **Manage R2 API Tokens** -> **Create API Token** (quyền *Object Read & Write* cho bucket `filelink`).
3. Lấy 4 thông số: Account ID, Access Key ID, Secret Access Key, Bucket Name.
4. Vào Render -> **Environment** -> thêm/cập nhật các biến sau rồi bấm **Save Changes**:
   ```env
   STORAGE_BACKEND=s3
   AWS_S3_ADDRESSING_STYLE=auto
   AWS_DEFAULT_REGION=auto
   AWS_ENDPOINT_URL=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
   AWS_S3_BUCKET_NAME=filelink
   AWS_ACCESS_KEY_ID=<ACCESS_KEY_ID>
   AWS_SECRET_ACCESS_KEY=<SECRET_ACCESS_KEY>
   ```
5. Nếu muốn bật thêm Telegram Bot song song với Web, thêm:
   ```env
   API_ID=12345678
   API_HASH=your_real_api_hash
   BOT_TOKEN=123456:ABC-your_real_bot_token
   ```

---

## Tùy chọn thay thế: Deploy lên Koyeb hoặc Railway

- **Koyeb (không tự ngủ như Render Free với gói paid/hoặc chạy Docker siêu nhanh)**:
  1. Vào https://app.koyeb.com -> **Create Web Service** -> **GitHub** -> chọn `fast4gvpn/file-to-link-web`.
  2. Builder chọn **Dockerfile**, Port `8000`, thêm các biến môi trường `DATABASE_URL` và `STORAGE_BACKEND=s3` (Cloudflare R2) ở trên -> **Deploy**.
- **Railway**:
  1. Vào https://railway.com/new -> **Deploy from GitHub repo** -> chọn `fast4gvpn/file-to-link-web`.
  2. Railway tự nhận `railway.json` và `Dockerfile`. Có thể thêm plugin **PostgreSQL** + **Railway Bucket** trực tiếp trên Railway chỉ với 1 click.
