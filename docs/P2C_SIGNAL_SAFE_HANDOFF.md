# P2c — Bảng sự kiện chuyển pha an toàn (Huy06)

Bảng này ghi hành vi đã kiểm tra trong firmware Uno và `LiveSignalTimer`
(Python). Khi Django chạy live mà không kết nối Uno, nút **Áp Dụng Ngay**
căn mốc A xanh tại thời điểm máy chủ nhận cấu hình. Khi điều khiển Uno,
bước chuyển tiếp bảo vệ LED được áp dụng trước chu kỳ mới.

Quy ước:

- Chu kỳ chuẩn: A_GREEN → A_YELLOW → ALL_RED_AFTER_A → B_GREEN → B_YELLOW → ALL_RED_AFTER_B → A_GREEN.
- Khi bắt đầu lại AUTO từ hướng đang xanh/xanh-vàng **xung đột**, hướng đó đi tiếp
  vàng → đỏ chung → hướng kia mới xanh. Không có hai xanh đồng thời.
- Thời lượng vàng và đỏ chung của bước chuyển lấy từ **cấu hình mới** vừa áp dụng.
- `clearanceMs = 500` chỉ dành cho chuyển pha thủ công (xung đột trực tiếp). Không
  cộng thêm 500 ms vào chu kỳ chuẩn, không lấy max(500 ms, đỏ chung).
- Bấm lặp RESET/NOW trong lúc đang chuyển không được rút ngắn thời gian chờ.
- Khi đã vào đỏ chung, chờ hết khoảng đã bắt đầu. RESET sau đó lấy A xanh
  làm mốc mới. NOW tiếp tục với hướng kế tiếp.
- Khi pha đầu chu kỳ mới thật sự bắt đầu, `cycleStartMs`, `currentStepIdx`,
  `stepEndMs` được đặt lại cùng lúc.

## Ví dụ thời gian (cấu hình mới 25/3/2/29/3/2)

| Thời điểm | Pha | A | B | Ghi chú |
|---|---|---|---|---|
| 0 | B_GREEN (cấu hình cũ) | Đỏ 36 s | Xanh | Trước khi bấm RESET |
| 0 | B_YELLOW | Đỏ 5 s | Vàng 3 s | Bắt đầu chuyển an toàn |
| 3 | ALL_RED_AFTER_B | Đỏ 2 s | Đỏ 32 s | Đỏ chung cấu hình mới |
| 5 | A_GREEN | Xanh 25 s | Đỏ 30 s | Chu kỳ mới bắt đầu tại đây |

## Các ca đã kiểm bằng mô phỏng

| Ca | Kỳ vọng | Kiểm ở đâu |
|---|---|---|
| Live B_GREEN → Áp Dụng Ngay, không Uno | A_GREEN ngay | `test_live_apply_now_uses_handoff_only_with_arduino` |
| Live B_GREEN → Áp Dụng Ngay, có Uno | B_YELLOW → ALL_RED_AFTER_B → A_GREEN | `test_live_apply_now_uses_handoff_only_with_arduino` |
| AUTO B_GREEN → RESET | như trên | `test_restart_apply_mode_from_conflicting_green_runs_safe_handoff` |
| AUTO B_YELLOW → RESET | hoàn tất phần vàng còn lại + đỏ chung B | `test_safe_handoff_skips_zero_all_red_and_survives_repeated_restart` |
| Lặp RESET trong lúc chờ | thời điểm A_GREEN không sớm hơn | cùng test trên |
| Đổi cấu hình tại ALL_RED_AFTER_A/B | Đèn tiếp tục đỏ đến hết khoảng đang chạy | `test_hardware_apply_keeps_current_clearance` |
| Đỏ chung = 0 | chỉ vàng rồi A_GREEN | `test_safe_handoff_skips_zero_all_red_and_survives_repeated_restart` |
| Manual ALL_YELLOW → AUTO restart | A_GREEN ngay (không xung đột xanh) | `test_manual_to_timed_handles_conflicting_phase_safely` |
| Bấm lặp pha thủ công trong 500 ms | giữ nguyên thời gian chờ, không rút ngắn | `requestManualPhase` (firmware) |

## Kết quả P3

- Kiểm tra Django thành công, 193 ca Python và 11 tệp JavaScript đạt.
- Arduino CLI đi kèm IDE biên dịch thành công cho `arduino:avr:uno` với core AVR 1.8.8.
- Kiểm tra nhận diện bằng video thật `vd3.mp4` dừng lúc tải model do Windows
  Application Control chặn thư viện DLL. Kiểm thử mô phỏng đã kiểm tra luồng
  nhận diện, ID, ảnh bằng chứng và phát MP4. Cần xác nhận lại bằng camera và YOLO thật.
- Chưa nạp firmware hoặc đo LED thật. Cần ghi lại phiên bản firmware thực
  nạp, log STATE và clip SB01 khi thử sa bàn.
