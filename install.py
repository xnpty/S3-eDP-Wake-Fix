#!/usr/bin/env python3
"""Install or roll back the matched LOQ NVRM and NVRMFB kexts."""

import argparse
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
from uuid import UUID


HERE = Path(__file__).resolve().parent
KIT = json.loads((HERE / "kit.json").read_text())
NAME = KIT["name"]
KEXTS = KIT["kexts"]
EXTENSIONS = Path("/Library/Extensions")
AUXKC = Path("/Library/KernelCollections/AuxiliaryKernelExtensions.kc")
BASE_KC = Path("/System/Library/KernelCollections")
BACKUPS = Path("/Library/NullMoth")
PREFIX = "LOQ-S3-eDP-"
GPU_PATH = "IOACPIPlane:/_SB/PC00/PEG1@10000/PEGP@0"
LCD_PATH = f"{GPU_PATH}/LCD0@8000a450"
GPU_PCI = {
    "vendor-id": "de100000",
    "device-id": "e1280000",
    "subsystem-vendor-id": "aa170000",
    "subsystem-id": "063d0000",
}


def run(*args):
    result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode:
        output = (result.stderr + result.stdout).decode(errors="replace").strip()
        raise RuntimeError(f"{Path(args[0]).name} failed\n{output}")
    return result.stdout


def digest(file):
    with file.open("rb") as stream:
        result = sha256()
        for data in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(data)
        return result.hexdigest()


def bundle(directory, name):
    return directory / f"{name}.kext"


def executable(directory, name):
    return bundle(directory, name) / "Contents" / "MacOS" / name


def info_plist(directory, name):
    return bundle(directory, name) / "Contents" / "Info.plist"


def binary_uuid(file):
    with file.open("rb") as stream:
        header = stream.read(32)
        if header[:8] != bytes.fromhex("cffaedfe07000001"):
            raise RuntimeError(f"Expected an x86_64 Mach-O executable at {file}")
        count, length = struct.unpack_from("<II", header, 16)
        if length > 1024 * 1024 or count > length // 8:
            raise RuntimeError(f"Invalid Mach-O header at {file}")
        commands = stream.read(length)
    offset = 0
    for _ in range(count):
        command, size = struct.unpack_from("<II", commands, offset)
        if size < 8 or offset + size > len(commands):
            break
        if command == 0x1B and size == 24:
            return str(UUID(bytes=commands[offset + 8:offset + 24])).upper()
        offset += size
    raise RuntimeError(f"Missing Mach-O UUID at {file}")


def inventory(file):
    entries = {}
    output = run("/usr/bin/kmutil", "inspect", "-V", "release", "--no-header",
                 "--show-kext-uuids", "-A", str(file)).decode()
    for line in output.splitlines():
        if line.count("\t") < 3:
            continue
        identifier, version, location, uuid = line.split("\t", 3)
        if identifier in entries:
            raise RuntimeError(f"Duplicate AuxKC bundle {identifier}")
        entries[identifier] = (version, location, uuid.strip().strip("()").upper())
    if not entries:
        raise RuntimeError(f"No bundles found in {file}")
    return entries


def ioreg_nodes(*args):
    raw = run("/usr/sbin/ioreg", *args)
    if not raw.strip():
        return []
    return plistlib.loads(raw)


def detected_display_adapters():
    try:
        nodes = ioreg_nodes("-a", "-r", "-c", "IOPCIDevice", "-d", "1")
    except (OSError, RuntimeError, plistlib.InvalidFileException):
        return []
    adapters = []
    for node in nodes:
        keys = ("class-code", "vendor-id", "device-id", "subsystem-vendor-id", "subsystem-id")
        values = [node.get(key, b"") for key in keys]
        if not all(isinstance(value, bytes) and len(value) <= 4 for value in values):
            continue
        pci_class, vendor, device, subvendor, subsystem = [int.from_bytes(value, "little") for value in values]
        if pci_class >> 16 != 3 or not vendor or not device:
            continue
        identity = f"{vendor:04x}:{device:04x}"
        if subvendor and subsystem:
            identity += f" [{subvendor:04x}:{subsystem:04x}]"
        adapters.append(identity)
    return adapters


