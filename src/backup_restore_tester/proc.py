"""Run a child process and, on a timeout or interruption, stop everything it started."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from collections.abc import Callable

GRACE_SECONDS = 5


def run_group(cmd: list[str], *, timeout: float, input: str | None = None, stdin=None, env: dict | None = None,
              cwd=None, watch: Callable[[], None] | None = None) -> subprocess.CompletedProcess:
    """Like subprocess.run(capture_output=True), but stops the whole process group on timeout.

    subprocess.run kills only the direct child. A shell's own children would keep running, and would
    hold the output pipes open so the call itself would not return until they finished.

    `stdin` is an open file to read from. `watch` is called about once a second and stops the command by raising.
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input is not None else (stdin or subprocess.DEVNULL),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    deadline = time.monotonic() + timeout
    try:
        while True:
            left = deadline - time.monotonic()
            try:
                out, err = proc.communicate(input, timeout=max(0, min(left, 1) if watch else left))
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(cmd, timeout) from None
                input = None  # already being sent; communicate() picks up where it left off
                watch()
    except BaseException:
        _stop(proc)
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _stop(proc: subprocess.Popen) -> None:
    """Ask the group to stop, so backup programs can release their locks, then kill what is left."""
    for sig, wait in ((signal.SIGTERM, GRACE_SECONDS), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            proc.communicate(timeout=wait)
        except subprocess.TimeoutExpired:
            continue
