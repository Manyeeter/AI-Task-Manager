#!/usr/bin/env python3
"""Backwards-compatible forwarding shim for adapters/freebuff_run.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "adapters"))
from freebuff_run import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