def has_loq_edp_mux():
    nodes = ioreg_nodes("-p", "IOACPIPlane", "-n", "PEG1", "-a", "-r", "-d", "3")
    for peg1 in nodes:
        if (peg1.get("IORegistryEntryName") != "PEG1" or
                str(peg1.get("IORegistryEntryLocation", "")).lower() != "10000"):
            continue
        for pegp in peg1.get("IORegistryEntryChildren", ()):
            if (pegp.get("IORegistryEntryName") != "PEGP" or
                    str(pegp.get("IORegistryEntryLocation", "")).lower() != "0"):
                continue
            for child in pegp.get("IORegistryEntryChildren", ()):
                if (child.get("IORegistryEntryName") == "LCD0" and
                        str(child.get("IORegistryEntryLocation", "")).lower() == "8000a450"):
                    return True
    return False


def boot_args_text():
    try:
        return run("/usr/sbin/sysctl", "-n", "kern.bootargs").decode(errors="replace").strip()
    except (OSError, RuntimeError):
        return ""


def deep_idle_supported():
    try:
        nodes = ioreg_nodes("-a", "-r", "-c", "IOPMrootDomain", "-d", "1")
    except (OSError, RuntimeError, plistlib.InvalidFileException):
        return None
    for node in nodes:
        if "IOPMDeepIdleSupported" in node:
            return bool(node["IOPMDeepIdleSupported"])
    return False


def macos_build():
    return run("/usr/bin/sw_vers", "-buildVersion").decode().strip()


def version_compatible(installed_ver, expected_ver):
    return (
        installed_ver == expected_ver
        or installed_ver.startswith(f"{expected_ver}.")
        or installed_ver == "0.1"
    )


