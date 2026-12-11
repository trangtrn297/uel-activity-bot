# UEL Activity Bot — Tự động săn Minigame & Điểm Rèn Luyện (ĐRL) UEL

Bot tự động quét các kênh thông tin của Trường Đại học Kinh tế - Luật (UEL), lọc bài viết **Minigame / Giveaway** và hoạt động **Cộng Điểm Rèn Luyện (ĐRL)** bằng từ khóa (có thể bật thêm Gemini AI), sau đó tự động đăng bài tổng hợp kèm link gốc lên **Fanpage Facebook riêng của bạn** để bạn nhận thông báo ngay trên điện thoại.

---

## Kiến trúc & Hoạt động

- **Chạy tự động trên GitHub Actions** mỗi 10 phút (`*/10 * * * *`) — không cần server riêng.
- **Lưu trạng thái bài đã xử lý** tại `state/seen_posts.json` để tránh đăng trùng và tự động dọn dẹp theo `state_retention_days` / `state_max_items`.
- **Hỗ trợ đa nguồn dữ liệu** cấu hình trong `config.json`:
  - **AppYouth UEL Official API (`type: "appyouth_uel"`)**: Quét danh sách sự kiện cộng ĐRL/CTXH từ cổng Tuổi trẻ UEL (`appyouth.uel.edu.vn`) mỗi 10 phút hoàn toàn miễn phí.
  - **Apify Facebook Pages Scraper (`type: "apify_facebook"`)**: Theo dõi sẵn **53 Fanpage** trường, Đoàn - Hội, Khoa và CLB UEL theo cơ chế xoay vòng lô (`batch_size`) tiết kiệm credit.
  - **Quét HTML công khai (`type: "html"`)**: Mặc định bật `uel.edu.vn`.
  - **RSS feed (`type: "rss"`)**: Tùy chọn dự phòng (RSS.app / FetchRSS / RSSHub).

---

## Hướng dẫn cài đặt từng bước

### Bước 1: Tạo Fanpage Facebook riêng & bật chuông thông báo

1. Đăng nhập tài khoản Facebook cá nhân của bạn và tạo một **Fanpage mới** (ví dụ: `Thông báo UEL của tôi`, có thể để tên/ảnh bất kỳ hoặc hạn chế đối tượng/không cần quảng bá).
2. Mở app **Facebook** trên điện thoại, truy cập Fanpage vừa tạo:
   - Nhấn **Theo dõi (Follow)** hoặc **Thích (Like)** Fanpage bằng nick cá nhân của bạn.
   - Bấm vào nút **Đang theo dõi (Following)** → chọn **Cài đặt theo dõi** → chuyển Bài viết sang **Yêu thích (Favorites)** và bật **Thông báo bài viết (Notifications → All/Standard)** để mỗi khi bot đăng bài mới lên Fanpage, điện thoại bạn sẽ nổ chuông thông báo ngay lập tức.

---

### Bước 2: Tạo Meta Developer App & lấy Token Fanpage không hết hạn

