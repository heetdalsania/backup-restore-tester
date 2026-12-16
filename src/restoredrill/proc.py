"""Run a child process and, on a timeout or interruption, stop everything it started."""

from __future__ import annotations

import os
import signal
import subprocess


def run_group(cmd: list[str], *, timeout: float, input: str | None = None, env: dict | None = None,
              cwd=None) -> subprocess.CompletedProcess:
    """Like subprocess.run(capture_output=True), but kills the whole process group on timeout.

    subprocess.run kills only the direct child. A shell's own children would keep running, and would
    hold the output pipes open so the call itself would not return until they finished.
    """
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(input, timeout=timeout)
    except BaseException:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
