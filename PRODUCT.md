# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

- **Primary user:** Sinh viên đại học tại Việt Nam (đa trường, đa ngành) đang trong giai đoạn ôn thi giữa kỳ và cuối kỳ cấp tốc (thường 1–14 ngày trước kỳ thi).
- **Job to be done:** Biến tài liệu học tập sẵn có (đề cương PDF, slide bài giảng, file câu hỏi `.txt/.md`) thành bài thi thử trắc nghiệm nhanh chóng, ôn luyện câu hay sai cho tới khi nhớ vững, và chia sẻ nhanh cho bạn bè cùng lớp ôn chung.
- **Secondary role:** Quản trị viên (chủ dự án) quản lý ngân hàng câu hỏi, nạp đề nhanh bằng AI, và theo dõi/duyệt đơn nâng cấp PRO.

## Product Purpose

ONTHIPRO (`https://onthipro.vercel.app`) giúp sinh viên ôn thi trắc nghiệm nhanh và hiệu quả hơn từ chính tài liệu môn học của mình, đồng thời tạo dòng doanh thu bền vững ở quy mô micro-SaaS với chi phí vận hành gần như bằng 0.

Thành công của sản phẩm được đo bằng:
- Sinh viên tải file PDF/đề cương lên và vào thi thử được trong vòng dưới 1 phút.
- Tỷ lệ chia sẻ link phòng thi (`/?deck=dk_xxxx`) vào nhóm lớp/Zalo để kéo người dùng mới tự nhiên (viral loop).
- Tỷ lệ chuyển đổi sang gói PRO (39.000đ / 30 ngày hoặc 79.000đ / 120 ngày) qua VietQR + SePay tự động.

## Positioning

Khác với chatbot AI chung chung (ChatGPT, NotebookLM) chỉ trả lời cá nhân rời rạc, và khác với kho đề tĩnh truyền thống đòi hỏi nhập tay: **1 sinh viên tải đề cương PDF lên → tạo ngay Phòng thi thử có chấm điểm server-side + 1 đường link chia sẻ cho cả lớp 50–100 người cùng thi + tự động gom câu làm sai sang Flashcard lặp lại ngắt quãng (Spaced Repetition)**.

## Operating Context

- **Môi trường sử dụng:** Trình duyệt máy tính và điện thoại di động (đặc biệt cao điểm vào các buổi tối trước ngày thi).
- **Tài liệu đầu vào thực tế:** File `.pdf` (giáo trình, slide, đề cương ôn tập tối đa 30 MB, trích xuất chữ ngay trên trình duyệt bằng `pdf.js`), file `.txt/.md`, hoặc văn bản dán trực tiếp.
- **Luồng thanh toán:** Quét mã VietQR (Techcombank `100920066969` — `NGUYEN MINH QUAN`) với mã đơn tự sinh `UETPROxxxxxx`; kích hoạt PRO tự động 24/7 qua Webhook SePay (`/api/billing/webhook`) hoặc duyệt thủ công 1 chạm trong Admin Panel.
- **Ngôn ngữ giao tiếp:** Tiếng Việt tự nhiên, gần gũi với sinh viên đại học Việt Nam.

## Capabilities and Constraints

- **Kiến trúc hiện tại:** Single-file frontend (`index.html` + Tailwind CDN + `pdf.js`) phục vụ trực tiếp bởi backend Python FastAPI (`main.py`), cơ sở dữ liệu MongoDB Atlas (`quizdb`), deploy tự động trên Vercel (`https://onthipro.vercel.app`).
- **Ràng buộc chi phí vận hành thấp (0đ/thấp):**
  - Chạy trên hạ tầng **Vercel + MongoDB Atlas Free (512 MB, giới hạn 500 connections)** → bắt buộc duy trì `maxPoolSize=5`, TTL indexes tự dọn log rác (`logs`, `choices`, `security_logs`), và xử lý trích xuất PDF phía client để không vượt giới hạn payload 4.5 MB của Vercel Serverless.
  - **Tắt gọi Gemini AI giải thích realtime ở phía sinh viên (`ENABLE_USER_AI=false`)** để không bao giờ dính lỗi 429 hết quota Free khi đông người dùng cùng lúc; phân tích Dashboard và phân tích hành vi thi dùng thuật toán server-side (0đ quota).
  - **Chỉ dùng Gemini AI khi tạo bộ đề từ PDF/văn bản** với 3 lớp bảo vệ chi phí: giới hạn tài khoản (`Free: 1 bộ/tháng tối đa 15 câu` + IP rate limit; `PRO: 15 bộ/tháng tối đa 40 câu`), cắt trần đầu vào `15.000` ký tự & `4096` output tokens, và cache SHA-256 chống tạo trùng file.
- **Phân quyền gói Free vs PRO:**
  - Free: học thử `15` câu đầu tiên mỗi môn học phần trong ngân hàng đề, làm không giới hạn bộ đề công khai/link chia sẻ, tạo `1` bộ đề từ PDF/tháng.
  - PRO (`39.000đ / 30 ngày`, `79.000đ / 120 ngày`): mở khóa 100% ngân hàng đề học phần, tạo `15` bộ đề từ PDF/tháng (tối đa 40 câu/bộ), đồng bộ tiến độ & ôn câu sai không giới hạn.

## Brand Commitments

- **Tên sản phẩm:** ONTHIPRO
- **Tên miền chính thức:** `https://onthipro.vercel.app`
- **Giọng điệu:** Thân thiện, rõ ràng, thực dụng, tập trung vào kết quả ôn thi và điểm số của sinh viên (không dùng ngôn ngữ kỹ thuật/hacker rườm rà hay cảnh báo dọa nạt ở trang chủ).

## Evidence on Hand

- Ngân hàng câu hỏi thật trong MongoDB `quizdb.questions` (`252` câu hỏi học phần hiện có).
- Hệ thống xác thực người dùng, chấm điểm server-side (`/api/grade-quiz`, `/api/decks/{deck_id}/grade`), Flashcard Spaced Repetition, Thống kê học tập, và thanh toán VietQR/SePay đã hoạt động thực tế.
- **Chưa có (không được tự bịa):** Đánh giá/testimonial người dùng thật, số lượng sinh viên đã sử dụng, hoặc danh sách đối tác trường đại học.

## Product Principles

1. **Tốc độ đến giá trị dưới 60 giây:** Khách vào trang chủ phải thấy ngay công cụ tạo đề từ PDF và kho đề để dùng thử, không bị chặn bởi tường đăng nhập ngay giây đầu tiên.
2. **An toàn chi phí là ưu tiên sống còn:** Mọi tính năng mới phải chịu tải tốt trên hạ tầng miễn phí/giá rẻ và không được mở lỗ hổng đốt quota API.
3. **1 người tạo, cả lớp hưởng lợi:** Luồng chia sẻ link phòng thi phải tối giản 1 chạm để tối ưu tăng trưởng tự nhiên và giảm chi phí AI trên mỗi người dùng.
4. **Trung thực dữ liệu:** Không hiển thị điểm số giả, trạng thái trống phải rõ ràng và minh bạch.
