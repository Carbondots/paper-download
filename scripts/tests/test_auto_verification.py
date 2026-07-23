from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import paperdl.auto_verification as auto_verification  # noqa: E402
import paperdl.playwright_batch as playwright_batch  # noqa: E402


class FakeLocator:
    def __init__(self, box):
        self._box = box

    def bounding_box(self):
        return dict(self._box)


class AutoVerificationTests(unittest.TestCase):
    def test_offset_target_point_stays_inside_box_and_not_exact_center(self):
        box = {"x": 10.0, "y": 20.0, "width": 100.0, "height": 40.0}
        point = auto_verification._offset_target_point(box)
        self.assertIsNotNone(point)
        x, y = point
        self.assertGreaterEqual(x, 12.0)
        self.assertLessEqual(x, 108.0)
        self.assertGreaterEqual(y, 22.0)
        self.assertLessEqual(y, 58.0)
        self.assertNotEqual((x, y), (60.0, 40.0))

    def test_humanized_click_uses_mouse_down_up_with_offset_target(self):
        page = mock.Mock()
        page.mouse = mock.Mock()
        locator = FakeLocator({"x": 50.0, "y": 60.0, "width": 80.0, "height": 30.0})
        with mock.patch.object(auto_verification, "_sleep_jitter"), mock.patch.object(
            auto_verification,
            "_move_mouse_path",
        ) as move_path:
            result = auto_verification._humanized_click(page, locator)
        self.assertTrue(result)
        move_path.assert_called_once()
        page.mouse.down.assert_called_once()
        page.mouse.up.assert_called_once()

    def test_open_stagger_sleeps_using_bounded_random_interval(self):
        with mock.patch.object(playwright_batch._RNG, "uniform", return_value=1.75), mock.patch.object(
            playwright_batch.time,
            "sleep",
        ) as sleep:
            playwright_batch._sleep_open_stagger()
        sleep.assert_called_once_with(1.75)


if __name__ == "__main__":
    unittest.main()
