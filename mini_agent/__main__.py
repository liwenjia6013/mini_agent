"""CLI entry point. The CLI logic lives in mini_agent/cli.py; this file exists only so
both `python -m mini_agent` and `python3 mini_agent/__main__.py` work.
"""
from __future__ import annotations

import os
import sys

if __package__ in (None, ""):  # ran as a file (`python3 mini_agent/__main__.py`), not as a module
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "mini_agent"

from .cli import main  # noqa: E402

__all__ = ["main"]

if __name__ == "__main__":
    raise SystemExit(main())
