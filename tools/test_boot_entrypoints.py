#!/usr/bin/env python3
"""Negative controls for boot verdicts, deadline logs, and strict preflight."""

from contextlib import redirect_stdout
from io import StringIO
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import arena_test
from boot_evidence import stage, write_json
import boot_stock
import mtest
import qualify


class BootEntryPointTests(unittest.TestCase):
    def test_interleaved_console_and_shutdown(self):
        serial = "\n".join([
            *(f"m1:test:{name}: PASS" for name in boot_stock.EXPECTED_TESTS),
            "m1: RESULT PASS (8/8)",
            "m15: DIAGNOSTIC PASS (5/5; XF NOT RUN)",
            "arena> servicemgr: ready",
            "shutdown",
            "[desktop] session ready",
            "shutting down...",
            "[arena INFO  kernel] shutdown requested by pid 169 through its Power cap",
            "halting via UEFI ResetSystem(shutdown)",
            "",
        ])
        with redirect_stdout(StringIO()):
            self.assertTrue(boot_stock.smoke_pass(serial, 0, 1))
            self.assertFalse(boot_stock.smoke_pass(serial, 1, 1))
            for marker in ("arena>", "shutting down...", "through its Power cap", "halting via",
                           "XF NOT RUN", "m1: RESULT PASS (8/8)"):
                with self.subTest(marker=marker):
                    self.assertFalse(boot_stock.smoke_pass(serial.replace(marker, ""), 0, 1))

    def test_build_failure_and_timeout_logs_survive_later_success(self):
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(StringIO()):
            directory = Path(temporary)
            failed = directory / "failed.log"
            with self.assertRaises(subprocess.CalledProcessError):
                stage([sys.executable, "-c", "print('build failed'); raise SystemExit(19)"],
                      failed, None, 5)
            timeout = directory / "timeout.log"
            with self.assertRaises(subprocess.TimeoutExpired):
                stage([sys.executable, "-u", "-c", "import time; print('still here'); time.sleep(60)"],
                      timeout, None, 2)
            stage([sys.executable, "-c", "print('built')"], directory / "success.log", None, 5)
            self.assertEqual(failed.read_text(), "build failed\n")
            self.assertEqual(timeout.read_text(), "still here\n")

    def test_strict_preflight_rejects_missing_targets_and_stock_backend(self):
        actual = {"canonical_path": True, "qemu": {"classification": "stock QEMU"},
                  "libcore": {}, "firmware": {"matches_phase15_package": True}}
        issues = arena_test.qualify_preconditions({}, actual, {"dirty": False})
        self.assertTrue(any("emulator" in issue for issue in issues))
        for target in arena_test.OFFICIAL_LIBCORE:
            self.assertTrue(any(target in issue for issue in issues))

    def test_qemu_failure_and_boot_timeout_preserve_serial_and_stderr(self):
        with tempfile.TemporaryDirectory(prefix="arena-boot-test-", dir="/tmp") as temporary:
            directory = Path(temporary)
            image = directory / "dummy.img"
            image.write_bytes(b"test data")
            for label, code, expected in (
                ("bad-accel", "raise SystemExit(1)", 1),
                ("early-exit", "", 97),
                ("hung", "import time; time.sleep(60)", None),
            ):
                with self.subTest(label=label):
                    attempt = directory / label
                    attempt.mkdir()
                    command = [sys.executable, "-u", "-c",
                               "import sys; print('partial serial'); "
                               f"print('emulator {label}', file=sys.stderr); {code}"]
                    with (patch.dict(os.environ, ARENA_QEMU=shlex.join(command),
                                     ARENA_OVMF_CODE=str(image), ARENA_OVMF_VARS=str(image)),
                          patch.object(mtest, "_current_attempt_dir", return_value=None)):
                        argv = (label, image, [], image)
                        options = {"output_dir": attempt, "socket_dir": directory, "timeout_s": 2}
                        if expected is None:
                            with self.assertRaises(subprocess.TimeoutExpired):
                                mtest.boot(*argv, **options)
                        else:
                            rc, _serial, _elapsed = mtest.boot(*argv, **options)
                            self.assertEqual(rc, expected)
                    self.assertEqual((attempt / f"serial-{label}.log").read_text(),
                                     "partial serial\n")
                    self.assertEqual((attempt / f"qemu-stderr-{label}.log").read_text(),
                                     f"emulator {label}\n")

    def test_incomplete_receipt_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            (path / "run.json").write_text('{"verdict": "PASS"}')
            with self.assertRaises(FileNotFoundError):
                qualify.verify(path)

    def test_changed_candidate_bytes_fail_before_guest_receipts(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            (path / "regression.log").write_text("ALL TESTS PASSED (121 test suites)\n")
            write_json(path / "preflight.json", {"accelerator_initialized": True})
            efi, esp = path / "arena-boot.efi", path / "arena-esp.img"
            efi.write_bytes(b"candidate EFI")
            esp.write_bytes(b"candidate ESP")
            phase15 = qualify.phase15
            manifest = phase15.read_manifest(phase15.MANIFEST_DEFAULT)
            manifest["strict_arenaos_image"].update(efi_sha256=phase15.sha256(efi),
                                                    esp_sha256=phase15.sha256(esp))
            write_json(path / "candidate.json", manifest)
            efi.write_bytes(b"different EFI")
            with self.assertRaisesRegex(RuntimeError, "artifacts or approved backend"):
                qualify.verify(path, {"regression_exit": 0})


if __name__ == "__main__":
    unittest.main()
