from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import paper_download_launcher as launcher


READY_REPORT = {
    "packages": {"requests": True, "openpyxl": True, "pywinauto": True, "PIL": True},
    "browser": {"exists": True, "path": "browser", "error": "", "source": "normal_system_browser"},
}

PLAYWRIGHT_READY_REPORT = {
    "packages": {"requests": True, "openpyxl": True, "pywinauto": False, "PIL": True, "playwright": True},
    "versions": {"playwright": launcher.REQUIRED_PLAYWRIGHT_VERSION},
    "browser": {"exists": True, "path": "edge", "error": "", "source": "normal_system_browser"},
}


class LauncherDecisionTests(unittest.TestCase):
    def test_browser_requirement_matrix(self):
        self.assertTrue(launcher.browser_required(["doctor"], "auto"))
        self.assertTrue(launcher.browser_required(["run"], "auto"))
        self.assertTrue(launcher.browser_required(["monitor"], "auto"))
        self.assertFalse(launcher.browser_required(["status"], "auto"))
        self.assertTrue(launcher.browser_required(["status"], "always"))
        self.assertFalse(launcher.browser_required(["browser"], "never"))
        self.assertTrue(launcher.browser_required(["fused-batch"], "auto"))
        self.assertTrue(launcher.playwright_required(["fused-batch"]))

    def test_xlsx_requires_openpyxl_but_csv_does_not(self):
        self.assertTrue(launcher.needs_openpyxl(["doctor", "--input", "papers.xlsx"]))
        self.assertTrue(launcher.needs_openpyxl(["run", "--input=papers.xlsm"]))
        self.assertFalse(launcher.needs_openpyxl(["doctor", "--input", "papers.csv"]))
        self.assertTrue(launcher.needs_openpyxl([], setup_only=True))

    def test_runtime_environment_override_is_respected(self):
        with tempfile.TemporaryDirectory() as raw:
            configured = Path(raw) / "custom runtime"
            with mock.patch.dict(os.environ, {"PAPER_DOWNLOAD_RUNTIME": str(configured)}, clear=False):
                self.assertEqual(launcher.choose_runtime(), configured.resolve())

    def test_ready_current_interpreter_is_reused_without_install(self):
        with mock.patch.object(launcher, "_runtime_report", return_value=READY_REPORT), mock.patch.object(
            launcher, "ensure_managed_runtime"
        ) as managed:
            result = launcher.resolve_runtime(["doctor"], None, "auto", False, True)
        self.assertFalse(result["managed"])
        self.assertEqual(result["runtime"], "current")
        managed.assert_not_called()

    def test_managed_browser_clears_unneeded_system_channel(self):
        environment = {"PAPER_DOWNLOAD_SYSTEM_BROWSER_CHANNEL": "stale"}
        launcher._activate_browser_environment(environment, READY_REPORT)
        self.assertNotIn("PAPER_DOWNLOAD_SYSTEM_BROWSER_CHANNEL", environment)

    def test_playwright_prefers_existing_mine_runtime(self):
        with mock.patch.object(launcher, "_mine_playwright_python", return_value=Path("C:/mine/python.exe")), mock.patch.object(
            launcher, "_runtime_report", return_value=PLAYWRIGHT_READY_REPORT
        ), mock.patch.object(launcher, "_playwright_browser_ready", return_value=True), mock.patch.object(
            launcher, "ensure_managed_runtime"
        ) as managed:
            result = launcher.resolve_runtime(["playwright-batch"], None, "auto", False, True)
        self.assertEqual(result["runtime"], "mine-playwright")
        self.assertFalse(result["managed"])
        managed.assert_not_called()

    def test_playwright_version_mismatch_is_not_ready(self):
        report = {
            **PLAYWRIGHT_READY_REPORT,
            "versions": {"playwright": "1.61.0"},
        }
        self.assertFalse(
            launcher._ready(
                report,
                require_openpyxl=False,
                require_browser=True,
                require_playwright=True,
            )
        )

    def test_managed_runtime_repairs_playwright_version_mismatch(self):
        incompatible = {
            **PLAYWRIGHT_READY_REPORT,
            "versions": {"playwright": "1.61.0"},
        }
        with tempfile.TemporaryDirectory() as raw:
            runtime = Path(raw) / "runtime"
            python = launcher._venv_python(runtime)
            python.parent.mkdir(parents=True)
            python.touch()
            with mock.patch.object(
                launcher,
                "_runtime_report",
                side_effect=(incompatible, PLAYWRIGHT_READY_REPORT),
            ), mock.patch.object(
                launcher,
                "_run_setup",
            ) as setup, mock.patch.object(
                launcher,
                "_playwright_browser_ready",
                return_value=True,
            ):
                result = launcher.ensure_managed_runtime(
                    runtime,
                    require_openpyxl=False,
                    require_browser=False,
                    require_playwright=True,
                    require_visible=False,
                    allow_install=True,
                )
        setup.assert_called_once()
        self.assertIn(str(launcher.PLAYWRIGHT_REQUIREMENTS), setup.call_args.args[0])
        self.assertEqual(result["report"]["versions"]["playwright"], launcher.REQUIRED_PLAYWRIGHT_VERSION)

    def test_no_install_refuses_missing_managed_runtime(self):
        missing_report = {
            "packages": {"requests": False, "openpyxl": False, "pywinauto": False, "PIL": False},
            "browser": {"exists": False, "path": "", "error": ""},
        }
        with tempfile.TemporaryDirectory() as raw, mock.patch.object(
            launcher, "_runtime_report", return_value=missing_report
        ):
            with self.assertRaises(launcher.SetupError):
                launcher.resolve_runtime(
                    ["doctor"],
                    Path(raw) / "missing-runtime",
                    "auto",
                    False,
                    False,
                )

    def test_setup_lock_is_removed(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "setup.lock"
            with launcher.setup_lock(path):
                self.assertTrue(path.exists())
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
