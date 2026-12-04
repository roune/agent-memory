#!/usr/bin/env python3
"""Allow running `python3 -m agent_memory` or `python3 scripts/agent_memory`."""

import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

from agent_memory import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
