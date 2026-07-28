from __future__ import annotations

import csv
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.publishers import detect_publisher
from paperdl.util import atomic_write_json
from paperdl.visible_ui import confirm_login, import_new_download, import_visible_pdf, login_plan, open_login_pages, record_page_state, snapshot_downloads, visible_plan
from paperdl.workspace import Workspace


def valid_pdf() -> bytes:
    return b"%PDF-1.4\n" + b"X" * 1600 + b"\n%%EOF\n"


def workspace_with_rows(base: Path) -> Workspace:
    source = base / "input.csv"
    rows = [
        {"DOI": "10.1093/nar/gkn597", "Title": "OUP"},
        {"DOI": "10.1039/d0ra06486f", "Title": "RSC"},
        {"DOI": "10.1016/j.example.2026.1", "Title": "Elsevier"},
    ]
    with source.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    workspace = Workspace(base / "workspace")
    workspace.initialize_from_table(source)
    return workspace


def live_session(profile: str = "Default"):
    return {
        "session_id": "a" * 32,
        "browser_pid": 321,
        "process_creation_marker": 456,
        "cdp_endpoint": "http://127.0.0.1:9222",
        "profile_alias": profile,
        "user_data_fingerprint": "f" * 64,
        "state": "awaiting_login",
    }


class VisibleUiTests(unittest.TestCase):
    def test_daily_limit_state_pauses_all_retained_pages_for_publisher(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            rows = workspace.load_manifest()
            elsevier = next(row for row in rows if row["publisher"] == "elsevier")
            rsc = next(row for row in rows if row["publisher"] == "rsc")
            second_elsevier = {
                **elsevier,
                "record_key": "10.1016/j.example.2026.2",
                "record_id": "pd_"
                + hashlib.sha1(b"10.1016/j.example.2026.2").hexdigest()[:12],
                "doi": "10.1016/j.example.2026.2",
                "title": "Elsevier second",
                "target_pdf": "4_Elsevier_second.pdf",
            }
            login_elsevier = {
                **elsevier,
                "record_key": "10.1016/j.example.2026.3",
                "record_id": "pd_"
                + hashlib.sha1(b"10.1016/j.example.2026.3").hexdigest()[:12],
                "doi": "10.1016/j.example.2026.3",
                "title": "Elsevier login",
                "target_pdf": "5_Elsevier_login.pdf",
                "status": "login",
            }
            workspace.save_manifest(rows + [second_elsevier, login_elsevier])
            atomic_write_json(
                workspace.root / "playwright_batch_session.json",
                {
                    "session_retained": True,
                    "pages": [
                        {"record_id": elsevier["record_id"], "target_id": "target-1"},
                        {"record_id": second_elsevier["record_id"], "target_id": "target-2"},
                        {"record_id": rsc["record_id"], "target_id": "target-3"},
                        {"record_id": login_elsevier["record_id"], "target_id": "target-4"},
                    ],
                    "still_blocked": [
                        {"record_id": login_elsevier["record_id"], "state": "login"},
                    ],
                    "manual_review": [
                        {"record_id": elsevier["record_id"], "state": "page_confirmation_needed"},
                        {"record_id": second_elsevier["record_id"], "state": "page_confirmation_needed"},
                        {"record_id": rsc["record_id"], "state": "page_confirmation_needed"},
                    ],
                },
            )
            record_page_state(
                workspace,
                elsevier["record_id"],
                "daily_limit",
                decisive_signals="daily bulk download limit",
            )
            current = {row["record_id"]: row for row in workspace.load_manifest()}
            self.assertEqual(current[elsevier["record_id"]]["status"], "daily_limit")
            self.assertEqual(current[second_elsevier["record_id"]]["status"], "daily_limit")
            self.assertEqual(current[login_elsevier["record_id"]]["status"], "login")
            self.assertNotEqual(current[rsc["record_id"]]["status"], "daily_limit")
            session = json.loads(
                (workspace.root / "playwright_batch_session.json").read_text(encoding="utf-8")
            )
            self.assertTrue(session["publisher_limit_reached"])
            self.assertEqual(session["limited_publishers"], ["elsevier"])
            self.assertEqual(
                {
                    item["record_id"]
                    for item in session["still_blocked"]
                    if item["state"] == "daily_limit"
                },
                {elsevier["record_id"], second_elsevier["record_id"]},
            )
            self.assertIn(
                login_elsevier["record_id"],
                {
                    item["record_id"]
                    for item in session["still_blocked"]
                    if item["state"] == "login"
                },
            )
            self.assertEqual(
                [item["record_id"] for item in session["manual_review"]],
                [rsc["record_id"]],
            )

    def test_sample_specific_publishers_are_detected(self):
        self.assertEqual(detect_publisher("10.1093/nar/gkn597"), "oup")
        self.assertEqual(detect_publisher("10.1073/pnas.95.4.1460"), "pnas")

    def test_login_plan_is_doi_only_and_elsevier_last_or_excluded(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            plan = login_plan(workspace, include_elsevier=False)
            self.assertEqual([item["publisher"] for item in plan["publishers"]], ["oup", "rsc"])
            self.assertTrue(all(item["doi_url"].startswith("https://doi.org/") for item in plan["publishers"]))
            with_elsevier = login_plan(workspace, include_elsevier=True)
            self.assertEqual(with_elsevier["publishers"][-1]["publisher"], "elsevier")

    def test_login_plan_can_target_one_exact_record(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            elsevier = next(
                row for row in workspace.load_manifest() if row["publisher"] == "elsevier"
            )
            plan = login_plan(
                workspace,
                include_elsevier=True,
                ids=(elsevier["record_id"],),
            )
            self.assertEqual(len(plan["publishers"]), 1)
            self.assertEqual(plan["publishers"][0]["record_id"], elsevier["record_id"])
            self.assertEqual(plan["publishers"][0]["publisher"], "elsevier")

    def test_confirmation_uses_only_actually_opened_publishers(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            atomic_write_json(
                workspace.root / "login_opened.json",
                {
                    "schema_version": 2,
                    "opened": 2,
                    "publishers": [{"publisher": "oup"}, {"publisher": "rsc"}],
                    "source_profile_alias": "Default",
                    "source_user_data_fingerprint": "f" * 64,
                    "edge_session_id": "a" * 32,
                    "edge_browser_pid": 321,
                    "edge_process_creation_marker": 456,
                    "edge_cdp_endpoint": "http://127.0.0.1:9222",
                },
            )
            session = live_session()
            confirmed_session = {**session, "state": "login_confirmed"}
            with mock.patch(
                "paperdl.visible_ui.validate_live_edge_session",
                return_value=session,
            ), mock.patch(
                "paperdl.visible_ui.confirm_live_edge_session",
                return_value=confirmed_session,
            ):
                confirmed = confirm_login(workspace, publishers=None, confirmed=True)
            self.assertEqual(confirmed["publishers"], ["oup", "rsc"])
            self.assertNotIn("elsevier", confirmed["publishers"])
            self.assertEqual(confirmed["edge_cdp_endpoint"], "http://127.0.0.1:9222")

    def test_login_open_and_confirm_bind_the_same_edge_profile(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            source_root = workspace.root / "_private_runtime" / "browser_profile"
            session = live_session("Profile 2")
            with mock.patch("paperdl.visible_ui.detect_edge_executable", return_value="C:/Edge/msedge.exe"), mock.patch(
                "paperdl.visible_ui.open_live_edge_session", return_value=session
            ) as open_live:
                opened = open_login_pages(
                    workspace,
                    include_elsevier=False,
                    confirm=True,
                    source_profile="Profile 2",
                    source_user_data=source_root,
                )
            self.assertEqual(opened["source_profile_alias"], "Profile 2")
            self.assertTrue(opened["edge_kept_open"])
            open_live.assert_called_once()
            self.assertEqual(open_live.call_args.kwargs["user_data"], source_root)
            self.assertEqual(open_live.call_args.kwargs["profile"], "Profile 2")
            with mock.patch(
                "paperdl.visible_ui.validate_live_edge_session", return_value=session
            ), mock.patch(
                "paperdl.visible_ui.confirm_live_edge_session",
                return_value={**session, "state": "login_confirmed"},
            ):
                confirmed = confirm_login(
                    workspace,
                    publishers=None,
                    confirmed=True,
                    source_profile="Profile 2",
                )
            self.assertEqual(confirmed["source_profile_alias"], "Profile 2")
            with self.assertRaises(RuntimeError):
                confirm_login(workspace, publishers=None, confirmed=True, source_profile="Default")

    def test_login_open_failure_does_not_create_opened_evidence(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            with mock.patch("paperdl.visible_ui.detect_edge_executable", return_value="C:/Edge/msedge.exe"), mock.patch(
                "paperdl.visible_ui.open_live_edge_session",
                side_effect=OSError("failed"),
            ):
                with self.assertRaises(OSError):
                    open_login_pages(
                        workspace,
                        include_elsevier=False,
                        confirm=True,
                        source_profile="Default",
                    )
            self.assertFalse((workspace.root / "login_opened.json").exists())

    def test_visible_plan_requires_confirmation_and_keeps_elsevier_out(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = workspace_with_rows(Path(raw))
            with self.assertRaises(RuntimeError):
                visible_plan(workspace)
            atomic_write_json(workspace.root / "login_confirmation.json", {"publishers": ["oup", "rsc"]})
            plan = visible_plan(workspace)
            self.assertEqual([item["publisher"] for item in plan["items"]], ["oup", "rsc"])

    def test_download_snapshot_imports_only_one_new_stable_pdf(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = workspace_with_rows(root)
            downloads = root / "Downloads"
            downloads.mkdir()
            (downloads / "old.pdf").write_bytes(valid_pdf())
            snapshot = snapshot_downloads(workspace, downloads)
            (downloads / "new.pdf").write_bytes(valid_pdf())
            row = workspace.load_manifest()[0]
            updated = import_new_download(workspace, row["record_id"], Path(snapshot["token"]))
            self.assertEqual(updated["status"], "downloaded")
            self.assertTrue(Path(updated["resolved_pdf_path"]).is_file())

    def test_download_snapshot_detects_same_name_replacement(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = workspace_with_rows(root)
            downloads = root / "Downloads"
            downloads.mkdir()
            target = downloads / "article.pdf"
            target.write_bytes(valid_pdf())
            snapshot = snapshot_downloads(workspace, downloads)
            target.write_bytes(valid_pdf() + b"replacement")
            row = workspace.load_manifest()[0]
            updated = import_new_download(workspace, row["record_id"], Path(snapshot["token"]))
            self.assertEqual(updated["status"], "downloaded")

    def test_manual_pdf_can_resolve_terminal_access_denied_record(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = workspace_with_rows(root)
            row = workspace.load_manifest()[0]
            workspace.update_row(
                row["record_key"],
                status="access_denied",
                state_detail="elsevier_manual_download_required_after_permission_retry_3_of_3",
            )
            source = root / "manual.pdf"
            source.write_bytes(valid_pdf())
            updated = import_visible_pdf(workspace, row["record_id"], source)
            self.assertEqual(updated["status"], "downloaded")


if __name__ == "__main__":
    unittest.main()
