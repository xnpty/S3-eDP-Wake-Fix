# S3-eDP-Wake-Fix (Universal Multi-Machine)

[Hướng dẫn tiếng Việt](README.vi.md) · [Download Releases](https://github.com/xnpty/S3-eDP-Wake-Fix/releases)

Universal ACPI S3 display and GPU wake recovery patch for macOS Tahoe (`x86_64`) running NVIDIA Open GPU Kernel Modules ([HighDelay `nvidia-macos-driver-nvk`](https://github.com/HighDelay/nvidia-macos-driver-nvk)).

Originally built for Lenovo LOQ RTX 4050 (`10de:28e1`), **now generalized for multiple machine classes** including Intel & AMD laptops with ACPI display MUXes, dGPU-only laptops without an active iGPU, and desktop rigs with external DisplayPort/HDMI monitors.

## What `0001-universal-s3-wake.patch` fixes

1. **Universal Activation & PCIe Link / D3cold Wake Retry (`NVRM`)**:
   - Enabled via `nvrms3fix=1` (recommended) or legacy `nvrmloqs3=1` on **any** NVIDIA PCI GPU (`0x10de`) when ACPI S3 is active (`IOPMDeepIdleSupported=False`).
   - If `pciRestoreAfterWake() && gpuAnswers()` fails immediately on `setPowerState(1)` because the PCIe root port or GPU needs extra link-training settle time after D3cold, NVRM retries up to 10 × 50 ms (zero overhead when the first attempt succeeds).
2. **Dynamic Multi-OEM ACPI Display MUX Discovery & Restore (`NVRM`)**:
   - Dynamically discovers the GPU's `acpi-path` and child ACPI display node exposing `MXDM` / `MXDS` (plus optional `DMMP` / `DLRP` / `LRST` when present), instead of hardcoding a single Lenovo board path.
   - Tries standard discrete switch sequences (`MXDS(0x11)`, falling back to `MXDS(0x12)` and `MXDS(2)`) if the firmware reset the panel route to the iGPU across S3.
   - On **desktops and dGPU-only laptops without an iGPU / ACPI MUX**, safely logs `S3 wake: no ACPI eDP MUX found (dGPU-only / desktop mode)` and skips MUX calls with zero errors.
3. **Universal EDID Fallback Recovery (`NVRMFB`)**:
   - Retains the pre-sleep validated EDID for **both internal eDP panels and external DP/HDMI displays** if NVIDIA temporarily reports its 128-byte `NVD:0000` fallback EDID during S3 wake, without interfering with real monitor swaps.

## Supported Machine Classes

| Machine Profile | Active Layers on S3 Wake | Boot-Arg |
| :--- | :--- | :--- |
| **Laptops with ACPI Display MUX (Intel & AMD, Discrete mode)** | PCIe settle retry + dynamic `MXDM`/`MXDS`/`LRST` MUX restore + internal eDP EDID restore | `nvrms3fix=1` (or `nvrmloqs3=1`) |
| **dGPU-only Laptops (no active iGPU / no ACPI MUX)** | PCIe settle retry + clean MUX skip + internal eDP EDID restore | `nvrms3fix=1` |
| **Desktops (DP / HDMI, no iGPU)** | PCIe settle retry + clean MUX skip + external DP/HDMI EDID restore | `nvrms3fix=1` |

> [!NOTE]
> ACPI S3 requires `IOPMDeepIdleSupported=False` in macOS (`pmset -a hibernatemode 0 standby 0 autopoweroff 0 powernap 0` recommended, and no custom Deep Idle SSDT). Machines that only support Modern Standby (S0ix) cannot enter ACPI S3.

## Pre-install & Sleep Diagnostics

Run the read-only pre-install checker before installing:

```sh
/usr/bin/python3 install.py check
```

To inspect the most recent wake trace on any RTX/GTX machine (desktop or laptop):

```sh
/usr/bin/python3 diagnose.py --connector edp --screen dark
```

## Build from Source (`v3.4-nvk` / HighDelay)

`patches/0001-universal-s3-wake.patch` targets HighDelay `v3.4-nvk` cleanly:

```sh
bash scripts/build.sh ./out
```

Run the test suite:

```sh
/usr/bin/python3 -m unittest discover -s tests -v
/usr/bin/python3 tests/test_loq_panel.py <patched-driver-dir>
```

You can also toggle `nvrms3fix=1` and apply the recommended `pmset` S3 power settings in one click inside **NVControl** (`v1.6.3+` -> **3D & Performance**).
