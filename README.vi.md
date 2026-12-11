# S3-eDP-Wake-Fix (Đa dòng máy)

[English](README.md) · [Tải Releases](https://github.com/xnpty/S3-eDP-Wake-Fix/releases)

Bản vá khôi phục GPU và màn hình khi thức dậy từ **ACPI S3** trên macOS Tahoe (`x86_64`) dùng driver NVIDIA Open GPU Kernel Modules ([HighDelay `nvidia-macos-driver-nvk`](https://github.com/HighDelay/nvidia-macos-driver-nvk)).

Phát triển từ bản sửa cho Lenovo LOQ RTX 4050 (`10de:28e1`), **nay đã mở rộng hỗ trợ đa dòng máy**: laptop Intel & AMD có ACPI MUX, laptop chỉ dùng GPU rời không có iGPU, và máy bàn PC dùng cổng DisplayPort/HDMI rời.

## Cơ chế của `0001-universal-s3-wake.patch`

1. **Kích hoạt đa máy & Thử lại PCIe Link / D3cold khi Wake (`NVRM`)**:
   - Bật qua boot-arg `nvrms3fix=1` (khuyên dùng) hoặc `nvrmloqs3=1` trên **bất kỳ** GPU NVIDIA nào (`0x10de`) khi máy dùng ACPI S3 (`IOPMDeepIdleSupported=False`).
   - Nếu `pciRestoreAfterWake() && gpuAnswers()` thất bại ở lần thử đầu do khe PCIe/GPU cần thêm vài trăm ms ổn định link sau D3cold, NVRM tự thử lại tối đa 10 × 50 ms (không tốn thêm thời gian nếu lần đầu đã lên).
2. **Tự dò & Khôi phục ACPI Display MUX đa hãng (`NVRM`)**:
   - Tự dò `acpi-path` của GPU và node con có `MXDM` / `MXDS` (kèm kiểm tra `DMMP` / `DLRP` / `LRST` nếu hãng có khai báo), thay vì cố định đường dẫn Lenovo LOQ.
   - Tự thử tuần tự các mã chuyển MUX rời (`MXDS(0x11)`, dự phòng `MXDS(0x12)` và `MXDS(2)`) nếu BIOS/firmware tự trả tuyến màn hình về iGPU khi wake.
   - Trên **máy bàn PC và laptop không có iGPU / không có ACPI MUX**, ghi log `S3 wake: no ACPI eDP MUX found (dGPU-only / desktop mode)` và bỏ qua phần MUX an toàn, không lỗi.
3. **Khôi phục EDID cho cả màn trong & màn ngoài (`NVRMFB`)**:
   - Giữ lại EDID hợp lệ trước khi ngủ cho **cả màn hình eDP tích hợp lẫn màn hình rời DP/HDMI** nếu NVIDIA tạm trả về EDID mặc định `NVD:0000` (128 byte) khi mới wake, không làm ảnh hưởng khi bạn rút/cắm đổi màn hình thật.

## Kiểm tra nhanh & tinh chỉnh qua NVControl

```sh
/usr/bin/python3 install.py check
/usr/bin/python3 diagnose.py --connector dp --screen dark
```

Bạn cũng có thể xem trạng thái sẵn sàng S3, bật boot-arg `nvrms3fix=1`, và cấu hình `pmset` tối ưu cho S3 chỉ với 1 nút bấm ngay trong **NVControl (`v1.6.3+` -> tab 3D & Hiệu năng)**.
