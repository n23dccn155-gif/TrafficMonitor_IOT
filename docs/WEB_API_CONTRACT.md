# API và dữ liệu TrafficMonitor IoT

Tài liệu này mô tả các endpoint đang dùng trên Hiep21. Django phát cả video MP4 và DroidCam qua cùng luồng giám sát. Cấu hình cảnh xác định vùng làn, chiều xe, tim đường, vạch dừng và vùng ngã tư.

## Chọn nguồn và cấu hình cảnh

| Endpoint | Kết quả hoặc dữ liệu gửi |
|---|---|
| `GET /api/time/` | Trả về `server_time_ms` theo Unix epoch. Web dùng để đồng bộ đồng hồ giờ Việt Nam. |
| `GET /api/videos/` | Danh sách MP4 và metadata trong `data/raw/`. |
| `POST /api/videos/upload/` | Multipart với trường `file`. Nếu tên trùng video đang mở, API trả `409`. |
| `GET /api/videos/<filename>/snapshot/?at_ms=0` | Khung JPEG ở vị trí trong clip để vẽ quy ước. |
| `GET /api/videos/<filename>/stream/` | Đọc trực tiếp tệp MP4, hỗ trợ HTTP Range `206` cho ứng dụng cần dùng API này. Dashboard giám sát dùng luồng bên dưới. |
| `GET /api/scene-configs/?source_id=<nguồn>` | Danh sách các phiên bản quy ước, gồm mẫu dự phòng khi có thể áp dụng. |
| `POST /api/scene-configs/` | Lưu JSON quy ước đường, trả cấu hình kèm `scene_id` và `version`. |
| `POST /api/scene-configs/auto-detect/` | JSON chứa `corners` gồm bốn điểm ngoài sa bàn và ảnh `image_data_url` hoặc `source_id` kèm mốc `at_ms` của MP4. |

Với cấu hình cảnh, `source_id` là tên file MP4 hoặc `live` cho camera. Tọa độ tính theo pixel của ảnh có kích thước `reference_size` theo thứ tự rộng, cao. Xem [mẫu quy ước](../web/fixtures/sample_scene_config.json) để biết cấu trúc `roads`, `direction_regions`, `center_boundary`, `stop_lines` và `intersection_polygon`.

## Giám sát và phát lại

| Endpoint | Kết quả hoặc dữ liệu gửi |
|---|---|
| `POST /api/live/connect/` | JSON chứa `url`, ví dụ `http://192.168.1.20:4747/video`. Có thể dùng `mock://droidcam` để thử giao diện. |
| `GET /api/live/status/` | Trạng thái kết nối DroidCam và tuổi khung hình. |
| `GET /api/live/preview/` | Khung JPEG mới nhất từ nguồn đang dùng. |
| `GET /api/live/stream/` | Luồng MJPEG cho màn hình giám sát. |
| `POST /api/live/processing/` | Bắt đầu phiên và trả `202`. MP4 gửi `source_type: "mp4"`, `source_id` và `scene_config_id`. Dashboard cũng gửi `signal` để thử vượt đỏ theo bảng đèn web. DroidCam gửi `source_type: "live"`, `scene_config_id` và `signal`. |
| `GET /api/live/processing/` | Trạng thái phiên, `run_id`, dữ liệu nhận diện gần nhất, trạng thái model và `playback` nếu là MP4. |
| `DELETE /api/live/processing/` | Dừng phiên và đóng nguồn MP4 đang mở nếu có. |
| `POST /api/live/playback/` | JSON có `action` là `pause`, `resume`, `toggle_pause`, `restart` hoặc `seek`. Với `seek`, thêm `position_ms` tính từ đầu clip. Trả về `playback` với `current_ms`, `duration_ms`, `paused`, `ended` và `seek_epoch`. |
| `POST /api/live/phase/` | Cập nhật bảng đèn của phiên đang dùng đèn web. Body là cấu hình `signal` bên dưới. |

Ví dụ bắt đầu MP4 sau khi lưu quy ước:

```json
{
  "source_type": "mp4",
  "source_id": "vd3.mp4",
  "scene_config_id": "scene_vd3_v1",
  "signal": {"mode": "manual", "phase": "B_GREEN"}
}
```

