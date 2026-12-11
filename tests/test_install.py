#!/usr/bin/env python3
"""Exercise the installer transaction with an isolated set of kext paths."""

from contextlib import redirect_stdout
from importlib.util import module_from_spec, spec_from_file_location
from io import StringIO
import os
from pathlib import Path
import plistlib
import shutil
import tempfile
import unittest
from unittest.mock import patch


location = Path(__file__).resolve().parents[1] / "install.py"
spec = spec_from_file_location("loq_installer", location)
installer = module_from_spec(spec)
spec.loader.exec_module(installer)


class InstallTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        self.names = list(installer.KEXTS)
        self.ext = root / "Extensions"
        self.aux = root / "AuxKC"
        self.backups = root / "Backups"
        self.backups.mkdir()
        self.aux.write_bytes(b"existing")
        self.before = {"com.apple.nke.rvi": ("2.1.0", "/Library/Apple/RVI.kext", "RVI")}
        for name in self.names:
            for directory, value in ((self.ext, b"stock"), (root / "payload", b"patched")):
                file = installer.executable(directory, name)
                file.parent.mkdir(parents=True)
                file.write_bytes(value)
            kext = installer.KEXTS[name]
            self.before[f"com.nullmoth.{name}"] = (
                kext["version"], str(installer.bundle(self.ext, name)), kext["stock_uuid"]
            )

        self.after = dict(self.before)
        for name in self.names:
            kext = installer.KEXTS[name]
            self.after[f"com.nullmoth.{name}"] = (
                kext["version"], str(installer.bundle(self.ext, name)), kext["uuid"]
            )

        methods = patch.multiple(
            installer, AUXKC=self.aux, EXTENSIONS=self.ext, BACKUPS=self.backups, HERE=root,
            preflight=lambda require_payload=False: (self.before, self.names),
            verify_payload=lambda directory, name: None,
            copy_bundle=shutil.copytree,
            build_auxkc=lambda out, before: out.write_bytes(b"linked"),
            inventory=lambda out: self.after,
            macos_build=lambda: "25G241",
        )
        methods.start()
        self.addCleanup(methods.stop)

    def test_install_replaces_the_matched_pair(self):
        with redirect_stdout(StringIO()):
            installer.install()
        self.assertEqual(self.aux.read_bytes(), b"linked")
        [backup] = self.backups.iterdir()
        self.assertEqual((backup / self.aux.name).read_bytes(), b"existing")
        for name in self.names:
            self.assertEqual(installer.executable(self.ext, name).read_bytes(), b"patched")
            self.assertEqual(installer.executable(backup / "original", name).read_bytes(), b"stock")
        self.assertTrue((backup / "receipt.json").is_file())

    def test_a_dropped_auxkc_dependency_rolls_back_both_kexts(self):
        self.after.pop("com.apple.nke.rvi")
        with redirect_stdout(StringIO()), self.assertRaisesRegex(RuntimeError, "com.apple.nke.rvi"):
            installer.install()
        self.assertEqual(self.aux.read_bytes(), b"existing")
        for name in self.names:
            self.assertEqual(installer.executable(self.ext, name).read_bytes(), b"stock")

    def test_failure_replacing_the_second_bundle_restores_the_first(self):
        work = installer.work_directory()
        shutil.copytree(installer.bundle(installer.HERE / "payload", self.names[0]),
                        installer.bundle(work / "stage", self.names[0]))
        with self.assertRaises(FileNotFoundError), installer.replace_bundles(work, self.names):
            self.fail("Both bundles must exist before the transaction finishes")
        for name in self.names:
            self.assertEqual(installer.executable(self.ext, name).read_bytes(), b"stock")

    def test_already_patched_is_a_no_op(self):
        self.names.clear()
        with redirect_stdout(StringIO()):
            installer.install()
        self.assertEqual(self.aux.read_bytes(), b"existing")
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_explicit_rollback_restores_the_stock_pair_and_collection(self):
        with redirect_stdout(StringIO()):
            installer.install()
        [backup] = self.backups.iterdir()
        original_stat = Path.stat

        def root_owned_backup(path, *args, **kwargs):
            stats = original_stat(path, *args, **kwargs)
            if path == backup:
                fields = list(stats)
                fields[4] = 0  # st_uid
                return os.stat_result(fields)
            return stats

        with patch.object(Path, "stat", root_owned_backup), redirect_stdout(StringIO()):
            installer.rollback(backup)
        self.assertEqual(self.aux.read_bytes(), b"existing")
        for name in self.names:
            self.assertEqual(installer.executable(self.ext, name).read_bytes(), b"stock")


