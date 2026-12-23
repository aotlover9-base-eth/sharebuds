"""Command-line interface for the shared audio backend."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType

from .audio.backend import AudioBackend
from .calibration import calibrate
from .config import Paths
from .control import request_delay
from .controller import ShareController


def build_parser() -> argparse.ArgumentParser:
    """Describe the available commands and validate their arguments."""
    parser = argparse.ArgumentParser(prog="sharebuds", description="Share audio with multiple outputs.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("gui", help="Open the ShareBuds desktop window.")
    commands.add_parser("list", help="List available audio outputs and their IDs.")
    share = commands.add_parser("share", help="Share audio until Ctrl+C restores your settings.")
    share.add_argument("ids", nargs="+", metavar="ID", help="Two or more distinct IDs from sharebuds list.")
    delay = commands.add_parser("delay", help="Adjust a selected device's delay during sharing.")
    delay.add_argument("id", metavar="ID", help="Device ID from sharebuds list.")
    delay.add_argument("ms", type=int, metavar="MS", help="Delay from 0 to 500 milliseconds.")
    commands.add_parser("calibrate", help="Play a repeating click for manual synchronization.")
    commands.add_parser("restore", help="Restore audio settings after an interrupted session.")
    commands.add_parser("doctor", help="Check audio services and Bluetooth support.")
    return parser


def display(value: object) -> str:
    """Keep arbitrary device names and error messages safe to print."""
    return "".join(
        character if character.isprintable() else f"\\u{ord(character):04x}"
        for character in str(value)
    )


def list_outputs(backend: AudioBackend) -> None:
    devices = backend.list_devices()
    if not devices:
        print("No available audio outputs. Connect a device, then run sharebuds list again.")
        return
    print("ID\tTYPE\tNAME\tDETAILS")
    for device in devices:
        details = []
        if device.codec:
            details.append(display(device.codec))
        if device.battery is not None:
            details.append(f"Battery {display(device.battery)}%")
        if device.profile:
            details.append(display(device.profile))
        print(
            f"{display(device.id)}\t{display(device.kind)}\t"
            f"{display(device.name)}\t{' · '.join(details)}"
        )


@contextmanager
def stop_on_signal() -> Iterator[threading.Event]:
    """Request a graceful stop on Ctrl+C or SIGTERM."""
    stop_requested = threading.Event()

    def request_stop(signum: int, frame: FrameType | None) -> None:
        stop_requested.set()

    previous_handlers = {
        signal.SIGINT: signal.getsignal(signal.SIGINT),
        signal.SIGTERM: signal.getsignal(signal.SIGTERM),
    }
    try:
        for signum in previous_handlers:
            signal.signal(signum, request_stop)
        yield stop_requested
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)


def log_path() -> Path:
    """Locate the log even if the desktop runtime directory is missing."""
    try:
        return Paths.from_environment().log_file
    except RuntimeError:
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        return state / "sharebuds/sharebuds.log"


@contextmanager
def command_logging() -> Iterator[Path | None]:
    """Send diagnostic details to a log and warnings to the terminal."""
    root = logging.getLogger()
    previous_level = root.level
    root.setLevel(logging.INFO)
    warnings = logging.StreamHandler(sys.stderr)
    warnings.addFilter(lambda record: record.levelno == logging.WARNING)
    warnings.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(warnings)
    file_handler: logging.FileHandler | None = None
    location = log_path()
    try:
        try:
            location.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            file_handler = logging.FileHandler(location, encoding="utf-8")
            file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            root.addHandler(file_handler)
        except OSError as error:
            print(f"Could not open the ShareBuds log: {display(error)}", file=sys.stderr)
        yield location if file_handler else None
    finally:
        root.removeHandler(warnings)
        warnings.close()
        if file_handler is not None:
            root.removeHandler(file_handler)
            file_handler.close()
        root.setLevel(previous_level)


def main(argv: list[str] | None = None) -> int:
    """Run a ShareBuds command and return its process exit status."""
    parser = build_parser()
    arguments = sys.argv[1:] if argv is None else argv
    args = parser.parse_args(arguments or ["gui"])
    if args.command == "share" and (len(args.ids) < 2 or len(set(args.ids)) != len(args.ids)):
        parser.error("share requires at least two distinct output IDs. Run sharebuds list first.")
    if args.command == "delay" and not 0 <= args.ms <= 500:
        parser.error("delay must be an integer from 0 to 500 ms.")

    with command_logging() as log_file:
        try:
            if args.command == "gui":
                # Command-line diagnostics remain usable without GTK.
                from .ui.app import launch
                return launch()
            if args.command == "delay":
                request_delay(Paths.from_environment().control_socket, args.id, args.ms)
                print(f"Set delay for {display(args.id)} to {args.ms} ms.")
                return 0
            backend = AudioBackend()
            if args.command == "list":
                list_outputs(backend)
            elif args.command == "doctor":
                for section in backend.doctor():
                    for line in section.splitlines():
                        print(display(line))
            elif args.command == "calibrate":
                with stop_on_signal() as stop_requested:
                    calibrate(backend, Paths.from_environment(), stop_requested)
                print("Calibration stopped.")
            else:
                controller = ShareController(backend, Paths.from_environment())
                if args.command == "restore":
                    if controller.restore():
                        print("Saved audio settings restored.")
                    else:
                        print("No interrupted sharing session to restore.")
                else:
                    with stop_on_signal() as stop_requested:
                        controller.share(args.ids, stop_requested)
                    print("Sharing stopped. Audio settings restored.")
            return 0
        except KeyboardInterrupt:
            return 130
        except Exception as error:
            logging.exception("Command %s failed", args.command)
            print(f"ShareBuds: {display(error)}", file=sys.stderr)
            if log_file is not None:
                print(f"Details: {display(log_file)}", file=sys.stderr)
            return 1
