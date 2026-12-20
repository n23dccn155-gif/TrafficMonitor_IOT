# Điều khiển đèn Arduino Uno từ web

Web Django và Uno giao tiếp qua cáp USB Serial ở 9600 baud. Arduino IDE chỉ dùng để **nạp sketch một lần**. Sau đó đóng Serial Monitor và Arduino IDE, chạy web để điều khiển.

## Nạp và kết nối

1. Giữ dây như mạch hiện tại: đường A đỏ/vàng/xanh ở D2/D3/D4; đường B đỏ/vàng/xanh ở D5/D6/D7. Mỗi LED cần điện trở hạn dòng và chung GND. Firmware giả định `HIGH` là sáng, giống sketch hiện tại.
2. Mở `arduino/traffic_signal/traffic_signal.ino` trong Arduino IDE, chọn **Arduino Uno** và đúng cổng COM, rồi bấm **Upload**. Đây là lần dùng IDE cần thiết để nạp chương trình nhận lệnh mới (hỗ trợ 6 thông số thời gian Xanh/Vàng/Đỏ độc lập cho Tuyến A và Tuyến B). Sau khi nạp, Uno tự chạy chu kỳ mặc định A(Xanh 5s, Vàng 2s, Đỏ 7s) và B(Đỏ 7s, Xanh 5s, Vàng 2s) kể cả khi chưa mở web.
3. Đóng **Serial Monitor/Serial Plotter** để giải phóng cổng COM. Cắm Uno vào cùng máy Windows đang chạy Django.
4. Chạy `run_web.bat` hoặc `.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000` trong thư mục dự án. Mở `http://127.0.0.1:8000/`.
5. Ở bảng **Đèn giao thông**, chọn cổng USB Serial của Uno (web sẽ gợi ý nếu tìm thấy; số COM thay đổi theo máy) và bấm **Kết nối**. Web sẽ gửi đủ 6 thông số xanh/vàng/đỏ độc lập hiện đang đặt (`AUTO <ag> <ay> <ar> <bg> <by> <br>`). Bấm **Áp dụng chu kỳ** để đổi thời gian; chuyển tab **Thủ công** rồi bấm bóng đèn để đổi pha. Khi chọn `ALL_YELLOW`, hai LED vàng nhấp nháy mỗi 500 ms và tạm ngưng xử lý vi phạm (khác với `BOTH_YELLOW` sáng tĩnh khi hai tuyến tự động cùng vào pha vàng).

Khi kết nối, Uno giữ nhịp độc lập cho từng tuyến bằng `millis()` và trả về pha cùng số mili giây còn lại riêng của A và B (`STATE <phase> <a_rem_ms> <b_rem_ms> <ag> <ay> <ar> <bg> <by> <br> <mode>`). Web đọc trạng thái đó để hiện đếm ngược riêng; API cũng chuyển pha thực tế vào luồng nhận diện trực tiếp. Bấm **Ngắt kết nối** sẽ yêu cầu Uno về cả hai đèn đỏ trước khi đóng cổng; đây là trạng thái dừng chủ động, muốn chạy lại hãy kết nối web và chọn Tự động hoặc bấm Reset trên Uno. Nếu mất USB, web báo lỗi và đánh dấu trạng thái đèn là chưa biết cho luồng nhận diện.

## Kiểm tra nhanh

- Nếu báo cổng đang bận, đóng Serial Monitor và các chương trình khác đang dùng COM, rồi thử lại.
- Nếu không biết số COM, xem **Tools → Port** trong Arduino IDE hoặc **Device Manager → Ports (COM & LPT)**. Đóng IDE trước khi kết nối web.
- Chọn cổng **USB Serial Device/Arduino Uno**, tránh chọn cổng **Standard Serial over Bluetooth link** nếu máy có cả hai.
- Nếu màu LED thực tế khác bảng web, kiểm tra lại dây D2–D7 và cực LED. Đừng đổi thứ tự chân trong web mà chưa đối chiếu mạch.
- MP4 mẫu chỉ dùng để xem trước và thử nhận diện/theo dõi xe. Đèn Uno chạy độc lập khi xem MP4; web không suy ra pha đèn của video đã ghi và không chấm vượt đèn đỏ trên video đó. Pha Uno được đưa vào luồng **camera trực tiếp**.

API USB chỉ nhận yêu cầu từ máy đang chạy Django. Để điều khiển qua mạng, cần thêm xác thực và cơ chế phân quyền trước khi mở endpoint ra ngoài.
