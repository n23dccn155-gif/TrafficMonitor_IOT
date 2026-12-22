# TrafficMonitor IoT

Hệ thống giám sát vi phạm giao thông thông minh từ camera cố định phục vụ đồ án IoT.  
Web Django dùng YOLOv8n và bộ theo dõi để nhận diện xe từ video MP4 hoặc DroidCam. Người dùng vẽ quy ước đường, theo dõi pha đèn, xem ảnh bằng chứng và duyệt cảnh báo.

---

## 1. Cấu trúc tổng thể

```text
TrafficMonitor_IoT/
├── manage.py                          # Lệnh điều hành Django
├── requirements.txt                   # Phụ thuộc thị giác máy tính & AI
├── requirements-web.txt               # Phụ thuộc Django Web & PySerial
├── pytest.ini                         # Cấu hình kiểm thử tự động
├── run_web.bat                        # Khởi chạy Web giám sát
├── arduino/
│   └── traffic_signal/traffic_signal.ino   # Firmware đèn sa bàn (Arduino Uno)
├── docs/
│   ├── WEB_API_CONTRACT.md            # Hợp đồng API và chuẩn dữ liệu chung
│   ├── INTERSECTION_CONTROL_SPEC.md   # Quy tắc điều khiển pha đèn ngã tư
│   ├── ARDUINO_UNO_WEB_CONTROL.md     # Nạp sketch và kết nối Uno qua USB
│   └── *.md                           # Kế hoạch, hướng dẫn và báo cáo
├── web/                               # Dự án Django
│   ├── traffic_web/                   # Cấu hình project (settings, urls)
│   ├── monitor/                       # Mô hình SQLite và API Django
│   │   └── services/                  # DroidCam, MP4, nhận diện, Uno và ảnh cảnh báo
│   ├── templates/dashboard.html       # Màn hình giám sát
│   └── static/                        # Giao diện, canvas và bộ đếm đèn
├── src/traffic_monitor/
│   ├── track_stabilizer.py            # Giữ ID và làm mượt vị trí theo dõi
│   └── traffic_rules/                 # Module Python thuần Rule Engine
│       ├── geometry.py                # Điểm trong đa giác, cắt vạch, vector góc
│       ├── rules/                     # Ngược chiều, Lấn phân cách, Vượt đèn đỏ
│       ├── engine.py                  # Bộ phối hợp & khóa 1 event / lượt đi
│       └── signal_controller.py       # Lập lịch và tính thời lượng pha đèn
└── tests/                             # Kiểm thử Python và JavaScript
```

---

## 2. Yêu cầu

- Windows 10/11, Python **3.12 hoặc 3.13** 64-bit.
- Internet khi dùng model lần đầu nếu chưa có `weights/yolov8n.pt`.
- Nếu xử lý MP4, cần tự cung cấp `vd3.mp4` (hoặc `vd1.mp4`, `vd2.mp4`) vì video mẫu **không nằm trong repo**. Chế độ DroidCam không cần video mẫu.
- Arduino Uno R3 + cáp USB — *tùy chọn*, chỉ cần khi muốn điều khiển đèn sa bàn thật.

---

## 3. Cài đặt từ bản clone sạch

```powershell
cd TrafficMonitor_IoT
python --version
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install torch==2.12.0 torchvision==0.27.0 --index-url https://download.pytorch.org/whl/cpu
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip install -r requirements-web.txt
.\.venv\Scripts\python.exe -c "import torch, torchvision; from torchvision.ops import nms; print(torch.__version__, torchvision.__version__)"
```

