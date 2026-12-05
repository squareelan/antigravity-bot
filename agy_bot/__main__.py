"""Allow running via `python -m agy_bot`."""

from __future__ import annotations

from agy_bot.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
