"""Run directories and foreground subprocess logging for the boot entry points."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

from process_group import adopt_orphans, terminate_group

ROOT = Path(__file__).resolve().parents[1]


def write_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temporary.replace(path)


def stage(command, log, env, timeout):
    """Keep the complete log even if the command fails or is interrupted."""
    print(f"Running {command[0]} (log: {log})", flush=True)
    write_json(log.with_suffix(".command.json"), command)
    with log.open("wb") as output:
        adopt_orphans()
        child = subprocess.Popen(command, cwd=ROOT, env=env, stdout=output,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        try:
            status = child.wait(timeout=timeout)
        except BaseException:
            terminate_group(child)
            raise
    if status:
        with log.open("rb") as output:
            output.seek(max(log.stat().st_size - 8192, 0))
            print(output.read().decode(errors="replace"), end="", flush=True)
        raise subprocess.CalledProcessError(status, command)


def run_dir(category):
    parent = ROOT / "build" / category
    parent.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=parent))


@contextmanager
def boot_lock():
    # The guest service tests use the same literal host ports in every checkout.
    lock = Path("/tmp") / f"arenaos-boot-{os.getuid()}.lock"
    with lock.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another ArenaOS smoke or qualification run is active") from exc
        yield


def tool_env():
    env = os.environ.copy()
    rust_bin = env.get("ARENA_RUST_BIN")
    if rust_bin is None:
        rust = shutil.which("rustc")
        if rust is None:
            raise RuntimeError("rustc not found. Install Rust 1.97.0 and both official targets.")
        rust_bin = str(Path(rust).parent)
    env["ARENA_RUST_BIN"] = rust_bin
    env["RUSTUP_TOOLCHAIN"] = "1.97.0"
    env["PATH"] = os.pathsep.join((str(Path(sys.executable).parent), rust_bin, env["PATH"]))
    for key in ("ARENA_TEST_BUILD_CACHE", "ARENA_BUILD_OUTPUT_DIR", "ARENA_BUILD_PROFILE",
                "ARENA_GRAPHICS_FIXTURE", "ARENA_PHASE15_SOCKET_MODE",
                "ARENA_PHASE15_EFI", "ARENA_PHASE15_ESP", "ARENA_TEST_ATTEMPT_DIR"):
        env.pop(key, None)
    return env


def interrupt_on_term():
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
