from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.throughput import build_throughput_report  # noqa: E402


class ThroughputReportTests(unittest.TestCase):
    def test_report_counts_recent_events_and_stage_latency(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "download_events.jsonl"
            now = datetime.now(timezone.utc).isoformat()
            events = [
                {"time": now, "event": "downloaded"},
                {"time": now, "event": "playwright_stage_timing", "stage": "viewer_save", "elapsed_ms": 100},
                {"time": now, "event": "playwright_stage_timing", "stage": "viewer_save", "elapsed_ms": 300},
            ]
            path.write_text(
                "".join(json.dumps(item) + "\n" for item in events),
                encoding="utf-8",
            )
            report = build_throughput_report(path, recent_hours=24)
            self.assertEqual(report["downloaded_events"], 1)
            self.assertEqual(report["stage_timings"]["viewer_save"]["count"], 2)
            self.assertEqual(report["stage_timings"]["viewer_save"]["median_ms"], 200)


if __name__ == "__main__":
    unittest.main()