Lệnh trên dùng bản PyTorch CPU để có cặp `torch`/`torchvision` tương thích. Nếu chạy CUDA, chọn lệnh cài đúng phiên bản GPU trên [trang cài đặt PyTorch](https://pytorch.org/get-started/locally/) trước khi cài các requirements. Không tạo venv với `--system-site-packages`: nó có thể lấy nhầm `torchvision` của Python toàn máy và báo `operator torchvision::nms does not exist`.

Nếu dùng MP4, chép video vào thư mục dữ liệu (thay đường dẫn ví dụ bằng file của bạn):

```powershell
Copy-Item -LiteralPath 'C:\duong-dan-cua-ban\vd3.mp4' -Destination .\data\raw\
```

Khởi tạo cơ sở dữ liệu:

```powershell
.\.venv\Scripts\python.exe manage.py migrate
```

---

## 4. Chạy kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -v
```

Các phép kiểm thử cần `vd3.mp4` sẽ báo bỏ qua nếu máy chưa có clip.

Kiểm thử giao diện (Node.js, không cần cài thêm gói):

```powershell
Get-ChildItem tests\*.js | ForEach-Object { node $_.FullName; if ($LASTEXITCODE -ne 0) { exit 1 } }
```

---

## 5. Cách chạy

### 5.1. Web giám sát (chính)

```powershell
.\.venv\Scripts\python.exe manage.py runserver 127.0.0.1:8000
```

hoặc nhấp đúp **`run_web.bat`**, rồi mở **`http://127.0.0.1:8000/`**.

Giao diện chạy theo 3 bước:

1. **Chọn nguồn** — tải file MP4 lên / chọn video trong `data/raw/`, hoặc nhập URL DroidCam live (`http://<IP>:4747/video`).
2. **Vẽ quy ước tĩnh** — trên một frame chụp, vẽ *vùng Đường A*, *tim Đường A*, *Stop A1*, *Stop A2* và tương tự cho Đường B. Editor tự chia làn, suy ra chiều xe và tạo vùng giữa ngã tư.
3. **Giám sát tự động** — bấm **Lưu và Chạy** ở bước vẽ. MP4 phát và nhận diện cùng lúc. Chọn tự động hoặc bấm màu đèn thủ công trên bảng đèn để thử vượt đỏ. Khi xe cắt vạch lúc tuyến của xe đang đỏ trên web, hệ thống có thể ghi cảnh báo **Vượt Đèn Đỏ** và lưu nguồn pha đèn trong dữ liệu. Với DroidCam, cùng bảng đèn dùng lịch của phiên camera trực tiếp. Mỗi cảnh báo có ảnh toàn cảnh và ảnh cắt xe để duyệt.

YOLOv8n phát hiện tốt hơn với xe thật. Xe mô hình nhỏ có thể không được nhận ra dù camera và web chạy đúng; cần thử trên clip sa bàn và huấn luyện model với ảnh xe mô hình nếu muốn đánh giá vi phạm đáng tin cậy.

### 5.2. Kết nối Arduino Uno (tùy chọn)

Chi tiết đầy đủ xem [`docs/ARDUINO_UNO_WEB_CONTROL.md`](docs/ARDUINO_UNO_WEB_CONTROL.md). Tóm tắt:

1. Dây: đường A đỏ/vàng/xanh ở **D2/D3/D4**, đường B ở **D5/D6/D7**, mỗi LED một điện trở hạn dòng, chung GND.
2. Mở `arduino/traffic_signal/traffic_signal.ino` trong Arduino IDE → chọn **Arduino Uno** + đúng cổng COM → **Upload**.
3. Đóng Serial Monitor / Arduino IDE, cắm Uno vào máy đang chạy Django.
4. Trên Web, vào bảng **Đèn giao thông**, chọn cổng COM của Uno → **Kết nối** → điều khiển chu kỳ hoặc bấm bóng đèn để đổi pha.

---

## 6. Biến môi trường (tùy chọn)

Web chạy được ngay với mặc định local. Khi muốn đổi:

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `TRAFFIC_SECRET_KEY` | giá trị dev local | Khóa ký phiên Django |
| `TRAFFIC_DEBUG` | `1` | `1` bật debug, `0` tắt |
| `TRAFFIC_ALLOWED_HOSTS` | `127.0.0.1,localhost` | Danh sách host, phân cách bằng dấu phẩy |

---

## 7. File không nằm trong repo

Các file nặng hoặc sinh ra lúc chạy bị `.gitignore`, không đẩy lên Git:

| Thư mục | Nội dung | Lý do |
|---|---|---|
| `data/raw/`, `data/derived/` | Video mẫu MP4 | Hàng trăm MB |
| `outputs/` | Kết quả chạy, ảnh chứng cứ, media | Sinh ra lúc chạy |
| `weights/` | `yolov8n.pt` | Tự tải lại được |
| `db.sqlite3` | Cơ sở dữ liệu SQLite | Máy nào tự `migrate` |
| `.venv/`, `__pycache__/`, `.pytest_cache/` | Môi trường & cache | Máy nào tự tạo |

---

## 8. Luồng vận hành chi tiết trên Web

1. **Phát video và phủ box/ID** — MP4 và DroidCam đều dùng luồng MJPEG cùng canvas để hiển thị box, ID và quỹ đạo. Thanh tua MP4 gửi lệnh cho máy chủ qua `/api/live/playback/`.

2. **Canvas Editor** — vẽ quy ước đường trên frame chụp; phần vẽ là quy ước để xét luật, không huấn luyện AI. Box YOLO không có ID chỉ dùng kiểm tra, không dùng chấm vi phạm; chỉ xe có ID ByteTrack và độ tin cậy đủ cao mới vào bộ quy tắc.

3. **Bảng đèn tín hiệu** — Tab **Tự động** có sáu thời lượng: xanh A, vàng A, đỏ chung sau A, xanh B, vàng B và đỏ chung sau B. Chu kỳ là tổng sáu giá trị. Thời gian đỏ của từng tuyến bằng chu kỳ trừ xanh và vàng của tuyến đó. Khi phát MP4, luật vượt đỏ dùng màu đang chạy trên web để thử hệ thống. Tạm dừng hoặc tua clip không đặt lại đèn. **Cả hai vàng** tạm dừng xét luật trong khi YOLO tiếp tục theo dõi xe.

4. **Cảnh báo và bằng chứng** — web lưu thời điểm phát hiện theo đồng hồ máy chủ, mốc trong phiên hoặc MP4, ảnh toàn cảnh và ảnh cắt xe. Mốc MP4 dùng khi bấm xem lại. Danh sách và đồng hồ góc màn hình hiển thị giờ Việt Nam.

## 9. Tài liệu và thực nghiệm cũ

- [API đang dùng](docs/WEB_API_CONTRACT.md) và [đấu nối, điều khiển Uno](docs/ARDUINO_UNO_WEB_CONTROL.md).
- Các báo cáo `docs/P0_VD*_REPORT.md` mô tả những lượt thử trước đây với TechGAR, MOG2 và các script xử lý nền. [Commit `4d42ec5` trước khi dọn](https://github.com/n23dccn155-gif/TrafficMonitor_IOT/tree/4d42ec597252f156320f72aaea67fb06f345961a) còn chứa nhóm script đó. Để tái lập số liệu cụ thể, đối chiếu thêm phiên bản, clip và cấu hình đã ghi trong từng phép thử.