def diagnose_preflight(check_payload=True, require_payload=False):
    """Run full pre-install diagnostics without stopping at the first failure."""
    checks = []
    failures = []

    def record(status, label, detail):
        checks.append((status, label, detail))
        if status == "FAIL":
            failures.append(f"{label}: {detail}")

    # 1. Platform / OS check
    uname = os.uname()
    try:
        prod_ver = run("/usr/bin/sw_vers", "-productVersion").decode().strip()
        build_ver = macos_build()
        os_desc = f"macOS {prod_ver} ({build_ver}), {uname.machine}"
    except (OSError, RuntimeError):
        os_desc = f"Darwin {uname.release}, {uname.machine}"
    darwin_major = int(uname.release.split(".")[0]) if uname.release.split(".")[0].isdigit() else 0
    if uname.machine == "x86_64" and darwin_major >= 24:
        record("PASS", "Platform", os_desc)
    else:
        record("FAIL", "Platform", f"{os_desc} — this kit requires Intel (x86_64) macOS 15 Sequoia or newer (Darwin 24+)")

    # 2. Universal NVIDIA PCI GPU & ACPI display MUX discovery
    adapters = detected_display_adapters()
    nvidia_nodes = []
    try:
        pci_nodes = ioreg_nodes("-a", "-r", "-c", "IOPCIDevice", "-d", "1")
        for node in pci_nodes:
            cls = node.get("class-code", b"")
            vid = node.get("vendor-id", b"")
            did = node.get("device-id", b"")
            svid = node.get("subsystem-vendor-id", b"")
            sid = node.get("subsystem-id", b"")
            if not all(isinstance(v, bytes) and len(v) <= 4 for v in (cls, vid, did)):
                continue
            if int.from_bytes(cls, "little") >> 16 == 3 and int.from_bytes(vid, "little") == 0x10de:
                nvidia_nodes.append((
                    int.from_bytes(did, "little"),
                    int.from_bytes(svid, "little") if isinstance(svid, bytes) and svid else 0,
                    int.from_bytes(sid, "little") if isinstance(sid, bytes) and sid else 0,
                    node.get("acpi-path"),
                ))
    except (OSError, RuntimeError, plistlib.InvalidFileException) as error:
        record("FAIL", "GPU Profile", f"Could not query IOPCIDevice in IORegistry ({error})")
    else:
        if nvidia_nodes:
            did, svid, sid, acpi_path = nvidia_nodes[0]
            sub = f" [{svid:04x}:{sid:04x}]" if svid and sid else ""
            record("PASS", "GPU Profile", f"NVIDIA GPU 10de:{did:04x}{sub} at {acpi_path or 'ACPI unavailable'}")
            igpus = [adapter for adapter in adapters if adapter.startswith("8086:")]
            if igpus:
                record("WARN", "Graphics Mode",
                       f"Intel iGPU detected alongside NVIDIA ({', '.join(adapters)}) — verify BIOS is set to Discrete Graphics (dGPU-only)")
            elif adapters:
                record("PASS", "Graphics Mode", "Discrete-only PCI display configuration (no active iGPU detected)")
        else:
            found_text = ", ".join(adapters) if adapters else "none reported"
            record("FAIL", "GPU Profile", f"No NVIDIA PCI GPU detected ({found_text})")

    # 3. Optional ACPI eDP MUX check (present on Optimus/MUX laptops, absent on dGPU-only/desktop rigs)
    try:
        lcd_matched = has_loq_edp_mux()
        if not lcd_matched and nvidia_nodes and isinstance(nvidia_nodes[0][3], str):
            acpi_leaf = nvidia_nodes[0][3].split("/")[-1].split("@")[0]
            for gpu_node in ioreg_nodes("-p", "IOACPIPlane", "-n", acpi_leaf, "-a", "-r", "-d", "2"):
                if any(str(ch.get("IORegistryEntryName", "")).startswith(("LCD", "EDP")) for ch in gpu_node.get("IORegistryEntryChildren", ())):
                    lcd_matched = True
                    break
    except (OSError, RuntimeError, plistlib.InvalidFileException) as error:
        record("INFO", "ACPI eDP MUX", f"Skipped ACPI MUX scan ({error}) — PCIe & EDID S3 recovery remain active")
    else:
        if lcd_matched:
            record("PASS", "ACPI eDP MUX", "ACPI panel MUX child detected (MXDM/MXDS save+restore active across S3)")
        else:
            record("INFO", "ACPI eDP MUX", "No ACPI eDP MUX child found (dGPU-only laptop or desktop mode; PCIe + EDID recovery active)")

    # 4. ACPI S3 vs Deep Idle check
    deep_idle = deep_idle_supported()
    if deep_idle is True:
        record("WARN", "Sleep Mode",
               "IOPMDeepIdleSupported=True — disable custom Deep Idle SSDT in OpenCore so macOS enters ACPI S3")
    elif deep_idle is False:
        record("PASS", "Sleep Mode", "IOPMDeepIdleSupported=False (ACPI S3 path active)")
    else:
        record("WARN", "Sleep Mode", "Could not read IOPMDeepIdleSupported from IOPMrootDomain")

    # 5. Boot-arg check
    args_tokens = boot_args_text().split()
    if "nvrms3fix=1" in args_tokens:
        record("PASS", "Boot-Arg", "nvrms3fix=1 is active in kern.bootargs")
    elif "nvrmloqs3=1" in args_tokens:
        record("PASS", "Boot-Arg", "nvrmloqs3=1 (legacy alias) is active in kern.bootargs")
    else:
        record("INFO", "Boot-Arg", "nvrms3fix=1 not yet active (add nvrms3fix=1 to OpenCore boot-args before rebooting)")

    # 6. AuxKC, HighDelay companions, and installed NVRM / NVRMFB
    entries = {}
    changes = []
    tag = KIT["driver_source"]["tag"]
    try:
        entries = inventory(AUXKC)
    except (OSError, RuntimeError) as error:
        record("FAIL", "AuxKC", f"Could not inspect {AUXKC} ({error})")
    else:
        for identifier, (version, expected_uuids) in KIT["companions"].items():
            allowed_uuids = [expected_uuids] if isinstance(expected_uuids, str) else list(expected_uuids)
            actual = entries.get(identifier)
            if actual and version_compatible(actual[0], version):
                suffix = f" ({actual[2]})" if actual[2] in allowed_uuids else f" ({actual[2]}, compatible {version} build)"
                record("PASS", f"Companion {identifier}", f"{actual[0]}{suffix}")
            else:
                actual_desc = f"{actual[0]} ({actual[2]})" if actual else "not installed"
                record("FAIL", f"Companion {identifier}",
                       f"found {actual_desc}; install matching HighDelay {tag} base driver first (expected {version}.x)")

        for name, spec in KEXTS.items():
            target = bundle(EXTENSIONS, name)
            identifier = f"com.nullmoth.{name}"
            entry = entries.get(identifier)
            if target.is_symlink() or not target.is_dir() or not entry or entry[1] != str(target) or not version_compatible(entry[0], spec["version"]):
                actual_desc = f"{entry[0]} at {entry[1]}" if entry else "missing"
                record("FAIL", f"Installed {name}",
                       f"found {actual_desc}; expected {spec['version']}.x in {EXTENSIONS}")
                continue
            plist_file = info_plist(EXTENSIONS, name)
            exe_file = executable(EXTENSIONS, name)
            if not plist_file.is_file():
                record("FAIL", f"Installed {name}", f"Missing Info.plist in {target}")
                continue
            try:
                uuid = binary_uuid(exe_file)
            except (OSError, RuntimeError) as error:
                record("FAIL", f"Installed {name}", f"Invalid executable ({error})")
                continue
            if uuid != entry[2]:
                record("FAIL", f"Installed {name}",
                       f"Disk UUID {uuid} differs from AuxKC UUID {entry[2]} (rebuild AuxKC or reinstall base driver)")
            elif uuid == spec["uuid"] and digest(exe_file) == spec["binary_sha256"]:
                record("PASS", f"Installed {name}", f"already patched {spec['version']} ({uuid})")
            elif uuid == spec["uuid"]:
                record("FAIL", f"Installed {name}", "Patched executable SHA-256 digest mismatch")
            elif uuid == spec["stock_uuid"] and digest(plist_file) == spec["plist_sha256"]:
                changes.append(name)
                record("PASS", f"Installed {name}", f"stock {entry[0]} ({uuid}) — ready to patch")
            else:
                changes.append(name)
                record("PASS", f"Installed {name}", f"compatible {entry[0]} build ({uuid}) — ready to patch")

    # 7. Release payload verification when payload/ is present beside install.py
    payload_dir = HERE / "payload"
    if check_payload:
        if payload_dir.is_dir():
            for name in KEXTS:
                try:
                    verify_payload(payload_dir, name)
                except (OSError, RuntimeError) as error:
                    record("FAIL", f"Payload {name}", str(error))
                else:
                    record("PASS", f"Payload {name}", f"checksum, UUID ({KEXTS[name]['uuid']}), and signature verified")
        elif require_payload:
            record("FAIL", "Payload", f"Missing payload/ directory beside {HERE.name} — download the release ZIP to install")
        else:
            record("WARN", "Payload", f"No payload/ directory beside {HERE.name} (source-only checkout)")

    return entries, changes, checks, failures


