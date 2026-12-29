# Hướng dẫn Deploy TeleDrive Online Lâu Dài (Miễn Phí, Lưu File Không Giới Hạn)

Dự án **TeleDrive** đã được cấu hình sẵn `Dockerfile`, `render.yaml` và `railway.json` với giao diện 100% tiếng Việt và cơ chế tải lên phân mảnh (Chunked Upload / S3 Multipart) không giới hạn dung lượng tệp.

---

## Bước 1: Deploy TeleDrive lên Render (1-Click)

1. Mở link sau và đăng nhập bằng GitHub:
   - `https://render.com/deploy?repo=https://github.com/fast4gvpn/file-to-link-web`
2. Bấm **Apply** -> Render tự build từ `Dockerfile` và cấp domain HTTPS cố định dạng `https://teledrive-xxxx.onrender.com`.
3. Nếu bạn đã tạo sẵn service tên `file-to-link-web` trước đó và muốn đổi tên URL thành `teledrive`:
   - Vào Render Dashboard -> chọn service -> **Settings** -> mục **Name** đổi thành `teledrive` (hoặc tạo Blueprint mới với tên `teledrive`).

---

## Bước 2: Gắn Database vĩnh viễn (Neon PostgreSQL - Miễn phí)

1. Tạo tài khoản tại https://neon.tech -> tạo project mới -> copy **Connection string**.
2. Vào Render -> **Environment** -> thêm:
   ```env
   DATABASE_URL=postgresql://user:pass@ep-xxx.aws.neon.tech/neondb?sslmode=require
   ```

---

## Bước 3: Gắn lưu trữ file vĩnh viễn & dung lượng lớn (Cloudflare R2 - Miễn phí 10 GB)

> Khi dùng gói Render Free, ổ đĩa cục bộ có giới hạn dung lượng tạm. Để tải lên tệp vài GB trở lên và lưu vĩnh viễn, hãy bật Cloudflare R2 (hệ thống sẽ đẩy thẳng từng phân mảnh 8 MB lên R2 bằng S3 Multipart mà không tốn ổ đĩa tạm của Render).

1. Vào https://dash.cloudflare.com -> **R2 Object Storage** -> **Create bucket** (ví dụ `teledrive`).
2. Vào **Manage R2 API Tokens** -> **Create API Token** (quyền *Object Read & Write*).
3. Vào Render -> **Environment** -> thêm các biến sau rồi bấm **Save Changes**:
   ```env
   STORAGE_BACKEND=s3
   AWS_S3_ADDRESSING_STYLE=auto
   AWS_DEFAULT_REGION=auto
   AWS_ENDPOINT_URL=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
   AWS_S3_BUCKET_NAME=teledrive
   AWS_ACCESS_KEY_ID=<ACCESS_KEY_ID>
   AWS_SECRET_ACCESS_KEY=<SECRET_ACCESS_KEY>
   ```
