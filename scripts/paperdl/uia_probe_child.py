from __future__ import annotations

import json
import sys
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.visible_click_worker import _capture_uia_probe_inprocess


def main() -> int:
    hwnd = int(sys.argv[1])
    max_controls = int(sys.argv[2])
    payload = _capture_uia_probe_inprocess(hwnd, max_controls=max_controls)
    print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