def print_diagnostics(checks, failures, changes):
    print(f"=== {NAME} {KIT['version']} Pre-Install Diagnostics ===")
    for status, label, detail in checks:
        print(f"  [{status:4s}] {label}: {detail}")
    if failures:
        print(f"Verdict: NOT ELIGIBLE ({len(failures)} check(s) failed) — installation blocked.")
        if (HERE / "diagnose.py").is_file():
            print("Tip: Run '/usr/bin/python3 diagnose.py --connector edp --screen dark' after a sleep/wake attempt to collect a report.")
    elif not changes:
        print("Verdict: ALREADY INSTALLED (both release kexts are already patched).")
    else:
        print(f"Verdict: READY TO INSTALL (kexts to update: {', '.join(changes)}).")


def preflight(require_payload=False):
    entries, changes, checks, failures = diagnose_preflight(check_payload=True, require_payload=require_payload)
    print_diagnostics(checks, failures, changes)
    if failures:
        raise RuntimeError(f"Pre-install diagnostics failed ({len(failures)} error(s)). Fix the [FAIL] item(s) above before installing.")
    return entries, changes


def verify_payload(directory, name):
    spec = KEXTS[name]
    if (digest(executable(directory, name)) != spec["binary_sha256"] or
            digest(info_plist(directory, name)) != spec["plist_sha256"] or
            binary_uuid(executable(directory, name)) != spec["uuid"]):
        raise RuntimeError(f"Release payload checksum mismatch for {name}.")
    run("/usr/bin/codesign", "--verify", "--strict", str(bundle(directory, name)))