class DiagnosticsTest(unittest.TestCase):
    def _mock_uname(self, machine="x86_64", release="25.7.1"):
        return os.uname_result(("Darwin", "host", release, "ver", machine))

    def _mock_run_factory(self, gpu_ok=True, nvidia_present=True, lcd_ok=True, deep_idle=False, bootargs="nvrms3fix=1", hybrid_igpu=False):
        peg1 = [{
            "IORegistryEntryName": "PEG1",
            "IORegistryEntryLocation": "10000",
            "IORegistryEntryChildren": [{
                "IORegistryEntryName": "PEGP",
                "IORegistryEntryLocation": "0",
                "IORegistryEntryChildren": [{
                    "IORegistryEntryName": "LCD0",
                    "IORegistryEntryLocation": "8000a450",
                }],
            }],
        }] if lcd_ok else []
        pci = [{
            "class-code": bytes.fromhex("00000300"),
            "vendor-id": bytes.fromhex("de100000" if nvidia_present else "02100000"),
            "device-id": bytes.fromhex("e1280000" if gpu_ok else "84280000"),
            "subsystem-vendor-id": bytes.fromhex("aa170000"),
            "subsystem-id": bytes.fromhex("063d0000" if gpu_ok else "99990000"),
            "acpi-path": "IOACPIPlane:/_SB/PC00/PEG1@10000/PEGP@0",
        }]
        if hybrid_igpu:
            pci.append({
                "class-code": bytes.fromhex("00000300"),
                "vendor-id": bytes.fromhex("86800000"),
                "device-id": bytes.fromhex("a0a70000"),
                "subsystem-vendor-id": bytes.fromhex("aa170000"),
                "subsystem-id": bytes.fromhex("063d0000"),
            })
        pm = [{"IOPMDeepIdleSupported": deep_idle}]

        def fake_run(*args):
            if args[:2] == ("/usr/bin/sw_vers", "-productVersion"):
                return b"26.7.1\n"
            if args[:2] == ("/usr/bin/sw_vers", "-buildVersion"):
                return b"25G241\n"
            if args[:5] == ("/usr/sbin/ioreg", "-p", "IOACPIPlane", "-n", "PEG1"):
                return plistlib.dumps(peg1) if peg1 else b""
            if args[:4] == ("/usr/sbin/ioreg", "-p", "IOACPIPlane", "-n"):
                return plistlib.dumps(peg1) if lcd_ok else b""
            if args[:4] == ("/usr/sbin/ioreg", "-a", "-r", "-c") and args[4] == "IOPCIDevice":
                return plistlib.dumps(pci)
            if args[:4] == ("/usr/sbin/ioreg", "-a", "-r", "-c") and args[4] == "IOPMrootDomain":
                return plistlib.dumps(pm)
            if args == ("/usr/sbin/sysctl", "-n", "kern.bootargs"):
                return bootargs.encode()
            raise AssertionError(f"Unexpected command: {args}")

        return fake_run

    def test_diagnostics_reports_all_failures_without_stopping_early(self):
        with patch.object(installer.os, "uname", return_value=self._mock_uname()), \
             patch.object(installer, "run", side_effect=self._mock_run_factory(gpu_ok=False, nvidia_present=False, lcd_ok=False, deep_idle=True, bootargs="")), \
             patch.object(installer, "inventory", return_value={}):
            _, changes, checks, failures = installer.diagnose_preflight(check_payload=False)
        self.assertEqual(changes, [])
        statuses = {label: status for status, label, _ in checks}
        self.assertEqual(statuses["Platform"], "PASS")
        self.assertEqual(statuses["GPU Profile"], "FAIL")
        self.assertEqual(statuses["ACPI eDP MUX"], "INFO")
        self.assertEqual(statuses["Sleep Mode"], "WARN")
        self.assertEqual(statuses["Boot-Arg"], "INFO")
        self.assertGreaterEqual(len(failures), 2)
        out = StringIO()
        with redirect_stdout(out):
            installer.print_diagnostics(checks, failures, changes)
        self.assertIn("NOT ELIGIBLE", out.getvalue())
        self.assertIn("1002:2884 [17aa:9999]", out.getvalue())
        self.assertIn("IOPMDeepIdleSupported=True", out.getvalue())

    def test_diagnostics_accepts_any_nvidia_gpu_even_without_igpu_or_acpi_mux(self):
        with patch.object(installer.os, "uname", return_value=self._mock_uname()), \
             patch.object(installer, "run", side_effect=self._mock_run_factory(gpu_ok=False, nvidia_present=True, lcd_ok=False, deep_idle=False, bootargs="nvrms3fix=1")), \
             patch.object(installer, "inventory", return_value={}):
            _, _, checks, _ = installer.diagnose_preflight(check_payload=False)
        statuses = {label: status for status, label, _ in checks}
        self.assertEqual(statuses["GPU Profile"], "PASS")
        self.assertEqual(statuses["Graphics Mode"], "PASS")
        self.assertEqual(statuses["ACPI eDP MUX"], "INFO")
        self.assertEqual(statuses["Boot-Arg"], "PASS")

    def test_diagnostics_warns_on_hybrid_igpu_and_blocks_missing_payload_for_install(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(installer, "HERE", root), \
                 patch.object(installer.os, "uname", return_value=self._mock_uname()), \
                 patch.object(installer, "run", side_effect=self._mock_run_factory(gpu_ok=True, lcd_ok=True, hybrid_igpu=True)), \
                 patch.object(installer, "inventory", return_value={}):
                _, _, checks_check, _ = installer.diagnose_preflight(check_payload=True, require_payload=False)
                _, _, checks_install, _ = installer.diagnose_preflight(check_payload=True, require_payload=True)
            statuses_check = {label: status for status, label, _ in checks_check}
            statuses_install = {label: status for status, label, _ in checks_install}
            self.assertEqual(statuses_check["Graphics Mode"], "WARN")
            self.assertEqual(statuses_check["Payload"], "WARN")
            self.assertEqual(statuses_install["Payload"], "FAIL")

    def test_diagnostics_ready_to_install_on_matching_stock_system(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            entries = {}
            for ident, (ver, uuid) in installer.KIT["companions"].items():
                chosen_uuid = uuid if isinstance(uuid, str) else uuid[0]
                entries[ident] = (ver, f"/Library/Extensions/{ident}.kext", chosen_uuid)
            plists = {}
            for name, spec in installer.KEXTS.items():
                exe = installer.executable(ext, name)
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"stock")
                plist = installer.info_plist(ext, name)
                plist.write_bytes(b"plist")
                plists[plist] = spec["plist_sha256"]
                entries[f"com.nullmoth.{name}"] = (spec["version"], str(installer.bundle(ext, name)), spec["stock_uuid"])

            def fake_digest(path):
                return plists[path]

            def fake_uuid(path):
                return installer.KEXTS[path.name]["stock_uuid"]

            with patch.object(installer, "EXTENSIONS", ext), \
                 patch.object(installer.os, "uname", return_value=self._mock_uname()), \
                 patch.object(installer, "run", side_effect=self._mock_run_factory(gpu_ok=True, lcd_ok=True, deep_idle=False)), \
                 patch.object(installer, "inventory", return_value=entries), \
                 patch.object(installer, "digest", side_effect=fake_digest), \
                 patch.object(installer, "binary_uuid", side_effect=fake_uuid), \
                 patch.object(installer, "verify_payload", return_value=None):
                _, changes, checks, failures = installer.diagnose_preflight(check_payload=False)
            self.assertEqual(failures, [])
            self.assertEqual(changes, list(installer.KEXTS))
            self.assertTrue(all(st == "PASS" for st, _, _ in checks))

    def test_diagnostics_accepts_other_3_4_build_uuids_and_25g214(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            entries = {}
            for ident, (ver, _) in installer.KIT["companions"].items():
                entries[ident] = ("3.4.1", f"/Library/Extensions/{ident}.kext", "AAAAAAAA-BBBB-CCCC-DDDD-111111111111")
            for name, spec in installer.KEXTS.items():
                exe = installer.executable(ext, name)
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"public-v3.4-stock")
                installer.info_plist(ext, name).write_bytes(b"different-plist")
                entries[f"com.nullmoth.{name}"] = ("3.4.1", str(installer.bundle(ext, name)), "EEEEEEEE-FFFF-0000-1111-222222222222")

            def fake_run(*args):
                if args[:2] == ("/usr/bin/sw_vers", "-buildVersion"):
                    return b"25G214\n"
                return self._mock_run_factory(gpu_ok=True, lcd_ok=True, deep_idle=False)(*args)

            with patch.object(installer, "EXTENSIONS", ext), \
                 patch.object(installer.os, "uname", return_value=self._mock_uname(release="25.6.0")), \
                 patch.object(installer, "run", side_effect=fake_run), \
                 patch.object(installer, "inventory", return_value=entries), \
                 patch.object(installer, "binary_uuid", return_value="EEEEEEEE-FFFF-0000-1111-222222222222"):
                _, changes, checks, failures = installer.diagnose_preflight(check_payload=False)
            self.assertEqual(failures, [])
            self.assertEqual(changes, list(installer.KEXTS))
            self.assertTrue(any("25G214" in detail for _, label, detail in checks if label == "Platform"))

            # Incompatible major/minor branch (e.g. 3.2) must still be rejected.
            entries["com.nullmoth.NVAccel"] = ("3.2", "/Library/Extensions/NVAccel.kext", "1234")
            with patch.object(installer, "EXTENSIONS", ext), \
                 patch.object(installer.os, "uname", return_value=self._mock_uname(release="25.6.0")), \
                 patch.object(installer, "run", side_effect=fake_run), \
                 patch.object(installer, "inventory", return_value=entries), \
                 patch.object(installer, "binary_uuid", return_value="EEEEEEEE-FFFF-0000-1111-222222222222"):
                _, _, _, mismatch_failures = installer.diagnose_preflight(check_payload=False)
            self.assertTrue(any("NVAccel" in f for f in mismatch_failures))

    def test_build_auxkc_passes_allow_missing_kdk_and_volume_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            kext_dir = Path(tmp) / "Dummy.kext"
            kext_dir.mkdir()
            recorded = []

            def fake_run(*args):
                recorded.append(list(args))
                return b""

            with patch.object(installer, "run", side_effect=fake_run):
                installer.build_auxkc(Path(tmp) / "out.kc", {"com.example.Dummy": ("1.0", str(kext_dir), "UUID")})
            self.assertEqual(len(recorded), 1)
            cmd = recorded[0]
            self.assertIn("--allow-missing-kdk", cmd)
            idx = cmd.index("--volume-root")
            self.assertEqual(cmd[idx + 1], "/")
            self.assertIn(str(kext_dir), cmd)


if __name__ == "__main__":
    unittest.main()
