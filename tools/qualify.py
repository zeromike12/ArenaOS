#!/usr/bin/env python3
"""Run or verify formal ArenaOS qualification on the pinned patched TCG backend."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys

import arena_test
from boot_evidence import ROOT, boot_lock, interrupt_on_term, run_dir, stage, tool_env, write_json
import phase15_patched_tcg_qualification as phase15

PACKAGE_MANIFEST_SHA256 = "c49b63fb894781714cba456569b14e0bb06a86b1332f835d53e99d90ec12dc21"
PROFILE_BOOT_COUNT = phase15.TIERS["T4"]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, timeout=15).strip()


def source_is_clean(commit):
    return git("rev-parse", "HEAD") == commit and not git("status", "--porcelain")


def package_inputs(package):
    index = package / "manifest.json"
    if phase15.sha256(index) != PACKAGE_MANIFEST_SHA256:
        raise RuntimeError("package manifest differs from the accepted Phase 15 archive")
    files = json.loads(index.read_text())["files"]
    for name, expected in files.items():
        if name.startswith(("backend/pc-bios/", "backend/runtime/lib/")):
            if phase15.sha256(package / name) != expected:
                raise RuntimeError(f"patched backend file differs from the accepted archive: {name}")
    return argparse.Namespace(
        qemu_binary=package / "backend/qemu-system-x86_64-patched",
        lib_dir=package / "backend/runtime/lib",
        rom_dir=package / "backend/pc-bios",
        efi=package / "artifacts/arena-boot.efi",
        esp=package / "artifacts/arena-esp.img",
        ovmf_code=package / "firmware/OVMF_CODE_4M.fd",
        ovmf_vars=package / "firmware/OVMF_VARS_4M.fd",
    )


def preflight(package, manifest, directory, env, commit):
    if ROOT != Path(arena_test.CANONICAL_PATH) or not source_is_clean(commit):
        raise RuntimeError("qualification needs a clean committed checkout at /workspace/ArenaOS")
    for flag in ("ARENA_PHASE15_HISTORICAL_DIAGNOSTIC", "ARENA_PHASE15_OSXSAVE_SEED",
                 "ARENA_PHASE14_VERIFY_ONLY"):
        if env.get(flag, "0") != "0":
            raise RuntimeError(f"qualification refuses {flag}")
    args = package_inputs(package)
    strict_env, _prefix = phase15.runner_env(args, env)
    info = arena_test.environment_identity(strict_env)
    write_json(directory / "environment.json", info)
    issues = arena_test.qualify_preconditions(strict_env, info, {"dirty": False})
    if not info["rustc"].startswith("rustc 1.97.0 "):
        issues.append("Rust 1.97.0 is required")
    if issues:
        raise RuntimeError("\n".join(issues))
    phase15.run_preflight(args, manifest, directory)
    # The authoritative suite builds its own images. Pointing it at the
    # preserved archive would let a historical Phase 15 pass cover that stage.
    for name in ("ARENA_PHASE15_EFI", "ARENA_PHASE15_ESP", "ARENA_DNS_WRONG_TXID"):
        strict_env.pop(name, None)
    return args, strict_env


def evidence_files(directory):
    return {
        path.relative_to(directory).as_posix(): phase15.sha256(path)
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path not in (directory / "run.json", directory / "evidence.json")
    }


def verify(directory, result=None):
    if result is None:
        result = json.loads((directory / "run.json").read_text())
        if result.get("verdict") != "PASS":
            raise RuntimeError("qualification receipt does not record a pass")
        evidence = directory / "evidence.json"
        if (phase15.sha256(evidence) != result.get("evidence_sha256")
                or json.loads(evidence.read_text()) != evidence_files(directory)):
            raise RuntimeError("qualification evidence is missing or changed")
    if (result.get("regression_exit") != 0
            or "ALL TESTS PASSED (" not in (directory / "regression.log").read_text()
            or not json.loads((directory / "preflight.json").read_text())["accelerator_initialized"]):
        raise RuntimeError("qualification needs passing regression and backend preflight evidence")

    manifest = phase15.read_manifest(directory / "candidate.json")
    approved = phase15.read_manifest(phase15.MANIFEST_DEFAULT)
    approved["strict_arenaos_image"] |= {
        "efi_sha256": phase15.sha256(directory / "arena-boot.efi"),
        "esp_sha256": phase15.sha256(directory / "arena-esp.img"),
    }
    if manifest != approved:
        raise RuntimeError("candidate artifacts or approved backend identities differ from the receipt")

    for name, kind in (("strict", "strict-two-profile"), ("stability", "strict-t4")):
        receipt = phase15.verify_receipts(directory / name, manifest)
        if receipt["run_kind"] != kind or receipt["source_commit"] != result["source_commit"]:
            raise RuntimeError(f"{name} receipt has the wrong run kind or source commit")
    for index in range(1, PROFILE_BOOT_COUNT + 1):
        receipt_path = directory / "stability/boots" / f"boot-{index}.json"
        receipt = json.loads(receipt_path.read_text())
        if (receipt["boot"] != index or not receipt["qualification_pass"]
                or receipt["serial_log"]["path"] != f"serial-boot-{index}.log"
                or receipt["qemu_stderr_log"]["path"] != f"qemu-stderr-boot-{index}.log"):
            raise RuntimeError(f"invalid stability boot receipt {index}")


def qualify(package, directory, result):
    result["source_commit"] = commit = git("rev-parse", "HEAD")
    manifest = phase15.read_manifest(phase15.MANIFEST_DEFAULT)
    args, env = preflight(package, manifest, directory, tool_env(), commit)
    result.update(verdict="FAIL", phase="regression")
    write_json(directory / "run.json", result)
    guest_logs = directory / "regression-suites"
    guest_logs.mkdir()
    try:
        stage(["bash", "tools/run_tests.sh"], directory / "regression.log",
              env | {"ARENA_QUALIFICATION_LOG_DIR": str(guest_logs)}, 14400)
    except (subprocess.SubprocessError, KeyboardInterrupt):
        last_logs = directory / "regression-last-build-logs"
        last_logs.mkdir()
        for path in (ROOT / "build").iterdir():
            if path.is_file() and path.suffix in (".log", ".txt"):
                shutil.copyfile(path, last_logs / path.name)
        raise
    result["regression_exit"] = 0

    result["phase"] = "candidate build"
    stage(["bash", "tools/build.sh", "--image"], directory / "candidate-build.log", env, 1800)
    args.efi = directory / "arena-boot.efi"
    args.esp = directory / "arena-esp.img"
    for path in (args.efi, args.esp):
        shutil.copyfile(ROOT / "build" / path.name, path)
    manifest["strict_arenaos_image"].update(efi_sha256=phase15.sha256(args.efi),
                                           esp_sha256=phase15.sha256(args.esp))
    manifest_path = directory / "candidate.json"
    write_json(manifest_path, manifest)

    result["phase"] = "strict CPU profiles"
    args.receipts = directory / "strict"
    if phase15.run_strict(args, manifest, manifest_path, base_env=env):
        raise RuntimeError("strict Phase 15 failed on the candidate image")

    result["phase"] = "stability"
    status, _receipt = phase15.run_stability_tier(
        args, manifest, manifest_path, "T4", directory / "stability", base_env=env, candidate=True)
    if status:
        raise RuntimeError("candidate stability gate failed")

    result["phase"] = "verification"
    if not source_is_clean(commit):
        raise RuntimeError("source changed during qualification")
    verify(directory, result)
    index = directory / "evidence.json"
    write_json(index, evidence_files(directory))
    result.update(verdict="PASS", evidence_sha256=phase15.sha256(index))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--backend-dir", type=Path)
    action.add_argument("--verify", type=Path)
    options = parser.parse_args()
    errors = (RuntimeError, KeyError, ValueError, OSError, subprocess.SubprocessError,
              SystemExit, KeyboardInterrupt)
    if options.verify:
        try:
            verify(options.verify.resolve())
        except errors as error:
            print(f"Verification failed — {error}", file=sys.stderr)
            return 1
        print("Verified ArenaOS qualification evidence")
        return 0

    interrupt_on_term()
    directory = run_dir("qualification-runs")
    print(f"ArenaOS qualification evidence: {directory}", flush=True)
    result = {"verdict": "BLOCKED", "phase": "preflight"}
    write_json(directory / "run.json", result)
    try:
        with boot_lock():
            qualify(options.backend_dir.resolve(), directory, result)
    except errors as error:
        result["error"] = "interrupted" if isinstance(error, KeyboardInterrupt) else str(error)
        print(result["error"], file=sys.stderr)
    finally:
        write_json(directory / "run.json", result)
        print(f"ArenaOS qualification {result['verdict']} ({result['phase']})", flush=True)
        print(f"Evidence: {directory}", flush=True)
    return {"PASS": 0, "FAIL": 1, "BLOCKED": 2}[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
