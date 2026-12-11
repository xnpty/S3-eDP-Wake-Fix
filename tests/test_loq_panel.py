#!/usr/bin/env python3
"""Compile the patched universal S3 MUX & EDID logic against an isolated fixture."""

from pathlib import Path
import subprocess
import sys
import tempfile


def run_fixture(root: Path) -> None:
    nvrm_src = (root / "kexts/NVRM/NVRM.cpp").read_text()
    state_start = nvrm_src.index("struct S3PanelState")
    state = nvrm_src[state_start:nvrm_src.index("#define NVRM_MAX_HEADS", state_start)]
    impl_start = nvrm_src.index("static IOReturn s3PanelMethod(")
    logic = nvrm_src[impl_start:nvrm_src.index("// Linux order (nvidia_suspend)", impl_start)]

    fb_src = (root / "kexts/NVRMFB/fb/nvrm-fb.cpp").read_text()
    edid_start = fb_src.index("static bool nvrmDefaultEdid(")
    edid_logic = fb_src[edid_start:fb_src.index("void NVRMNVDAFramebuffer::hotplugFire(", edid_start)]

    fixture = Path(__file__).with_name("loq_panel_fixture.cpp").read_text()
    test = (
        fixture.replace("// S3_PANEL_STATE", state)
               .replace("// S3_PANEL_IMPLEMENTATION", logic)
               .replace("// EDID_RESTORE_IMPLEMENTATION", edid_logic)
    )

    with tempfile.TemporaryDirectory(prefix="universal-s3-test-") as tmp:
        code = Path(tmp) / "test.cpp"
        binary = Path(tmp) / "test"
        code.write_text(test)
        subprocess.run(["xcrun", "clang++", "-std=c++17", str(code), "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: test_loq_panel.py <driver-root>")
    run_fixture(Path(sys.argv[1]))
