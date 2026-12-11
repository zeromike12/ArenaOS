#!/usr/bin/env python3
"""Build and boot the ArenaOS diagnostic image with stock QEMU and OVMF."""

import argparse
import importlib.metadata
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

import arena_env
from boot_evidence import ROOT, boot_lock, interrupt_on_term, run_dir, stage, tool_env, write_json
import mtest
from phase15_patched_tcg_boot_receipt import sha256
from test_m1 import EXPECTED_TESTS


def firmware_pair():
    code, variables = (os.environ.get(key) for key in ("ARENA_OVMF_CODE", "ARENA_OVMF_VARS"))
    if code or variables:
        if not code or not variables:
            raise RuntimeError("set both ARENA_OVMF_CODE and ARENA_OVMF_VARS")
        pairs = [(Path(code).resolve(), Path(variables).resolve())]
    else:
        dirs = (Path("/usr/share/OVMF"), Path("/usr/share/edk2/ovmf"),
                Path("/usr/share/edk2/ovmf-x64"), Path("/usr/share/qemu"))
        names = (("OVMF_CODE_4M.fd", "OVMF_VARS_4M.fd"),
                 ("OVMF_CODE.fd", "OVMF_VARS.fd"),
                 ("edk2-x86_64-code.fd", "edk2-i386-vars.fd"))
        pairs = [(directory / code, directory / variables)
                 for directory in dirs for code, variables in names]
    for code_path, vars_path in pairs:
        if code_path.is_file() and vars_path.is_file():
            if code_path.samefile(vars_path) or (
                    code_path.stat().st_size + vars_path.stat().st_size
                    not in (2 * 1024**2, 4 * 1024**2)):
                raise RuntimeError("OVMF code and variables must be a matched flash pair")
            return code_path, vars_path
    raise RuntimeError("matched OVMF files not found. Install ovmf or set both firmware paths.")


def smoke_pass(serial, rc, elapsed):
    serial = serial.replace("\r", "")
    phase15 = list(re.finditer(r"^m15: DIAGNOSTIC PASS \(([45])/\1; XF NOT RUN\)$",
                               serial, re.MULTILINE))
    prompt = serial.find("arena>")
    shutdown = serial.find("shutting down...\n")
    power = re.search(r"\[arena INFO +kernel\] shutdown requested by pid \d+ through its Power cap",
                      serial)
    halt = serial.find("halting via UEFI ResetSystem(shutdown)")
    return (mtest.evaluate("stock", "m1", EXPECTED_TESTS, rc, serial, elapsed)
            and serial.count("m1: RESULT PASS (8/8)") == 1
            and len(phase15) == 1 and "m15: RESULT" not in serial
            and "m15: DIAGNOSTIC FAIL" not in serial
            and power is not None and 0 <= prompt < shutdown < power.start() < halt
            and serial.count("shutting down...") == 1)


def run(directory, result):
    env = tool_env()
    if platform.machine() != "x86_64" or sys.platform != "linux":
        raise RuntimeError("stock boot requires x86-64 Linux")
    if importlib.metadata.version("pyfatfs") != "1.1.0":
        raise RuntimeError("install pyfatfs 1.1.0 from tools/phase15_external/requirements.txt")
    qemu = shutil.which("qemu-system-x86_64")
    if qemu is None:
        raise RuntimeError("qemu-system-x86_64 not found on PATH. Install qemu-system-x86.")
    code, variables = firmware_pair()
    for name, command in (("rustc", ["rustc", "--version"]),
                          ("cargo", ["cargo", "--version"]),
                          ("qemu", [qemu, "--version"])):
        stage(command, directory / f"{name}.log", env, 15)
    if not (directory / "rustc.log").read_text().startswith("rustc 1.97.0 "):
        raise RuntimeError("stock boot requires Rust 1.97.0")
    result["firmware"] = {str(path): sha256(path) for path in (code, variables)}
    result["qemu"] = {"path": qemu, "sha256": sha256(Path(qemu))}
    result["phase"] = "build"
    env.update(ARENA_PHASE15_HISTORICAL_DIAGNOSTIC="1", ARENA_PHASE15_OSXSAVE_SEED="0",
               ARENA_BUILD_OUTPUT_DIR=str(directory), ARENA_PHASE14_VERIFY_ONLY="1")
    stage(["bash", "tools/build.sh", "--image"], directory / "build.log", env, 1800)
    efi = directory / "arena-boot.efi"
    esp = directory / "arena-esp.img"
    result["artifacts"] = {path.name: sha256(path) for path in (efi, esp)}
    result["phase"] = "boot"
    command = [qemu, "-accel", "tcg"]
    if data_dir := os.environ.get("ARENA_STOCK_QEMU_DATA"):
        command.extend(("-L", str(Path(data_dir).resolve())))
    os.environ.update(ARENA_QEMU=shlex.join(command),
                      ARENA_OVMF_CODE=str(code), ARENA_OVMF_VARS=str(variables),
                      ARENA_PHASE15_EFI=str(efi))
    for key in ("ARENA_PHASE15_SOCKET_MODE", "ARENA_TEST_ATTEMPT_DIR", "ARENA_DNS_WRONG_TXID"):
        os.environ.pop(key, None)
    scratch = arena_env.make_scratch_disk(afs2=True, path=directory / "scratch.img")
    with tempfile.TemporaryDirectory(prefix="arena-stock-", dir="/tmp") as sockets:
        rc, serial, elapsed = mtest.boot("stock", esp, mtest.DEFAULT_FEED, scratch,
                                       output_dir=directory, socket_dir=Path(sockets))
    result.update(qemu_exit=mtest.LAST_QEMU_EXIT["stock"], semantic_exit=rc,
                  duration_s=round(elapsed, 3))
    if not smoke_pass(serial, rc, elapsed):
        raise RuntimeError("guest smoke checks failed. See serial-stock.log.")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    interrupt_on_term()
    directory = run_dir("boot-runs")
    print(f"ArenaOS stock boot evidence: {directory}", flush=True)
    result = {"verdict": "FAIL", "phase": "preflight", "profile": "stock diagnostic",
              "source_commit": None}
    write_json(directory / "run.json", result)
    try:
        result["source_commit"] = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=10).strip()
        with boot_lock():
            run(directory, result)
        result["verdict"] = "PASS"
    except (RuntimeError, OSError, subprocess.SubprocessError, importlib.metadata.PackageNotFoundError,
            SystemExit, KeyboardInterrupt) as error:
        result["error"] = ("interrupted" if isinstance(error, KeyboardInterrupt) else str(error))
    finally:
        write_json(directory / "run.json", result)
        print(f"ArenaOS stock boot {result['verdict']} — #XF excluded", flush=True)
        if "error" in result:
            print(result["error"], file=sys.stderr)
        print(f"Evidence: {directory}", flush=True)
    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
