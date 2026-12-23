"""Linux child launcher that dies with the ShareBuds parent process."""

from __future__ import annotations

import ctypes
import os
import signal
import sys


def main() -> None:
    """Arm a parent-death signal before replacing this process with PipeWire."""
    expected_parent = int(sys.argv[1])
    config_path = sys.argv[2]
    libc = ctypes.CDLL(None, use_errno=True)
    # PR_SET_PDEATHSIG is Linux's prctl operation for a parent-death signal.
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    # If the parent died before prctl ran, the signal was missed. Exit before
    # starting PipeWire rather than creating an orphaned virtual output.
    if os.getppid() != expected_parent:
        raise SystemExit("ShareBuds parent exited before PipeWire could start.")
    os.execvp("pipewire", ["pipewire", "-c", config_path])


if __name__ == "__main__":
    main()
