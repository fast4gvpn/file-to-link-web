# Hướng dẫn vận hành TeleDrive (Lưu file trực tiếp lên Telegram Cloud)

**TeleDrive** sử dụng giao thức MTProto (Telethon) để lưu trực tiếp mọi tệp bạn tải lên vào tài khoản Telegram cá nhân (**Tin nhắn đã lưu - Saved Messages** hoặc kênh riêng tư của bạn):

- **Không tốn ổ cứng máy chủ**: Dữ liệu đi thẳng từ trình duyệt -> phân mảnh 8 MB -> đẩy trực tiếp từng phần 512 KB lên máy chủ Telegram.
- **Không giới hạn dung lượng tệp**: Tệp lớn hơn 1.5 GB được tự động tách thành nhiều tin nhắn liên tiếp trên Telegram; khi tải về hệ thống tự ghép luồng stream nguyên vẹn (hỗ trợ HTTP Range 206 cho IDM và tua video).
- **Bảo mật quyền upload**: Chỉ bạn (sau khi đăng nhập tài khoản Telegram tại `/login`) mới được tải lên, đổi kênh lưu trữ, duyệt tệp từ Telegram và quản trị `/admin`. Người nhận link chia sẻ (`/f/...` và `/file/...`) không cần đăng nhập vẫn tải bình thường.

---

## Cách đăng nhập và sử dụng lần đầu

1. Mở trang web của bạn -> bấm **Đăng nhập bằng tài khoản Telegram** (`/login`).
2. Lấy `API_ID` và `API_HASH` miễn phí tại https://my.telegram.org (**API development tools**) — hoặc lưu sẵn vào Render Environment (`API_ID`, `API_HASH`) để không phải nhập lại.
3. Nhập số điện thoại Telegram (ví dụ `+84912345678`) -> nhập mã OTP 5 số gửi về app Telegram -> nhập mật khẩu 2FA (nếu có).
4. Sau khi đăng nhập:
   - Kéo thả tệp bất kỳ để đẩy thẳng lên Telegram và lấy link tải.
   - Bấm **Đổi kênh lưu trữ** để chuyển giữa *Saved Messages* hoặc kênh riêng tư của bạn.
   - Bấm **Tải danh sách từ Telegram** để tạo link chia sẻ ngay từ các tệp đã gửi sẵn trong Telegram.

---

## Để không bị mất phiên đăng nhập & danh sách link khi Render khởi động lại

Vì file đã nằm an toàn vĩnh viễn trên Telegram, bạn chỉ cần thêm **1 biến `DATABASE_URL` từ Neon PostgreSQL (miễn phí vĩnh viễn tại https://neon.tech)** vào mục **Environment** trên Render để lưu vĩnh viễn phiên đăng nhập Telegram (`tg_accounts`) và danh sách link (`files`):

```env
DATABASE_URL=postgresql://user:password@ep-xxx.aws.neon.tech/neondb?sslmode=require
SESSION_SECRET=teledrive_secret_key_rat_dai_tren_32_ky_tu_9f4b2c7e1a8d
```

Không cần S3, không cần R2, không tốn ổ cứng trả phí.
