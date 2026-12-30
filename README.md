# Dual Bot Telegram (LC79 + BETVIP) — Thuần Bot Client

Chạy song song **2 bot Telegram độc lập** trong **1 lần deploy** (`main.py` tách 2 subprocess riêng, không chung state, không chung DB, không chung `Origin`/`Referer`).

## Biến môi trường
- `LC79_TOKEN` (hoặc `TOKEN`): Token Telegram cho **LC79** (`tele68.com`, `Origin: lc79b.bet`/`lc79c.vin`, `ns=/txmd5` & `/tx`, DB `lc79_bot.sqlite3`).
- `BETVIP_TOKEN`: Token Telegram cho **BETVIP** (`macminim6.online`, `Origin: https://play.betvip01.skin`, `ns=/`, DB `betvip_bot.sqlite3`).
- `ADMIN`: Telegram ID của Admin.

## Điểm mới
- Đã gỡ Xổ số (`/xs`, `/xsmb`, `/xsmt`, `/xsmn`), Auto Code / QR `5.555đ`, chụp web/Chromium, thuật toán nội bộ.
- UI card tinh chỉnh dạng `<blockquote>` gọn gàng, chữ đậm/nhạt/`<code>` rõ ràng.
- Tự trừ số dư ngay khi cược, đối chiếu `postBalance`, tự cộng thưởng tạm nếu thắng khi API chưa kịp cập nhật, và reload lại số dư thật khi qua phiên mới.
- Bắt buộc cài API dự đoán ngoài ở từng bot qua `/admin` → **🔗 Cài API** hoặc `/setapi <link>`.
