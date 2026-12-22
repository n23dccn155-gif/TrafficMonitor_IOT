# Điều khiển đèn Arduino Uno từ web

Web Django và Uno giao tiếp qua cáp USB Serial ở 9600 baud. Arduino IDE chỉ dùng để **nạp sketch một lần**. Sau đó đóng Serial Monitor và Arduino IDE, chạy web để điều khiển.

## Nạp và kết nối

1. Giữ dây như mạch hiện tại: đường A đỏ/vàng/xanh ở D2/D3/D4; đường B đỏ/vàng/xanh ở D5/D6/D7. Mỗi LED cần điện trở hạn dòng và chung GND. Firmware giả định `HIGH` là sáng, giống sketch hiện tại.
2. Mở `arduino/traffic_signal/traffic_signal.ino` trong Arduino IDE, chọn **Arduino Uno** và đúng cổng COM, rồi bấm **Upload**. Mặc định firmware chạy mỗi tuyến xanh 15 giây, vàng 3 giây và cả hai đỏ 2 giây sau mỗi pha vàng. Tổng chu kỳ là 40 giây.
3. Đóng **Serial Monitor/Serial Plotter** để giải phóng cổng COM. Cắm Uno vào cùng máy Windows đang chạy Django.
4. Chạy `run_web.bat` hoặc `.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000` trong thư mục dự án. Mở `http://127.0.0.1:8000/`.
5. Ở bảng **Đèn giao thông**, chọn cổng USB Serial của Uno và bấm **Kết nối**. Trong tab **Tự động**, chỉnh xanh, vàng và đỏ chung sau A, sau đó chỉnh ba giá trị tương ứng cho B. **Đỏ sau A** là thời gian cả hai tuyến đỏ sau khi A hết vàng. **Đỏ sau B** tương tự. Web tự tính tổng thời gian đỏ từng tuyến. Bấm **Áp Dụng Ngay** để áp dụng. Trong tab **Thủ công**, chế độ **Cả hai vàng** làm hai LED vàng nhấp nháy mỗi 500 ms. Khi đang giám sát camera trực tiếp, chế độ này tạm dừng xét luật và vẫn theo dõi xe.

Khi Uno tự chạy, firmware dùng một đồng hồ `millis()` cho cả chu kỳ A/B. Giao thức nhận `AUTO <xanhA> <vàngA> <đỏSauA> <xanhB> <vàngB> <đỏSauB> [CYCLE|NOW|RESET]` và trả về `STATE` gồm pha hiện tại, thời gian còn lại của hai tuyến, sáu thời lượng, chế độ và cờ cấu hình đang chờ.

Khi giám sát camera trực tiếp, Django lập lịch pha, dùng lịch đó để xét vượt đỏ và gửi từng pha cho Uno qua USB. Nếu Uno mất kết nối, lịch Django vẫn chạy. Hãy kiểm tra cảnh báo Serial và LED thực tế khi đối chiếu số liệu. Nút **Ngắt kết nối** yêu cầu hai đèn đỏ trước khi đóng cổng.

## Kiểm tra nhanh

- Nếu báo cổng đang bận, đóng Serial Monitor và các chương trình khác đang dùng COM, rồi thử lại.
- Nếu không biết số COM, xem **Tools → Port** trong Arduino IDE hoặc **Device Manager → Ports (COM & LPT)**. Đóng IDE trước khi kết nối web.
- Chọn cổng **USB Serial Device/Arduino Uno**, tránh chọn cổng **Standard Serial over Bluetooth link** nếu máy có cả hai.
- Nếu màu LED thực tế khác bảng web, kiểm tra lại dây D2–D7 và cực LED. Đừng đổi thứ tự chân trong web mà chưa đối chiếu mạch.
- Khi phát MP4 trên dashboard, hệ thống có thể xét vượt đỏ theo màu đang hiện trên bảng đèn web để chạy thử. Phiên MP4 không gửi các pha đó sang Uno. Khi giám sát camera trực tiếp, Django vẫn gửi pha cho Uno nếu đã kết nối.

API USB chỉ nhận yêu cầu từ máy đang chạy Django. Để điều khiển qua mạng, cần thêm xác thực và cơ chế phân quyền trước khi mở endpoint ra ngoài.
