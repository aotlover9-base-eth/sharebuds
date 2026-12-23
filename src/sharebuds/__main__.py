"""Allow ShareBuds to be run with python -m sharebuds."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