`frame` trong trạng thái phiên có `segment_id`, `frame_index`, `video_timestamp_ms`, `processing_size`, `tracks` và `yolo_detections`. Mỗi track có ID, khung bao, điểm đại diện trên mặt đường và các điểm quỹ đạo. Khi tua MP4, trình theo dõi bắt đầu đoạn mới. Nếu có `signal`, hệ thống xét vượt đỏ bằng pha đèn web tại thời điểm xử lý khung hình. Tua và tạm dừng MP4 không đặt lại đèn web. Cảnh báo vượt đỏ của ca thử ghi `signal_source: "web_signal_mp4"`, còn `event_timestamp_ms` vẫn là mốc trong clip. API MP4 gọi thiếu `signal` giữ pha `UNKNOWN` và chỉ xét ngược chiều, lấn vạch.

## Tín hiệu giao thông và Uno

Cấu hình `signal` tự động có dạng:

```json
{
  "mode": "timed",
  "apply_mode": "restart",
  "green_a": 25,
  "yellow_a": 3,
  "all_red_after_a": 2,
  "green_b": 29,
  "yellow_b": 3,
  "all_red_after_b": 2
}
```

Có thể gửi mảng `phases` gồm đúng hai phần tử theo thứ tự A, B. Mỗi phần tử có `id`, `green`, `yellow` và `allRedAfter`. `apply_mode` nhận `restart`, `immediate` hoặc `next_cycle`. Chế độ thủ công gửi `mode: "manual"` và `phase` là `A_GREEN`, `A_YELLOW`, `B_GREEN`, `B_YELLOW` hoặc `ALL_YELLOW`.

Chu kỳ tự động đi từ A xanh, A vàng, đỏ chung sau A, B xanh, B vàng, đỏ chung sau B rồi về A xanh. Hai khoảng đỏ chung độc lập và có thể bằng 0. Chu kỳ là tổng sáu thời lượng. Tổng thời gian đỏ của từng tuyến bằng chu kỳ trừ thời lượng xanh và vàng của tuyến đó. Ví dụ trên cho chu kỳ 64 giây, đỏ A 36 giây, đỏ B 32 giây.

`GET /api/arduino/signal/` trả trạng thái Uno hoặc danh sách cổng. `POST /api/arduino/signal/` hỗ trợ `connect` với `port`, `disconnect`, `auto` với sáu thời lượng và `manual` với `phase`. Khi phiên camera đang xét luật, web cập nhật pha ở `/api/live/phase/`, Django gửi từng pha sang Uno qua USB nếu đã kết nối. Xem [đấu nối Uno](ARDUINO_UNO_WEB_CONTROL.md).

## Cảnh báo và ảnh bằng chứng

- `GET /api/events/` lọc bằng `run_id`, `rule_type`, `review_status`, `limit`. Kết quả gồm `events` và `total`.
- `PATCH /api/events/<event_id>/review/` nhận JSON có `review_status` là `confirmed`, `dismissed` hoặc `pending`, và `review_note` nếu cần. API cũng nhận `POST`.
- `GET /media/evidence/<filename>` trả ảnh JPEG toàn cảnh hoặc ảnh cắt xe.

`detected_at` là thời điểm hệ thống phát hiện theo giờ máy chủ. `created_at` là lúc SQLite ghi dòng dữ liệu. `event_timestamp_ms` là mốc tìm lại trong MP4 hoặc phiên camera, tính từ đầu phiên hoặc clip. Bản ghi trước khi thêm trường `detected_at` có giá trị null. Ảnh nằm trong `outputs/media/evidence/`, database giữ thông tin cảnh báo và đường dẫn ảnh.

Các endpoint thay đổi dữ liệu hoặc điều khiển thiết bị yêu cầu kết nối local. Các lệnh có body JSON gửi `Content-Type: application/json`, trừ tải MP4 dùng multipart.

## Thực nghiệm lịch sử

Hướng dẫn cũ về xử lý video nền và các endpoint liên quan được lưu ở [tài liệu tại commit `4d42ec5`](https://github.com/n23dccn155-gif/TrafficMonitor_IOT/blob/4d42ec597252f156320f72aaea67fb06f345961a/docs/WEB_API_CONTRACT.md). Các bảng SQLite cũ vẫn tồn tại để giữ liên kết với các lượt chạy đã lưu.