1. Truy cập [Meta for Developers](https://developers.facebook.com/) → **My Apps** → **Create App**:
   - Chọn loại app phù hợp (ví dụ **Other** → **Business**) để sử dụng Facebook Login / Graph API cho Page.
2. Trong App Dashboard, thêm sản phẩm **Facebook Login for Business** (hoặc dùng **Graph API Explorer** tại `https://developers.facebook.com/tools/explorer/`).
3. Trong **Graph API Explorer**:
   - Chọn App của bạn ở mục **Meta App**.
   - Tại **User or Page**, chọn **Get User Access Token** và tick các quyền:
     - `pages_show_list`
     - `pages_read_engagement`
     - `pages_manage_posts`
   - Nhấn **Generate Access Token** và xác nhận cấp quyền cho Fanpage bạn vừa tạo ở Bước 1.
   - Copy **Short-Lived User Access Token** vừa tạo.
4. Chạy script hỗ trợ đổi token ngay trên máy của bạn để lấy `FB_PAGE_ID` và **Page Access Token không hết hạn (Never-expiring)**:
   ```bash
   pip install -r requirements.txt
   python scripts/exchange_fb_token.py
   ```
   Làm theo hướng dẫn trên màn hình (nhập `App ID`, `App Secret` trong phần *App settings → Basic* của Meta App, và *Short-Lived User Token*). Script sẽ in ra `FB_PAGE_ID` và `FB_PAGE_ACCESS_TOKEN` để bạn lưu lại.

> **Bảo mật:** Tuyệt đối không commit `FB_PAGE_ACCESS_TOKEN`, `APIFY_TOKEN`, `GEMINI_API_KEY` hay file `.env` lên GitHub.

---

### Bước 3: Cấu hình nguồn tin, lọc hạn nộp & tối ưu 53 Fanpage UEL

Mặc định trong `config.json` đã cấu hình sẵn các nguồn trọng tâm cho sinh viên UEL:

1. **Kênh miễn phí AppYouth UEL (`appyouth_uel`) — quét 10 phút/lần không tốn credit:**
   - Nguồn `uel_appyouth_api` gọi trực tiếp API công khai của Cổng Hoạt động Tuổi trẻ UEL (`appyouth.uel.edu.vn`), tự động lấy điểm rèn luyện (`+ĐRL`), ngày CTXH, đơn vị tổ chức và hạn đăng ký (`end_time`).
   - Mặc định `skip_full: true` để bỏ qua các sự kiện đã đầy chỗ (`full`), kết thúc (`ended`) hoặc đã đóng (`closed`).
2. **Lọc hạn nộp (`deadline >= hôm nay`) & Xoay vòng theo lô (`batch_size`) cho 53 Fanpage:**
   - **Lọc hạn nộp thông minh:** Bot tự động loại bỏ bài viết đã hết hạn đăng ký (cả theo `end_time` từ AppYouth lẫn ngày hạn nộp trích xuất trong nội dung bài Facebook, bỏ qua các chuỗi dễ nhầm như `24/7` hay mốc kỷ niệm lịch sử). Những bài đăng từ vài ngày trước nhưng **vẫn còn hạn nộp trong tương lai** sẽ không bị bỏ sót bởi `max_post_age_hours`.
   - **Xoay vòng theo lô (`batch_size`):** 53 Fanpage được chia thành 2 nhóm trong `config.json`:
     - `uel_apify_priority` (11 page trọng điểm của Trường, Đoàn - Hội, CTXH, SV5T...): quét `batch_size: 4` page/lần mỗi `360` phút (6 giờ).
     - `uel_apify_clubs_faculties` (42 page Khoa, Liên chi hội & CLB): quét `batch_size: 6` page/lần mỗi `720` phút (12 giờ).
   - Con trỏ xoay vòng được lưu tại `source_cursors` trong `state/seen_posts.json`, giúp quét đều cả 53 page mà vẫn nằm gọn trong gói **Apify Free \$5/tháng** (cần thêm Secret `APIFY_TOKEN` ở Bước 4).
3. **Các phương án thay thế (khi muốn quét nhanh hơn hoặc hết credit Apify):**
   - **Đổi Apify Actor rẻ hơn:** Trong `config.json`, đổi `"actor_id": "apify~facebook-posts-scraper"` sang actor tiết kiệm hơn như `"scraper_one~facebook-posts-scraper"` (hỗ trợ sẵn qua trường `actor_id`).
   - **Dùng RSS miễn phí (RSSHub / FetchRSS / RSS.app):** Điền URL feed `.xml` vào các mục `uel_main_rss`, `uel_youth_rss` (hoặc thêm nguồn `type: "rss"` mới) và đặt `"enabled": true`.
   - **Bật Gemini AI lọc sâu:** Đổi `"gemini": { "enabled": true, "model": "gemini-2.5-flash" }` trong `config.json` và thêm Secret `GEMINI_API_KEY` để AI kiểm tra lại ngữ cảnh (còn mở đăng ký hay bài tổng kết/recap) và tóm tắt gọn gàng hơn.

---

### Bước 4: Đưa lên GitHub, thêm Secrets & chạy Bootstrap lần đầu

1. Push toàn bộ mã nguồn lên một repository GitHub của bạn.
2. Vào repo trên GitHub → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**, thêm các secrets sau:
   - `FB_PAGE_ID` *(bắt buộc)*: ID Fanpage riêng của bạn.
   - `FB_PAGE_ACCESS_TOKEN` *(bắt buộc)*: Page Access Token không hết hạn lấy ở Bước 2.
   - `APIFY_TOKEN` *(tùy chọn)*: Chỉ cần nếu bạn bật nguồn `apify_facebook`.
   - `GEMINI_API_KEY` *(tùy chọn)*: Chỉ cần nếu bạn bật `gemini.enabled: true`.
3. Kiểm tra quyền ghi của GitHub Actions (để bot commit `state/seen_posts.json`):
   - Workflow `.github/workflows/scan_uel.yml` đã khai báo `permissions: contents: write`. Nếu repo của bạn hạn chế quyền mặc định, vào **Settings → Actions → General → Workflow permissions** và chọn **Read and write permissions**.
4. **Chạy lần đầu ở chế độ `bootstrap: true` để tránh spam bài cũ:**
   - Vào tab **Actions** → chọn workflow **UEL Activity Bot (10m Scan)** → nhấn **Run workflow**.
   - Đặt `dry_run`: `false` và tick **`bootstrap`: `true`** → nhấn **Run workflow**.
   - Bot sẽ quét toàn bộ bài hiện có và lưu vào `state/seen_posts.json` **mà không đăng lên Fanpage**. Từ các lần chạy sau, chỉ bài mới xuất hiện mới được đăng!

---

### Bước 5: Lưu ý RẤT QUAN TRỌNG về lịch chạy 10 phút/lần (`*/10 * * * *`) trên GitHub Actions

1. **Repo Public vs Repo Private (Hạn mức phút chạy Actions):**
   - **Repo Public:** GitHub Actions chạy **miễn phí không giới hạn phút**, đồng thời **toàn bộ GitHub Secrets (`FB_PAGE_ID`, `FB_PAGE_ACCESS_TOKEN`, `APIFY_TOKEN`, `GEMINI_API_KEY`) vẫn được mã hóa & giấu kín hoàn toàn** (không ai xem được trong code hay logs). Do đó, nếu code/config không chứa thông tin bí mật cứng, **để Repo Public là cách tối ưu nhất để chạy 10 phút/lần 24/7 miễn phí**.
   - **Repo Private:** Gói GitHub Free chỉ có **2.000 phút/tháng**. Nếu chạy 10 phút/lần liên tục 24/7 (`~144 lần/ngày × 30 ngày × ~1 phút/lần ≈ 4.320 phút/tháng`), bạn **sẽ vượt hạn mức 2.000 phút/tháng**.
     - Nếu bắt buộc dùng Repo Private, hãy sửa biểu thức `cron` trong `.github/workflows/scan_uel.yml` để chỉ quét vào khung giờ ban ngày/tối (giờ Việt Nam UTC+7), ví dụ:
       ```yaml
       schedule:
         - cron: '*/10 0-16 * * *' # 07:00 - 23:59 giờ Việt Nam (UTC+7), ~102 lần/ngày
       ```
       Hoặc giãn chu kỳ lên `*/20 * * * *` / `*/30 * * * *` để nằm gọn trong 2.000 phút/tháng.
2. **Độ trễ hạ tầng của GitHub Actions `schedule`:**
   - Lịch `schedule` (`cron`) trên GitHub Actions có thể bị trễ từ vài phút đến ~10–15 phút vào các khung giờ cao điểm (đặc biệt là đầu giờ `:00`, `:30`). Đây là đặc thù chung của hạ tầng GitHub, không phải lỗi của bot.

---

## Chạy thử & Kiểm thử trên máy cá nhân

Sao chép `.env.example` thành `.env` (hoặc export biến môi trường) rồi chạy chế độ `DRY_RUN=true` để xem log phân loại bài mà không đăng lên Facebook hay sửa `state/seen_posts.json`:

```bash
cp .env.example .env
# Linux / macOS:
DRY_RUN=true python -m src.main
# Windows PowerShell:
$env:DRY_RUN="true"; python -m src.main
```

Chạy toàn bộ unit test:

```bash
python -m unittest discover -s tests -v
```