def copy_bundle(source, target):
    run("/usr/bin/ditto", "--noqtn", str(source), str(target))
    run("/usr/sbin/chown", "-R", "root:wheel", str(target))
    run("/bin/chmod", "-R", "go-w", str(target))


@contextmanager
def install_lock():
    if os.geteuid() != 0:
        raise RuntimeError("Run install or rollback through sudo.")
    BACKUPS.mkdir(exist_ok=True)
    if BACKUPS.is_symlink() or BACKUPS.stat().st_uid != 0:
        raise RuntimeError(f"Expected a root-owned backup directory at {BACKUPS}")
    fd = os.open(BACKUPS / ".loq-s3-edp.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def work_directory():
    work = Path(tempfile.mkdtemp(prefix=PREFIX, dir=BACKUPS))
    (work / "original").mkdir()
    (work / "stage").mkdir()
    return work


@contextmanager
def replace_bundles(work, names):
    moved = []
    try:
        for name in names:
            target = bundle(EXTENSIONS, name)
            original = bundle(work / "original", name)
            staged = bundle(work / "stage", name)
            target.rename(original)
            moved.append((target, original, staged))
            staged.rename(target)
        yield
    except BaseException:
        for target, original, staged in reversed(moved):
            if target.exists():
                target.rename(staged)
            original.rename(target)
        raise


def build_auxkc(out, entries):
    args = [
        "/usr/bin/kmutil", "create", "-V", "release", "-a", "x86_64", "--new", "aux",
        "--volume-root", "/", "--allow-missing-kdk",
    ]
    kernel = Path("/System/Library/Kernels/kernel")
    if kernel.is_file():
        args.extend(["--kernel", str(kernel)])
    args.extend([
        "--explicit-only",
        "-B", str(BASE_KC / "BootKernelExtensions.kc"),
        "-S", str(BASE_KC / "SystemKernelExtensions.kc"), "-A", str(out),
        "--no-authorization",
    ])
    for _, installed, _ in sorted(entries.values()):
        if not Path(installed).is_dir():
            raise RuntimeError(f"Existing AuxKC bundle is missing at {installed}")
        args.extend(["--bundle-path", installed])
    run(*args)


def macos_build():
    return run("/usr/bin/sw_vers", "-buildVersion").decode().strip()


def install():
    before, names = preflight(require_payload=True)
    if not names:
        print("Both release kexts are already installed.")
        return
    work = work_directory()
    print(f"Backup directory {work}", flush=True)
    old_aux = work / AUXKC.name
    shutil.copy2(AUXKC, old_aux)
    original_digests = {name: digest(executable(EXTENSIONS, name)) for name in names}
    for name in names:
        verify_payload(HERE / "payload", name)
        copy_bundle(bundle(HERE / "payload", name), bundle(work / "stage", name))
        verify_payload(work / "stage", name)

    out = work / "linked.kc"
    with replace_bundles(work, names):
        build_auxkc(out, before)
        expected = dict(before)
        for name in names:
            spec = KEXTS[name]
            expected[f"com.nullmoth.{name}"] = (spec["version"], str(bundle(EXTENSIONS, name)), spec["uuid"])
        after = inventory(out)
        if after != expected:
            changed = sorted(key for key in after.keys() | expected.keys() if after.get(key) != expected.get(key))
            raise RuntimeError(f"The linked AuxKC changed unexpected entries: {', '.join(changed)}")
        old_hash = digest(old_aux)
        if digest(AUXKC) != old_hash:
            raise RuntimeError("The system AuxKC changed during the install.")
        out.chmod(AUXKC.stat().st_mode & 0o777)
        receipt = {"macos_build": macos_build(), "previous_aux": old_hash,
                   "installed_aux": digest(out), "original_digests": original_digests}
        (work / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
        out.replace(AUXKC)
    print(f"Installed {NAME}. Apply the OpenCore boot argument and restart once.")
    print(f"Rollback with sudo /usr/bin/python3 install.py rollback '{work}'")


def rollback(backup):
    backup = backup.resolve()
    if backup.parent != BACKUPS.resolve() or not backup.name.startswith(PREFIX) or backup.stat().st_uid != 0:
        raise RuntimeError("Pass the backup directory printed by this installer.")
    receipt = json.loads((backup / "receipt.json").read_text())
    if receipt["macos_build"] != macos_build() or receipt["installed_aux"] != digest(AUXKC):
        raise RuntimeError("The macOS build or AuxKC has changed since installation.")
    old_aux = backup / AUXKC.name
    if digest(old_aux) != receipt["previous_aux"]:
        raise RuntimeError("The original AuxKC backup differs from its recorded checksum.")
    originals = receipt["original_digests"]
    if not originals or set(originals) - KEXTS.keys():
        raise RuntimeError("Unexpected kexts in the rollback receipt.")
    work = work_directory()
    for name, expected in originals.items():
        verify_payload(EXTENSIONS, name)
        if digest(executable(backup / "original", name)) != expected:
            raise RuntimeError(f"The {name} backup differs from its recorded checksum.")
        copy_bundle(bundle(backup / "original", name), bundle(work / "stage", name))
    out = work / "restored.kc"
    shutil.copy2(old_aux, out)
    with replace_bundles(work, originals):
        if digest(AUXKC) != receipt["installed_aux"]:
            raise RuntimeError("The system AuxKC changed during rollback.")
        out.replace(AUXKC)
    print("Restored the original kexts and AuxKC. Restore your EFI backup or remove nvrms3fix=1 / nvrmloqs3=1, then restart.")


def main():
    parser = argparse.ArgumentParser(description=f"{NAME}. {__doc__}")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="Run full pre-install diagnostics without modifying the system")
    commands.add_parser("diagnose", help="Alias for check (run full pre-install diagnostics)")
    commands.add_parser("install", help="Run pre-install diagnostics and install the matched kexts")
    undo = commands.add_parser("rollback", help="Restore the original kexts and AuxKC from a backup")
    undo.add_argument("backup", type=Path)
    args = parser.parse_args()
    if args.command in ("check", "diagnose"):
        preflight()
        return
    with install_lock():
        if args.command == "install":
            install()
        else:
            rollback(args.backup)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError, struct.error) as error:
        raise SystemExit(f"{NAME}: {error}") from None
