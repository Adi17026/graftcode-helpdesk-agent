#!/usr/bin/env python3
"""Reset the helpdesk database back to the demo dataset.

    python scripts/reset_demo_data.py

Useful between demo runs so the agent always starts from the same queue.
Stop `gg` first -- it holds the module (and therefore the SQLite file) open.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import store  # noqa: E402


def main() -> int:
    path = store.db_path()
    result = store.initialise(force_reseed=True)
    print(f"  Reset {path}")
    print(f"  Seeded {result.get('tickets', 0)} ticket(s) and {result.get('agents', 0)} engineer(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
