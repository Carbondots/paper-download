from __future__ import annotations

import sys
import unittest
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.visible_click_worker import _candidate_point, choose_candidate


def control(name: str, rect=(100, 200, 220, 240), control_type="Button"):
    return {
        "name": name,
        "normalized_name": name.lower(),
        "control_type": control_type,
        "rect": list(rect),
        "visible": True,
        "enabled": True,
    }


class VisibleClickDecisionTests(unittest.TestCase):
    def test_challenge_has_zero_candidates_even_with_pdf(self):
        probe = {
            "page_state": "challenge",
            "window_rect": [0, 0, 1000, 800],
            "controls": [control("Verify you are human"), control("PDF", (300, 300, 380, 340))],
        }
        self.assertIsNone(choose_candidate(probe, "pdf", "acs"))

    def test_article_pdf_excludes_citation_and_selects_exact_pdf(self):
        probe = {
            "page_state": "article",
            "window_rect": [0, 0, 1000, 800],
            "controls": [control("Download Citation"), control("Open PDF", (300, 300, 420, 350))],
        }
        selected = choose_candidate(probe, "pdf", "acs")
        self.assertEqual(selected["name"], "Open PDF")

    def test_viewer_download_does_not_click_browser_chrome(self):
        probe = {
            "page_state": "pdf",
            "window_rect": [0, 0, 1000, 800],
            "controls": [control("Downloads", (800, 20, 880, 55)), control("Download", (800, 120, 880, 155))],
        }
        selected = choose_candidate(probe, "download", "oup")
        self.assertEqual(selected["rect"], [800, 120, 880, 155])

    def test_unknown_page_never_clicks(self):
        probe = {
            "page_state": "unknown",
            "window_rect": [0, 0, 1000, 800],
            "controls": [control("PDF")],
        }
        self.assertIsNone(choose_candidate(probe, "pdf", "generic"))

    def test_click_point_is_deliberately_off_center(self):
        candidate = control("PDF", (100, 200, 200, 300))
        self.assertEqual(_candidate_point(candidate), (142, 258))


if __name__ == "__main__":
    unittest.main()
