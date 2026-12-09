"""Entry point for ``python -m rtxn`` and direct script execution on any OS/shell."""

from __future__ import annotations

import os
import sys

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from rtxn.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
