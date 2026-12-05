[![hacs][hacs-badge]][hacs-repo]
[![Project Maintenance][maintenance-badge]][maintenance]

## iHanoi Live Snapshot cho Home Assistant

Integration này lấy **ảnh snapshot** (khung hình đầu tiên/keyframe) từ camera giao thông
live trên **iHanoi** (`cds.hanoi.gov.vn`) để hiển thị trực tiếp trên UI
[Home Assistant](https://www.home-assistant.io) và dùng làm trigger cho automation —
không cần mở app/web iHanoi riêng để xem tình hình giao thông tại một điểm.

### Các tính năng

1. Thiết lập **một bước** — chọn camera cần thêm từ dropdown, danh sách camera đã có sẵn
   kèm theo tích hợp (không cần đăng nhập/gọi API để cài đặt lần đầu).
2. Theo dõi **nhiều camera cùng lúc**, mỗi camera là một Device riêng.
3. Entity **ảnh (`image`)** cho mỗi camera — chỉ cập nhật khi có yêu cầu (bấm nút hoặc
   camera list được làm mới), không polling liên tục tốn băng thông/CPU.
4. Entity **nút cập nhật (`button`)** cho mỗi camera — gọi được qua automation, chụp lại
   ảnh mới ngay lập tức và lưu thời điểm cập nhật.
5. **Ảnh luôn có nhãn thời gian** (`YYYY-MM-DD HH:MM:SS`) đóng ở góc dưới phải, chụp lúc
   nào biết ngay lúc đó — không cần đoán qua timestamp của sensor riêng.
6. Camera lỗi/mất kết nối **không làm mất ảnh cũ** — ảnh gần nhất vẫn giữ nguyên, tình
   trạng lỗi được báo qua entity nhị phân + thuộc tính `last_error` (xem bảng dưới).
7. Entity **nút "Update Camera List"** — làm mới bảng camera/`wss_url` từ API iHanoi
   (phiên `wss_url` có thời hạn sử dụng), đồng thời **tự động chụp lại ảnh cho tất cả
   camera đã chọn** trong cùng một lần bấm, không cần bấm thêm nút riêng từng camera.
8. **Tự động làm mới danh sách camera theo chu kỳ** (mặc định 60 phút, chỉnh được
   15/30/60/120/240 phút hoặc tắt hẳn) — phòng trường hợp `wss_url` hết hạn giữa hai lần
   bấm tay, mỗi lần làm mới cũng tự chụp lại ảnh như nút bấm ở trên. Khi Home Assistant
   khởi động lại, integration khôi phục ảnh đã lưu và chờ hết chu kỳ đã cấu hình mới pull
   danh sách/chụp ảnh tự động; không gọi API hay chụp ảnh trong lúc khởi động.
9. Có thể đổi danh sách camera đồng bộ và chu kỳ tự động làm mới sau khi cài đặt mà
   không cần xóa integration.
10. Tên entity/device lấy từ tên camera trong danh sách iHanoi (rút gọn dưới 100 ký tự),
    ví dụ `"P.V.Đồng - Bến Xe Nam Thăng Long - C192.12-PTZ"`.
11. **Ảnh được nén JPEG thay vì lưu RAW/PNG**, với **tỉ lệ nén (30-100%) chỉnh được riêng
    cho từng camera** — camera nào cần ảnh nét hơn thì tăng %, camera nào chỉ cần xem
    nhanh thì giảm % để tiết kiệm dung lượng/băng thông.
12. Mỗi camera có thêm entity **ảnh preview (`image_preview`)** kích thước nhỏ (640x360 px)
    bên cạnh ảnh gốc — tiện cho dashboard/thông báo không cần độ phân giải đầy đủ. Ảnh
    preview cập nhật/giữ ảnh cũ khi lỗi giống hệt luồng của ảnh chính.
13. Entity **điều khiển tỉ lệ nén (`number`)** cho mỗi camera — chỉnh trực tiếp trên
    dashboard/qua automation mà không cần vào Settings > Configure, giá trị đồng bộ hai
    chiều với bước "Tỉ lệ nén ảnh JPEG" trong config/options flow.
14. **Video snapshot 1–60 giây (mặc định 10 giây, công tắc riêng từng camera mặc định tắt)** — khi
    bật công tắc của camera nào, nút Update của camera đó lấy cả ảnh và video từ cùng
    một kết nối WebSocket. Trạng thái công tắc được lưu qua khởi động lại và chỉnh
    được trên trang thiết bị, dashboard hoặc automation. Mỗi camera lưu một file MP4
    gần nhất, xem được trong **Media → iHanoi Live Snapshot**, khôi phục sau khi khởi
    động lại. Lần cập nhật thành công ghi đè clip cũ; nếu video lỗi, vẫn cập nhật ảnh
    chụp được và giữ clip cũ. Ảnh cập nhật ngay khi giải mã xong, video tiếp tục thu/xử lý
    nền và có sensor thời điểm cập nhật/trạng thái riêng.
15. **Thời lượng và độ phân giải video riêng từng camera** — ô nhập thời lượng (tối đa
    60 giây), lựa chọn giữ nguyên nguồn hoặc giới hạn 3K/2K/Full HD/HD. **FPS cấu hình chung**
    cho mọi camera: **Source (mặc định), 24, 15, 10, 5 fps**. Giữ nhịp nguồn để tránh
    đổi tốc độ khi mạng nhận gói dồn/trễ, chỉ thu nhỏ và không phóng to nguồn nhỏ. Nhãn ngày giờ
    chạy theo video, dùng múi giờ cấu hình trong Home Assistant.
16. **Xem trực tiếp (`camera`)** cho mỗi camera, mở được ở **Media → Camera** hoặc thẻ
    camera trên dashboard. Tích hợp proxy luồng gốc qua một **bộ đệm chống giật 3–10 giây**
    (cấu hình chung, mặc định 5 giây): hình phát chậm hơn nguồn đúng khoảng đó nhưng ổn
    định khi mạng nhận gói dồn/trễ. Phát qua HLS của Home Assistant, và qua **WebRTC** khi
    tích hợp go2rtc có sẵn của Home Assistant đang chạy. Chỉ kết nối nguồn khi có người
    xem, dùng chung một kết nối cho mọi người xem.

### Entity được tạo (mỗi camera một Device)

| Entity | Loại | Ý nghĩa |
|---|---|---|
| `camera.{ten_camera}_live` | Camera | Xem trực tiếp (HLS/WebRTC) qua bộ đệm chống giật; ảnh tĩnh/thumbnail là snapshot gần nhất |
| `image.{ten_camera}` | Ảnh | Snapshot mới nhất (JPEG, nén theo tỉ lệ đã cấu hình) chụp được từ live stream của camera, có nhãn thời gian |
| `image.{ten_camera}_preview` | Ảnh | Bản thu nhỏ 640x360 px của snapshot ở trên, cùng thời điểm chụp |
| `number.{ten_camera}_quality` | Số (Config) | Tỉ lệ nén JPEG (30-100%) của camera này, chỉnh trực tiếp không cần vào Configure |
| `switch.{ten_camera}_snapshot_video` | Công tắc (Config) | Bật/tắt tạo video riêng cho camera này, mặc định tắt; chỉ áp dụng từ lần cập nhật tiếp theo |
| `number.{ten_camera}_video_duration` | Ô nhập số (Config) | Thời lượng video 1–60 giây, mặc định 10 giây |
| `select.{ten_camera}_video_resolution` | Lựa chọn (Config) | Giữ nguyên nguồn (mặc định), 3K, 2K, Full HD hoặc HD; chỉ thu nhỏ nếu nguồn lớn hơn mức chọn |
| `button.{ten_camera}_update` | Nút | Chụp lại ảnh; nếu bật video thì clip tiếp tục được tạo ở nền sau khi ảnh cập nhật |
| `sensor.{ten_camera}_last_update` | Cảm biến (Diagnostic) | Thời điểm chụp ảnh thành công gần nhất; `last_error` báo lỗi ảnh; `video_last_updated`, `video_last_error`, `video_media_content_id` cho clip gần nhất |
| `sensor.{ten_camera}_video_last_update` | Cảm biến thời gian (Diagnostic) | Thời điểm MP4 mới nhất đã tạo và lưu thành công; không đổi khi video lỗi |
| `sensor.{ten_camera}_video_status` | Cảm biến trạng thái (Diagnostic) | `idle`, `capturing`, `processing`, `ready`, `error` — độc lập với kết quả chụp ảnh |
| `binary_sensor.{ten_camera}_online` | Cảm biến nhị phân (Diagnostic, Connectivity) | `on` nếu lần chụp gần nhất thành công, `off` nếu camera lỗi/mất kết nối |
| `button.ihanoi_update_camera_list` | Nút (dùng chung, EntityCategory: Config) | Làm mới bảng camera từ API iHanoi + chụp lại ảnh cho toàn bộ camera đã chọn |

## Yêu cầu trước khi cài đặt

### `ffmpeg` trên PATH của máy chạy Home Assistant

Integration giải mã khung hình HEVC (keyframe) thành JPEG (nén theo tỉ lệ cấu hình cho
từng camera) bằng cách gọi CLI `ffmpeg` như một subprocess — đây là binary hệ thống, **không** cài được qua `pip`/`manifest.json`
`requirements`. Nếu chạy Home Assistant OS/Supervised, `ffmpeg` thường đã có sẵn; nếu chạy
Core/venv tự cài, cần đảm bảo `ffmpeg` có trong `PATH` trước khi dùng nút cập nhật ảnh,
nếu không nút bấm sẽ báo lỗi rõ ràng (`RuntimeError` từ `ffmpeg`) thay vì treo im lặng.
Nếu bật video, ffmpeg cần có encoder `libx264` để chuyển HEVC thành MP4/H.264 có thể
phát trong trình duyệt. Công việc chuyển đổi chạy ngoài event loop của Home Assistant.
Nhãn ngày giờ video dùng `drawtext` và font mang sẵn; nếu ffmpeg thiếu bộ lọc này, clip
vẫn được tạo và tích hợp ghi log việc bỏ qua nhãn.

## Cài đặt

### Cách 1: Thêm nhanh qua HACS (khuyến nghị)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=mkbyme&repository=ha-ihanoi-live-snapshot&category=integration)

Sau khi tải xong, **khởi động lại Home Assistant**, rồi tiến hành [Thiết lập](#thiết-lập) phía dưới.

---

Hoặc thêm thủ công:
> HACS > Integrations > ⋮ > Custom repositories > `https://github.com/mkbyme/ha-ihanoi-live-snapshot` > Category: Integration

### Cách 2: Cài đặt thủ công qua Samba / SFTP

1. Tải phiên bản mới nhất từ [GitHub Releases](https://github.com/mkbyme/ha-ihanoi-live-snapshot/releases)
   (hoặc clone/tải trực tiếp thư mục `custom_components/ihanoi_live_snapshot`).
2. Sao chép thư mục `custom_components/ihanoi_live_snapshot` vào thư mục `custom_components`
   của Home Assistant.

    ```
    └── configuration.yaml
    └── custom_components
        └── ihanoi_live_snapshot
            └── __init__.py
            └── camera.py
            └── live.py
            └── image.py
            └── button.py
            └── switch.py
            └── number.py
            └── select.py
            └── sensor.py
            └── binary_sensor.py
            └── device.py
            └── api.py
            └── hevc.py
            └── video.py
            └── media_source.py
            └── config_flow.py
            └── const.py
            └── manifest.json
            └── ihanoi_camera.json
            └── fonts/
            └── ...
    ```

3. Khởi động lại Home Assistant.

## Thiết lập

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=ihanoi_live_snapshot)

Hoặc tìm thủ công: **Settings > Devices & Services > Add Integration** → tìm `iHanoi Live Snapshot`.

- **Camera**: chọn một hoặc nhiều camera từ dropdown (danh sách lấy từ file mang theo sẵn
  cùng integration, không cần gọi API lúc này).
- **Chu kỳ tự động cập nhật danh sách camera (phút)**: mặc định 60 phút; đặt `0` để tắt
  hẳn, chỉ dùng nút "Update Camera List" khi cần.
- Ở bước tiếp theo: **Tỉ lệ nén ảnh JPEG (30-100%)** cho từng camera vừa chọn (mặc định
  85%) — áp dụng cho cả ảnh snapshot đầy đủ lẫn ảnh preview 640x360.

Sau khi xác nhận, mỗi camera được chọn sẽ xuất hiện như một Device riêng, gồm entity ảnh,
entity ảnh preview và nút cập nhật ở trên. Bấm nút cập nhật (hoặc gọi qua automation) để
có snapshot đầu tiên — ảnh sẽ trống cho tới khi được chụp lần đầu. Sau khi đã có ảnh, ảnh
được lưu và khôi phục khi Home Assistant khởi động lại; lần tự động pull/chụp tiếp theo
diễn ra sau khoảng thời gian đã cấu hình.

### Thay đổi danh sách camera / chu kỳ cập nhật / FPS video / tỉ lệ nén sau khi cài đặt

Vào **Settings → Devices & Services → iHanoi Live Snapshot → Configure** để chỉnh lại
danh sách camera đồng bộ, chu kỳ tự động làm mới, FPS video dùng chung hoặc tỉ lệ nén JPEG từng camera mà
không cần xóa và cài lại integration.

### Xem video snapshot

Mỗi camera có công tắc **Snapshot video** trên trang thiết bị, mặc định **tắt**.
Bên cạnh công tắc có **Thời lượng video** (ô nhập số nguyên 1–60 giây, mặc định 10 giây)
và **Độ phân giải video tối đa**:

| Lựa chọn | Giới hạn khung hình |
|---|---|
| Nguyên gốc từ nguồn (mặc định) | Giữ kích thước frame mà stream trả về |
| 3K | 3072×1728 |
| 2K | 2560×1440 |
| Full HD | 1920×1080 |
| HD | 1280×720 |

Giữ tỉ lệ khung hình, không crop hay phóng to; nguồn nhỏ hơn mức chọn giữ nguyên kích
thước (cạnh lẻ được làm tròn xuống số chẵn để mã hóa H.264).

**Tốc độ khung hình video** là dropdown **dùng chung cho tất cả camera** trong
**Settings → Devices & Services → iHanoi Live Snapshot → Configure**:

| Lựa chọn | Cách xuất video |
|---|---|
| Source (mặc định) | Giữ FPS và nhịp khung hình gốc của từng nguồn |
| 24 fps / 15 fps / 10 fps / 5 fps | Xuất FPS cố định, giữ tốc độ phát theo thời gian của nguồn |

Tích hợp đọc FPS từ luồng HEVC, thu đủ số khung hình cho thời lượng đã chọn và giữ
timestamp giải mã. Không ép FPS đầu vào theo tốc độ nhận gói mạng; chỉ dùng thời gian
nhận làm dự phòng khi nguồn không có thông tin FPS hợp lệ. Mức FPS xuất cụ thể sẽ
lặp/bỏ khung hình khi cần, không tăng/giảm tốc video. Chọn **Source** để giữ toàn bộ
chuyển động nguồn; nguồn có ít khung hình hoặc bị thiếu dữ liệu vẫn có thể giật.
MP4 có chỉ mục ở đầu file (faststart), hỗ trợ phát/tua mà không đợi tải hết clip.
Nếu nguồn lỗi giải mã hoặc thiếu khung hình tham chiếu, video báo lỗi và giữ clip cũ,
không lưu clip ngắn/lỗi như một lần cập nhật thành công; ảnh vẫn cập nhật độc lập.
Nhãn ngày giờ tăng theo thời gian trong clip.

Bật công tắc của camera muốn lấy video rồi bấm **Update** của camera đó. Có thể thêm
công tắc lên dashboard hoặc gọi `switch.turn_on` / `switch.turn_off` trong automation.
Bật/tắt công tắc chỉ đổi cấu hình, không tự kết nối hay chụp ngay. Khi cập nhật tự động
hoặc bấm **Update Camera List**, từng camera cũng dùng trạng thái công tắc riêng.
Ảnh xuất hiện và nút Update hoàn tất ngay khi ảnh đã giải mã/lưu xong. Video tiếp tục
thu đủ thời lượng đã chọn rồi chuyển đổi/lưu MP4 ở nền. Bấm Update khi camera đang tạo
clip dùng chung lượt chụp hiện tại, không xếp thêm clip hoặc mở thêm kết nối.
Sau khi hoàn tất, mở **Media → iHanoi Live Snapshot** và chọn camera để phát clip.
Mở Media chỉ đọc cache, không kết nối lại camera. Clip không có âm thanh.

Sensor **Lần cập nhật video gần nhất** (`video_last_update`) chỉ thay đổi sau khi MP4
mới được lưu thành công. Thuộc tính `media_content_id` dùng trong automation, dạng
`media-source://ihanoi_live_snapshot/<entry_id>/<camera_id>`; `last_error` báo lỗi video,
`capture_started_at` là thời điểm bắt đầu lượt tạo video gần nhất, `duration` và
`resolution` là cấu hình của clip đang lưu, `frame_rate` là FPS của clip đó (có thể
là số thập phân đối với nguồn FPS phân số). Đổi cấu hình FPS không sửa thông tin clip
cũ; giá trị chỉ cập nhật sau khi lưu clip mới thành công.
Sensor **Trạng thái video** (`video_status`) lần lượt báo **Đang thu video** → **Đang xử
lý** → **Sẵn sàng**, hoặc **Lỗi**. Khởi động lại sẽ khôi phục clip/thời điểm cập nhật,
không khôi phục trạng thái đang thu/xử lý của lượt đã dừng.
Sensor Last Update và trạng thái online vẫn theo ảnh; các thuộc tính video cũ trên
Last Update được giữ để các automation đang dùng tiếp tục hoạt động.

File MP4 nằm trong `.storage/ihanoi_live_snapshot/<entry_id>/`, mỗi camera một file,
được thay thế sau mỗi lần tạo video thành công; ảnh tiếp tục dùng cache hiện có.
Các thay đổi công tắc/thời lượng/độ phân giải được lưu qua khởi động lại và áp dụng từ
lần cập nhật tiếp theo. Tắt công tắc sẽ giữ clip gần nhất. Bỏ chọn/xóa camera sẽ dừng
lượt chụp đang chạy và xóa clip của camera đó; xóa tích hợp sẽ xóa toàn bộ cache. Video được phục
vụ qua xác thực của Home Assistant.

### Xem trực tiếp (Media → Camera)

Mỗi camera có entity `camera.{ten_camera}_live`. Mở **Media → Camera** (hoặc thêm thẻ
*Picture Entity*/*Picture Glance* với chế độ camera `live`) để xem. Ba tùy chọn **dùng chung
cho mọi camera** nằm trong **Settings → Devices & Services → iHanoi Live Snapshot → Configure**:

| Tùy chọn | Mặc định | Ý nghĩa |
|---|---|---|
| Bộ đệm xem trực tiếp | 5 giây | 3–10 giây. Hình phát chậm hơn nguồn đúng khoảng này; lớn hơn = ổn định hơn nhưng trễ hơn |
| Định dạng luồng | H.264 | **H.264**: chuyển mã, xem được trên mọi trình duyệt và WebRTC, tốn CPU khi đang xem. **HEVC**: giữ nguyên luồng gốc, gần như không tốn CPU nhưng chỉ phát được trên trình duyệt/thiết bị hỗ trợ HEVC (Safari, ứng dụng iOS, Chrome/Edge có giải mã phần cứng) |
| Độ phân giải tối đa | Full HD | Chỉ áp dụng cho H.264; camera nhỏ hơn giữ nguyên kích thước. Giảm xuống HD nếu máy chủ yếu (vd. Raspberry Pi) và chọn camera 2,7K/4K |

Cách hoạt động: khi có người xem, tích hợp mở một kết nối WebSocket tới camera, gom
từng khung hình hoàn chỉnh vào bộ đệm, đợi đủ số giây đã cấu hình rồi mới phát ra
đều đặn theo FPS gốc của camera qua ffmpeg (thành MPEG-TS). Luồng của Home Assistant (HLS)
và go2rtc (WebRTC) đọc luồng đó như một camera URL bình thường. Nếu mạng khựng ngắn hơn
độ dài bộ đệm, người xem không thấy gì; nếu bộ đệm cạn, hình dừng một lần để nạp lại
đủ bộ đệm thay vì giật liên tục. Khi bộ đệm dồn quá nhiều, luồng phát nhanh hơn 5% (không
nhận ra bằng mắt) để độ trễ không tăng mãi. Mất kết nối nguồn sẽ tự kết nối lại; kết nối
đóng sau khoảng 15 giây không còn ai xem. Tổng độ trễ so với nguồn ≈ bộ đệm + vài giây của HLS
(WebRTC trễ ít hơn HLS).

Lưu ý:

- Cần tích hợp `stream` của Home Assistant (có sẵn trong `default_config`). WebRTC cần
  tích hợp **go2rtc** có sẵn của Home Assistant (2024.11+, cũng nằm trong `default_config`);
  không có go2rtc thì vẫn xem được qua HLS.
- Ảnh tĩnh/thumbnail của entity camera là snapshot gần nhất (không mở kết nối mỗi lần
  làm mới thumbnail); bấm **Update** để có ảnh mới.
- `wss_url` của danh sách camera có thời hạn; nếu xem trực tiếp báo lỗi kết nối, bấm
  **Update Camera List** (hoặc để chu kỳ tự động làm mới chạy).
- Luồng nội bộ được phục vụ tại `/api/ihanoi_live_snapshot/live/...` trên `127.0.0.1`,
  bảo vệ bằng token ngẫu nhiên đổi mỗi lần khởi động lại; nếu `http:` cấu hình
  `server_host` không gồm `127.0.0.1` thì xem trực tiếp sẽ không kết nối được.

## Kiểm thử khi phát triển

Sau khi cài các thư viện trong `requirements.txt`, chạy `python3 -m unittest discover -s tests -v`.
Bài kiểm thử chuyển đổi thực tế cần cả `ffmpeg` (có `libx265` và `libx264`) và `ffprobe`;
nó tạo luồng HEVC mẫu và kiểm tra FPS nguồn/FPS phân số, các mức 24/15/10/5 fps,
timestamp đều, thứ tự B-frame, thời lượng, MP4 faststart, giới hạn kích thước, nhãn thời
gian chạy và khả năng giải mã toàn bộ. Các kiểm thử bất đồng bộ kiểm tra ảnh xuất hiện
trước video, trạng thái/thời điểm video riêng, giữ cache khi lỗi và hủy tác vụ khi xóa.

[hacs]: https://github.com/custom-components/hacs
[hacs-badge]: https://img.shields.io/badge/HACS-custom-0468BF.svg?style=for-the-badge
[hacs-repo]: https://github.com/mkbyme/ha-ihanoi-live-snapshot
[maintenance-badge]: https://img.shields.io/badge/maintainer-%40mkbyme-F2994B?style=for-the-badge
[maintenance]: https://github.com/mkbyme
