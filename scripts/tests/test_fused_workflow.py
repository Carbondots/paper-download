from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import paper_download  # noqa: E402
import paperdl.playwright_batch as playwright_batch_module  # noqa: E402
from paperdl.workspace import Workspace  # noqa: E402
from paperdl.playwright_batch import (  # noqa: E402
    _allowed_cookie,
    _apply_elsevier_permission_recovery,
    _available_batch_slots,
    _authorized_record_cookie_urls,
    _cookie_scope_urls,
    _close_connected_cdp_browser,
    _close_new_retained_targets,
    _compact_daily_limit_retained_targets,
    _checkpoint_retained_record_ids,
    _daily_limit_publishers,
    _fetch_url_pdf,
    _merge_retained_page_maps,
    _normalize_prior_retained_metadata,
    _partition_retained_metadata,
    _release_daily_limit_rows_after_sentinel,
    _reset_elsevier_permission_retry_pages,
    _resume_retained_pages_in_context,
    _resume_page_for_row,
    _select_representatives,
    _selection_retained_ownership,
    _selection_phase_defer_ids,
    _validated_resume_session,
)
from paperdl.util import atomic_write_json  # noqa: E402


def _doi_workspace(root: Path) -> Workspace:
    source = root / "input.csv"
    with source.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("DOI", "Title"))
        writer.writeheader()
        writer.writerow({"DOI": "10.1038/example", "Title": "Example"})
    workspace = Workspace(root / "workspace")
    workspace.initialize_from_table(source)
    return workspace


class FusedWorkflowTests(unittest.TestCase):
    def test_retained_targets_count_against_five_page_ceiling(self):
        self.assertEqual(_available_batch_slots(5, 0), 5)
        self.assertEqual(_available_batch_slots(5, 1), 4)
        self.assertEqual(_available_batch_slots(5, 5), 0)
        self.assertEqual(_available_batch_slots(5, 8), 0)

    def test_inline_doi_and_direct_pdf_share_one_manifest(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace_root = root / "workspace"
            args = paper_download.build_parser().parse_args(
                [
                    "init",
                    "--workspace",
                    str(workspace_root),
                    "--doi",
                    "https://doi.org/10.1038/example?token=SECRET",
                    "--pdf-url",
                    "HTTPS://Example.org/article.pdf#page=2",
                ]
            )
            result = args.handler(args)
            self.assertEqual(result["initialize"]["accepted_rows"], 2)
            rows = Workspace(workspace_root).load_manifest()
            self.assertEqual({row["input_kind"] for row in rows}, {"doi", "pdf_url"})
            direct = next(row for row in rows if row["input_kind"] == "pdf_url")
            self.assertEqual(direct["direct_pdf_url"], "https://example.org/article.pdf")
            self.assertNotIn("SECRET", (workspace_root / "download_manifest.csv").read_text(encoding="utf-8-sig"))
            links = (workspace_root / "input_request_links.csv").read_text(encoding="utf-8-sig")
            self.assertIn("pdf_url", links)

    def test_inline_pdf_request_link_remaps_to_table_doi_record_after_dedup(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source = root / "input.csv"
            with source.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=("DOI", "Direct PDF URL"))
                writer.writeheader()
                writer.writerow(
                    {
                        "DOI": "10.1038/example",
                        "Direct PDF URL": "https://repository.example/article.pdf",
                    }
                )
            workspace_root = root / "workspace"
            args = paper_download.build_parser().parse_args(
                [
                    "init",
                    "--workspace",
                    str(workspace_root),
                    "--input",
                    str(source),
                    "--doi",
                    "https://doi.org/10.1038/EXAMPLE",
                    "--pdf-url",
                    "https://repository.example/article.pdf",
                ]
            )
            args.handler(args)
            manifest = Workspace(workspace_root).load_manifest()
            self.assertEqual([row["record_key"] for row in manifest], ["10.1038/example"])
            with (workspace_root / "input_request_links.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                links = list(csv.DictReader(handle))
            by_kind = {item["input_kind"]: item for item in links}
            self.assertEqual(by_kind["doi"]["record_key"], "10.1038/example")
            self.assertEqual(by_kind["doi"]["match_method"], "duplicate")
            self.assertEqual(by_kind["pdf_url"]["record_key"], "10.1038/example")
            self.assertEqual(
                by_kind["pdf_url"]["match_method"], "deduplicated_to_manifest_record"
            )

    def test_rejected_inline_pdf_keeps_a_nonsecret_audit_value(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace_root = Path(raw) / "workspace"
            args = paper_download.build_parser().parse_args(
                [
                    "init",
                    "--workspace",
                    str(workspace_root),
                    "--pdf-url",
                    "https://repository.example/signed.pdf?token=SECRET",
                ]
            )
            args.handler(args)
            with (workspace_root / "rejected_rows.csv").open(
                "r", encoding="utf-8-sig", newline=""
            ) as handle:
                rejected = list(csv.DictReader(handle))
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0]["raw_doi"], "https://repository.example/signed.pdf")
            self.assertNotIn("SECRET", str(rejected))

    def test_fused_batch_runs_fast_before_browser(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "fused-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                    "--legacy-closed-profile-session",
                    "--source-user-data",
                    str(Path(raw) / "Edge User Data"),
                    "--source-browser-closed",
                ]
            )
            order = []

            def fast_side_effect(active_workspace, limit=0):
                order.append("fast")
                return {"processed": 1}

            def browser_side_effect(*_args, **kwargs):
                order.append("browser")
                self.assertTrue(kwargs["authorize_session_transfer"])
                self.assertTrue(kwargs["source_browser_closed"])
                self.assertFalse(kwargs["reuse_live_edge_session"])
                return {"requires_user": False}

            with mock.patch.object(paper_download, "run_fast", side_effect=fast_side_effect), mock.patch.object(
                paper_download, "run_playwright_batch", side_effect=browser_side_effect
            ):
                result = args.handler(args)
            self.assertEqual(order, ["fast", "browser"])
            self.assertEqual(result["fast_first"]["processed"], 1)

    def test_fused_batch_reuses_live_edge_without_requiring_browser_shutdown(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "fused-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                    "--reuse-live-edge-session",
                ]
            )

            with mock.patch.object(
                paper_download, "run_fast", return_value={"processed": 1}
            ), mock.patch.object(
                paper_download,
                "run_playwright_batch",
                return_value={"requires_user": False},
            ) as browser:
                args.handler(args)
            kwargs = browser.call_args.kwargs
            self.assertTrue(kwargs["reuse_live_edge_session"])
            self.assertIsNone(kwargs["source_user_data"])
            self.assertFalse(kwargs["source_browser_closed"])
            self.assertEqual(kwargs["checkpoints_seconds"], (90, 90))

    def test_drain_batches_reuses_private_chromium_until_five_slots_are_blocked(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                    "--reuse-live-edge-session",
                    "--drain-batches",
                    "3",
                ]
            )
            results = [
                {"batch_size": 5, "pages": [], "requires_user": False},
                {"batch_size": 5, "pages": [{"record_id": str(index)} for index in range(5)], "requires_user": True},
            ]
            with mock.patch.object(
                paper_download, "run_fast", return_value={"processed": 0}
            ), mock.patch.object(
                paper_download, "run_playwright_batch", side_effect=results
            ) as browser, mock.patch.object(
                Workspace, "write_summary", return_value={"downloaded_rows": 0}
            ):
                result = args.handler(args)
            self.assertEqual(browser.call_count, 2)
            continuation = browser.call_args_list[1].kwargs
            self.assertTrue(continuation["reuse_private_chromium_session"])
            self.assertFalse(continuation["reuse_live_edge_session"])
            self.assertFalse(continuation["authorize_session_transfer"])
            self.assertEqual(len(result["drain_rounds"]), 2)

    def test_drain_batches_stops_cleanly_when_no_runnable_doi_remains(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                    "--reuse-live-edge-session",
                    "--drain-batches",
                    "3",
                ]
            )
            first = {"batch_size": 1, "pages": [], "requires_user": False}

            attempts = []

            def browser_side_effect(active_workspace, **kwargs):
                attempts.append(kwargs)
                if len(attempts) == 1:
                    row = active_workspace.load_manifest()[0]
                    active_workspace.update_row(row["record_key"], status="downloaded")
                    return first
                return _select_representatives(
                    active_workspace,
                    kwargs["batch_size"],
                    kwargs["ids"],
                    kwargs["publishers"],
                    kwargs["include_elsevier"],
                )

            with mock.patch.object(
                paper_download, "run_fast", return_value={"processed": 0}
            ), mock.patch.object(
                paper_download,
                "run_playwright_batch",
                side_effect=browser_side_effect,
            ) as browser, mock.patch.object(
                Workspace, "write_summary", return_value={"downloaded_rows": 1}
            ), mock.patch.object(
                playwright_batch_module, "visible_plan", return_value={"items": []}
            ):
                result = args.handler(args)
            self.assertEqual(browser.call_count, 2)
            self.assertIs(result["playwright_batch"], first)
            self.assertEqual(len(result["drain_rounds"]), 1)
            self.assertEqual(result["drain_stop_reason"], "no_runnable_doi_records")

    def test_drain_batches_continues_other_publishers_after_daily_limit(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                    "--reuse-live-edge-session",
                    "--drain-batches",
                    "2",
                ]
            )
            limited = {
                "batch_size": 1,
                "pages": [{"record_id": "pd_limited"}],
                "requires_user": False,
                "pause_required": True,
                "publisher_limit_reached": True,
                "limited_publishers": ["elsevier"],
            }
            other_publisher = {
                "batch_size": 1,
                "pages": [],
                "requires_user": False,
                "pause_required": True,
                "publisher_limit_reached": True,
                "limited_publishers": ["elsevier"],
            }
            with mock.patch.object(
                paper_download, "run_fast", return_value={"processed": 0}
            ), mock.patch.object(
                paper_download,
                "run_playwright_batch",
                side_effect=(limited, other_publisher),
            ) as browser:
                result = args.handler(args)
            self.assertEqual(browser.call_count, 2)
            self.assertEqual(result["drain_stop_reason"], "")
            self.assertEqual(len(result["drain_rounds"]), 2)
            self.assertIs(result["playwright_batch"], other_publisher)

    def test_drain_batches_stops_cleanly_when_first_selection_is_empty(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                    "--reuse-live-edge-session",
                    "--drain-batches",
                    "3",
                ]
            )
            with mock.patch.object(
                paper_download, "run_fast", return_value={"processed": 0}
            ), mock.patch.object(
                paper_download,
                "run_playwright_batch",
                side_effect=playwright_batch_module.NoRunnableRecordsError("queue exhausted"),
            ) as browser:
                result = args.handler(args)
            browser.assert_called_once()
            self.assertTrue(result["playwright_batch"]["skipped"])
            self.assertEqual(result["drain_rounds"], [])
            self.assertEqual(result["drain_stop_reason"], "no_runnable_doi_records")

    def test_fused_batch_requires_an_explicit_session_transfer_mode(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                    "--authorize-session-transfer",
                ]
            )
            with mock.patch.object(
                paper_download, "run_fast", return_value={"processed": 1}
            ), mock.patch.object(paper_download, "run_playwright_batch") as browser:
                with self.assertRaises(RuntimeError):
                    args.handler(args)
            browser.assert_not_called()

    def test_edge_login_open_alias_defaults_to_workspace_managed_profile(self):
        args = paper_download.build_parser().parse_args(
            ["edge-login-open", "--workspace", "C:/paper-workspace", "--dry-run"]
        )
        self.assertIsNone(args.source_user_data)
        self.assertEqual(args.source_profile, "Default")

    def test_fused_batch_skips_browser_when_fast_finishes_everything(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--confirm-playwright-batch",
                ]
            )

            def finish_fast(active_workspace, limit=0):
                row = active_workspace.load_manifest()[0]
                active_workspace.update_row(row["record_key"], status="downloaded")
                return {"processed": 1}

            with mock.patch.object(paper_download, "run_fast", side_effect=finish_fast), mock.patch.object(
                paper_download, "run_playwright_batch"
            ) as browser:
                result = args.handler(args)
            browser.assert_not_called()
            self.assertTrue(result["playwright_batch"]["skipped"])

    def test_resume_requires_explicit_human_verification_confirmation(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--resume-playwright-session",
                ]
            )
            with self.assertRaises(RuntimeError):
                args.handler(args)

    def test_retained_refresh_routes_confirmed_live_edge_without_fast_pass(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--refresh-retained-session",
                    "--authorize-session-transfer",
                    "--reuse-live-edge-session",
                ]
            )
            with mock.patch.object(paper_download, "run_fast") as fast, mock.patch.object(
                paper_download,
                "refresh_retained_playwright_session",
                return_value={"session_retained": True},
            ) as refresh:
                result = args.handler(args)
            fast.assert_not_called()
            refresh.assert_called_once_with(
                mock.ANY,
                source_profile="Default",
                authorize_session_transfer=True,
            )
            self.assertIsNone(result["fast_first"])

    def test_retained_refresh_rejects_non_live_session_mode(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            args = paper_download.build_parser().parse_args(
                [
                    "playwright-batch",
                    "--workspace",
                    str(workspace.root),
                    "--refresh-retained-session",
                    "--authorize-session-transfer",
                ]
            )
            with mock.patch.object(
                paper_download, "refresh_retained_playwright_session"
            ) as refresh:
                with self.assertRaises(RuntimeError):
                    args.handler(args)
            refresh.assert_not_called()

    def test_single_publisher_backlog_fills_all_five_browser_channels(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [{"DOI": "10.1038/example-%s" % index} for index in range(6)]
            )
            atomic_write_json(
                workspace.root / "login_confirmation.json",
                {"publishers": ["springer-like"]},
            )
            selected = _select_representatives(
                workspace,
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=False,
            )
            self.assertEqual(len(selected), 5)

    def test_elsevier_permission_denial_gets_three_reopen_rounds_then_manual(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows([{"DOI": "10.1016/permission-test"}])
            row = workspace.load_manifest()[0]
            for expected_round in (1, 2, 3):
                denied = workspace.update_row(
                    row["record_key"],
                    status="access_denied",
                    state_detail="insufficient_permissions",
                )
                updated = _apply_elsevier_permission_recovery(
                    workspace,
                    row,
                    denied,
                )
                self.assertEqual(updated["status"], "browser_needed")
                self.assertTrue(
                    updated["state_detail"].startswith(
                        "elsevier_permission_retry_pending_%s_of_3" % expected_round
                    )
                )
                row = updated
            denied = workspace.update_row(
                row["record_key"],
                status="access_denied",
                state_detail="insufficient_permissions",
            )
            final = _apply_elsevier_permission_recovery(workspace, row, denied)
            self.assertEqual(final["status"], "access_denied")
            self.assertTrue(
                final["state_detail"].startswith(
                    "elsevier_manual_download_required_after_permission_retry_3_of_3"
                )
            )

    def test_non_elsevier_access_denial_remains_terminal(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = _doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            denied = workspace.update_row(
                row["record_key"],
                status="access_denied",
                state_detail="institution_has_no_entitlement",
            )
            final = _apply_elsevier_permission_recovery(workspace, row, denied)
            self.assertEqual(final["status"], "access_denied")
            self.assertEqual(final["state_detail"], "institution_has_no_entitlement")

    def test_authenticated_fetch_revalidates_redirect_before_following(self):
        class RedirectResponse:
            status_code = 302
            headers = {"location": "http://127.0.0.1/private.pdf"}

            def close(self):
                return None

        session = mock.Mock()
        session.get.return_value = RedirectResponse()
        session.headers = {}
        session.cookies = mock.Mock()

        class Page:
            url = "https://publisher.example/article"
            context = SimpleNamespace(cookies=lambda _urls: [])

            def evaluate(self, expression, argument=None):
                if "async ({url, maxBytes" in expression:
                    return {"ok": False, "failure": "page_fetch_unavailable"}
                return None

        page = Page()
        workspace = SimpleNamespace(
            root=Path(tempfile.gettempdir()),
            config={"download": {"max_browser_memory_pdf_bytes": 1024}, "browser": {"navigation_timeout_ms": 1000}},
        )

        def validate(url, *_args, **_kwargs):
            if url.startswith("http://127."):
                raise ValueError("private redirect")
            return url

        with mock.patch("paperdl.playwright_batch.validate_candidate_url", side_effect=validate), mock.patch(
            "requests.Session", return_value=session
        ):
            result = _fetch_url_pdf(workspace, {"record_id": "pd_example"}, page, "https://publisher.example/start", "test")
        self.assertIsNone(result)
        self.assertEqual(session.get.call_count, 1)
        self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
        self.assertTrue(session.get.call_args.kwargs["stream"])

    def test_resume_uses_target_id_and_never_blindly_uses_shifted_index(self):
        first = SimpleNamespace(url="https://link.springer.com/content/pdf/a.pdf")
        second = SimpleNamespace(url="https://link.springer.com/content/pdf/b.pdf")
        row = {"doi": "10.1038/example", "publisher": "springer-like"}
        self.assertIsNone(_resume_page_for_row([first, second], row, recorded_index=0))
        self.assertIs(
            _resume_page_for_row(
                [first, second],
                row,
                recorded_index=0,
                recorded_target_id="target-b",
                live_target_ids={"target-b": second},
            ),
            second,
        )

    def test_new_private_browser_is_stopped_if_batch_raises(self):
        process = mock.Mock()

        def fail_after_launch(*_args, **_kwargs):
            playwright_batch_module._ACTIVE_PRIVATE_PROCESSES.add(process)
            raise RuntimeError("simulated batch failure")

        with mock.patch.object(
            playwright_batch_module,
            "_run_playwright_batch_impl",
            side_effect=fail_after_launch,
        ):
            with self.assertRaises(RuntimeError):
                playwright_batch_module.run_playwright_batch(object())
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=10)
        self.assertNotIn(process, playwright_batch_module._ACTIVE_PRIVATE_PROCESSES)

    def test_source_cookie_query_is_scoped_before_value_filtering(self):
        scopes = _cookie_scope_urls(
            ["springer-like"],
            ["https://link.springer.com/article/10.1038/example?token=ignored"],
        )
        self.assertIn("https://doi.org/", scopes)
        self.assertIn("https://springer.com/", scopes)
        self.assertIn("https://link.springer.com/article/10.1038/example", scopes)
        self.assertNotIn("evil.example", " ".join(scopes))
        self.assertTrue(
            _allowed_cookie(
                {"domain": ".springer.com"},
                ["springer-like"],
                ["https://link.springer.com/article/example"],
            )
        )
        self.assertFalse(
            _allowed_cookie(
                {"domain": ".evil.example"},
                ["springer-like"],
                ["https://link.springer.com/article/example"],
            )
        )
        self.assertEqual(
            _authorized_record_cookie_urls(
                ["springer-like", "springer-like"],
                ["https://link.springer.com/article/a", "https://evil.example/article/b"],
            ),
            ["https://link.springer.com/article/a"],
        )
        self.assertEqual(
            _authorized_record_cookie_urls(
                ["generic"],
                ["https://bank.example/private"],
            ),
            [],
        )

    def test_resume_session_rejects_non_loopback_or_unowned_targets(self):
        base = {
            "schema_version": 1,
            "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
            "session_retained": True,
            "chromium_pid": 123,
            "pages": [{"record_id": "pd_x", "target_id": "target-x"}],
        }
        with self.assertRaises(Exception):
            _validated_resume_session({**base, "chromium_cdp_endpoint": "http://example.org:9222"})
        with self.assertRaises(Exception):
            _validated_resume_session({**base, "chromium_cdp_endpoint": "http://127.0.0.1:9222", "pages": []})
        endpoint, pages = _validated_resume_session(
            {**base, "chromium_cdp_endpoint": "http://127.0.0.1:9222"}
        )
        self.assertEqual(endpoint, "http://127.0.0.1:9222")
        self.assertEqual(pages[0]["target_id"], "target-x")

    def test_retained_private_session_can_start_new_batch_with_unresolved_pages(self):
        warm = {
            "schema_version": 1,
            "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
            "session_retained": True,
            "requires_user": False,
            "chromium_cdp_endpoint": "http://127.0.0.1:9222",
            "chromium_pid": 123,
            "pages": [],
        }
        self.assertEqual(
            playwright_batch_module._validated_warm_private_session(warm),
            "http://127.0.0.1:9222",
        )
        unresolved = {
            **warm,
            "requires_user": True,
            "pages": [{"record_id": "pd", "target_id": "target"}],
        }
        self.assertEqual(
            playwright_batch_module._validated_warm_private_session(unresolved),
            "http://127.0.0.1:9222",
        )

    def test_retained_private_profile_is_workspace_relative_and_reusable(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.root.mkdir(parents=True, exist_ok=True)
            profile = playwright_batch_module._managed_profile(workspace)
            relative = playwright_batch_module._profile_relative_path(workspace, profile)
            self.assertTrue(relative.startswith("_private_runtime/playwright_chromium_profile_"))
            resolved, canonical = playwright_batch_module._validated_retained_profile(
                workspace,
                {"chromium_profile_root": relative},
            )
            self.assertEqual(resolved, profile.resolve())
            self.assertEqual(canonical, relative)

            with self.assertRaises(playwright_batch_module.PlaywrightBatchError):
                playwright_batch_module._validated_retained_profile(
                    workspace,
                    {"chromium_profile_root": str(profile.resolve())},
                )
            with self.assertRaises(playwright_batch_module.PlaywrightBatchError):
                playwright_batch_module._validated_retained_profile(
                    workspace,
                    {"chromium_profile_root": "../outside"},
                )
            with self.assertRaises(playwright_batch_module.PlaywrightBatchError):
                playwright_batch_module._validated_retained_profile(workspace, {})

    def test_legacy_profile_binding_requires_stopped_pid_and_persists_relative_path(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            profile = playwright_batch_module._managed_profile(workspace)
            relative = playwright_batch_module._profile_relative_path(workspace, profile)
            session_path = workspace.root / "playwright_batch_session.json"
            atomic_write_json(
                session_path,
                {
                    "schema_version": 1,
                    "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
                    "session_retained": True,
                    "requires_user": False,
                    "chromium_cdp_endpoint": "http://127.0.0.1:9222",
                    "chromium_pid": 123,
                    "pages": [],
                },
            )
            with mock.patch.object(playwright_batch_module, "_pid_is_running", return_value=True):
                with self.assertRaises(playwright_batch_module.PlaywrightBatchError):
                    playwright_batch_module.bind_stopped_retained_profile(workspace, relative)
            with mock.patch.object(playwright_batch_module, "_pid_is_running", return_value=False):
                migrated = playwright_batch_module.bind_stopped_retained_profile(workspace, relative)
            self.assertEqual(migrated["chromium_profile_root"], relative)
            self.assertTrue(migrated["legacy_profile_bound_at"])

    def test_restarted_profile_closes_restored_nonblank_tabs(self):
        class Page:
            def __init__(self, url):
                self.url = url
                self.closed = False

            def is_closed(self):
                return self.closed

            def close(self):
                self.closed = True

        blank = Page("about:blank")
        restored = Page("https://publisher.example/challenge")
        context = SimpleNamespace(pages=[blank, restored])
        playwright_batch_module._close_restarted_profile_tabs(context)
        self.assertFalse(blank.closed)
        self.assertTrue(restored.closed)

    def test_retained_page_map_merge_preserves_existing_ownership(self):
        existing = [{"record_id": "pd_old", "target_id": "target-old", "page_index": 1}]
        added = [{"record_id": "pd_new", "target_id": "target-new", "page_index": 2}]
        merged = _merge_retained_page_maps(existing, added)
        self.assertEqual(merged, existing + added)
        self.assertEqual(merged[0], existing[0])
        with self.assertRaises(playwright_batch_module.PlaywrightBatchError):
            _merge_retained_page_maps(existing, [{"record_id": "pd_old", "target_id": "target-new"}])

    def test_new_batch_excludes_retained_records_and_defers_human_states(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [{"DOI": "10.1038/example-%s" % index} for index in range(4)]
            )
            atomic_write_json(workspace.root / "login_confirmation.json", {"publishers": ["springer-like"]})
            rows = workspace.load_manifest()
            workspace.update_row(rows[0]["record_key"], status="challenge")
            workspace.update_row(rows[1]["record_key"], status="browser_needed")
            workspace.update_row(rows[2]["record_key"], status="login")
            workspace.update_row(rows[3]["record_key"], status="browser_needed")
            selected = _select_representatives(
                workspace,
                batch_size=3,
                ids=None,
                publishers=None,
                include_elsevier=False,
                excluded_record_ids=(rows[1]["record_id"],),
            )
            self.assertNotIn(rows[1]["record_id"], [item["record_id"] for item in selected])
            self.assertLessEqual(len(selected), 5)
            self.assertEqual(selected[0]["record_id"], rows[3]["record_id"])
            self.assertEqual(len(selected), 1)
            self.assertEqual(selected[0]["status"], "browser_needed")

    def test_elsevier_permission_retry_waits_for_other_ordinary_records(self):
        permission_retry = {
            "record_id": "pd_elsevier",
            "publisher": "elsevier",
            "status": "browser_needed",
            "state_detail": "elsevier_permission_retry_pending_1_of_3",
        }
        ordinary = {
            "record_id": "pd_wiley",
            "publisher": "wiley",
            "status": "browser_needed",
            "state_detail": "",
        }
        with mock.patch.object(
            playwright_batch_module,
            "visible_plan",
            return_value={"items": [permission_retry, ordinary]},
        ):
            selected = _select_representatives(
                mock.Mock(),
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=True,
            )
        self.assertEqual(selected, [ordinary])

    def test_elsevier_permission_retry_runs_when_ordinary_queue_is_empty(self):
        permission_retry = {
            "record_id": "pd_elsevier",
            "publisher": "elsevier",
            "status": "browser_needed",
            "state_detail": "elsevier_permission_retry_pending_2_of_3",
        }
        with mock.patch.object(
            playwright_batch_module,
            "visible_plan",
            return_value={"items": [permission_retry]},
        ):
            selected = _select_representatives(
                mock.Mock(),
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=True,
            )
        self.assertEqual(selected, [permission_retry])

    def test_permission_retry_page_reset_closes_all_nonblank_task_pages(self):
        class Page:
            def __init__(self, url):
                self.url = url
                self.closed = False

            def is_closed(self):
                return self.closed

            def close(self):
                self.closed = True

        blank = Page("about:blank")
        article = Page("https://www.sciencedirect.com/science/article/pii/example")
        viewer = Page("https://www.sciencedirect.com/science/article/pii/example/pdfft")
        context = SimpleNamespace(pages=[blank, article, viewer])
        closed = _reset_elsevier_permission_retry_pages(context)
        self.assertEqual(closed, 2)
        self.assertFalse(blank.closed)
        self.assertTrue(article.closed)
        self.assertTrue(viewer.closed)

    def test_publisher_diversification_never_exceeds_five_records(self):
        items = [
            {
                "record_id": "pd_%s" % index,
                "publisher": "publisher_%s" % index,
                "status": "browser_needed",
            }
            for index in range(6)
        ]
        with mock.patch.object(
            playwright_batch_module,
            "visible_plan",
            return_value={"items": items},
        ):
            selected = _select_representatives(
                mock.Mock(),
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=False,
            )
        self.assertEqual(len(selected), 5)

    def test_human_states_are_selected_after_ordinary_queue_is_empty(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [{"DOI": "10.1038/deferred-%s" % index} for index in range(2)]
            )
            atomic_write_json(workspace.root / "login_confirmation.json", {"publishers": ["springer-like"]})
            rows = workspace.load_manifest()
            workspace.update_row(rows[0]["record_key"], status="challenge")
            workspace.update_row(rows[1]["record_key"], status="login")
            selected = _select_representatives(
                workspace,
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=False,
            )
            self.assertEqual({item["status"] for item in selected}, {"challenge", "login"})

    def test_daily_limit_requires_explicit_record_selection(self):
        daily = {
            "record_id": "pd_daily",
            "publisher": "elsevier",
            "status": "daily_limit",
        }
        challenge = {
            "record_id": "pd_challenge",
            "publisher": "elsevier",
            "status": "challenge",
        }
        with mock.patch.object(
            playwright_batch_module,
            "visible_plan",
            return_value={"items": [daily, challenge]},
        ):
            automatic = _select_representatives(
                mock.Mock(),
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=True,
            )
        self.assertEqual(automatic, [challenge])
        with mock.patch.object(
            playwright_batch_module,
            "visible_plan",
            return_value={"items": [daily]},
        ):
            explicit = _select_representatives(
                mock.Mock(),
                batch_size=1,
                ids=("pd_daily",),
                publishers=None,
                include_elsevier=True,
            )
        self.assertEqual(explicit, [daily])

    def test_automatic_selection_excludes_limited_publishers(self):
        items = [
            {"record_id": "pd_elsevier", "publisher": "elsevier", "status": "browser_needed"},
            {"record_id": "pd_wiley", "publisher": "wiley", "status": "browser_needed"},
        ]
        with mock.patch.object(
            playwright_batch_module,
            "visible_plan",
            return_value={"items": items},
        ):
            selected = _select_representatives(
                mock.Mock(),
                batch_size=5,
                ids=None,
                publishers=None,
                include_elsevier=True,
                excluded_publishers={"elsevier"},
            )
        self.assertEqual(selected, [items[1]])

    def test_explicit_probe_releases_dead_retained_target_slots(self):
        session = {
            "chromium_pid": 123,
            "pages": [
                {"record_id": "pd_%s" % index, "target_id": "target-%s" % index}
                for index in range(5)
            ],
        }
        with mock.patch.object(
            playwright_batch_module,
            "_pid_is_running",
            return_value=False,
        ):
            retained_count, excluded, recovering = _selection_retained_ownership(
                session,
                ("pd_2",),
            )
            automatic_count, automatic_excluded, automatic_recovering = (
                _selection_retained_ownership(session, None)
            )
        self.assertEqual(retained_count, 0)
        self.assertEqual(excluded, set())
        self.assertTrue(recovering)
        self.assertEqual(automatic_count, 0)
        self.assertEqual(automatic_excluded, set())
        self.assertTrue(automatic_recovering)

    def test_daily_limit_compaction_keeps_one_target_per_publisher(self):
        class Page:
            def __init__(self, target_id):
                self.target_id = target_id
                self.closed = False

            def is_closed(self):
                return self.closed

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [
                    {"DOI": "10.1016/limit-one"},
                    {"DOI": "10.1016/limit-two"},
                    {"DOI": "10.1002/limit-three"},
                    {"DOI": "10.1038/challenge-four"},
                ]
            )
            rows = workspace.load_manifest()
            pages = [Page("target-%s" % index) for index in range(4)]
            context = SimpleNamespace(pages=pages)
            page_map = [
                {
                    "record_id": row["record_id"],
                    "target_id": page.target_id,
                    "page_index": index,
                }
                for index, (row, page) in enumerate(zip(rows, pages))
            ]
            entries = [
                {"record_id": rows[0]["record_id"], "state": "daily_limit"},
                {"record_id": rows[1]["record_id"], "state": "daily_limit"},
                {"record_id": rows[2]["record_id"], "state": "daily_limit"},
                {"record_id": rows[3]["record_id"], "state": "challenge"},
            ]
            with mock.patch.object(
                playwright_batch_module,
                "_page_target_id",
                side_effect=lambda _context, page: page.target_id,
            ):
                compacted_pages, compacted_entries = _compact_daily_limit_retained_targets(
                    workspace,
                    context,
                    page_map,
                    entries,
                )
        self.assertEqual(len(compacted_pages), 3)
        self.assertEqual(len(compacted_entries), 3)
        self.assertFalse(pages[0].closed)
        self.assertTrue(pages[1].closed)
        self.assertFalse(pages[2].closed)
        self.assertFalse(pages[3].closed)

    def test_retained_daily_limit_blocks_only_same_publisher(self):
        class Page:
            def __init__(self, target_id, state):
                self.target_id = target_id
                self.state = state
                self.closed = False

            def is_closed(self):
                return self.closed

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [
                    {"DOI": "10.1016/limit"},
                    {"DOI": "10.1016/article"},
                    {"DOI": "10.1002/article"},
                ]
            )
            rows = workspace.load_manifest()
            pages = [
                Page("target-limit", "daily_limit"),
                Page("target-elsevier", "article"),
                Page("target-wiley", "article"),
            ]
            context = SimpleNamespace(pages=pages)
            page_map = [
                {
                    "record_id": row["record_id"],
                    "target_id": page.target_id,
                    "page_index": index,
                }
                for index, (row, page) in enumerate(zip(rows, pages))
            ]

            def automate(_workspace, row, _page):
                return _workspace.update_row(row["record_key"], status="downloaded")

            with mock.patch.object(
                playwright_batch_module,
                "_page_target_id",
                side_effect=lambda _context, page: page.target_id,
            ), mock.patch.object(
                playwright_batch_module,
                "_probe",
                side_effect=lambda page: {"state": page.state, "signals": []},
            ), mock.patch.object(
                playwright_batch_module,
                "_save_page_probe",
            ), mock.patch.object(
                playwright_batch_module,
                "_maybe_auto_verify_challenge",
                side_effect=lambda _workspace, _row, _page, probe, _stage: probe,
            ), mock.patch.object(
                playwright_batch_module,
                "_automate_page_safely",
                side_effect=automate,
            ) as automate_page:
                remaining, entries, results = _resume_retained_pages_in_context(
                    workspace,
                    context,
                    page_map,
                    human_challenge_review=False,
                )

            current = {row["record_id"]: row for row in workspace.load_manifest()}
            automate_page.assert_called_once()
            self.assertEqual(automate_page.call_args.args[1]["publisher"], "wiley")
            self.assertEqual(current[rows[0]["record_id"]]["status"], "daily_limit")
            self.assertEqual(current[rows[1]["record_id"]]["status"], "daily_limit")
            self.assertEqual(current[rows[2]["record_id"]]["status"], "downloaded")
            self.assertEqual(len(remaining), 1)
            self.assertEqual(entries[0]["state"], "daily_limit")
            self.assertEqual(len(results), 2)

    def test_successful_stopped_profile_sentinel_requeues_sibling_limits(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [
                    {"DOI": "10.1016/sentinel", "Title": "Sentinel"},
                    {"DOI": "10.1016/sibling", "Title": "Sibling"},
                ]
            )
            rows = workspace.load_manifest()
            for row in rows:
                workspace.update_row(row["record_key"], status="daily_limit")
            sentinel = workspace.load_manifest()[0]
            workspace.update_row(sentinel["record_key"], status="downloaded")

            released = _release_daily_limit_rows_after_sentinel(
                workspace,
                (sentinel["record_id"],),
                sentinel,
                {"status": "downloaded"},
            )

            current = {
                row["record_id"]: row for row in workspace.load_manifest()
            }
            self.assertEqual(len(released), 1)
            self.assertEqual(current[released[0]]["status"], "browser_needed")
            self.assertEqual(current[sentinel["record_id"]]["status"], "downloaded")

    def test_continuation_closes_new_deferred_targets_and_preserves_existing_map(self):
        class Page:
            def __init__(self, target_id):
                self.target_id = target_id
                self.closed = False

            def is_closed(self):
                return self.closed

            def close(self):
                self.closed = True

        old_page = Page("target-old")
        new_page = Page("target-new")
        context = SimpleNamespace(pages=[old_page, new_page])
        existing = [{"record_id": "pd_old", "target_id": "target-old", "page_index": 1}]
        added = [{"record_id": "pd_new", "target_id": "target-new", "page_index": 2}]
        with mock.patch.object(
            playwright_batch_module,
            "_page_target_id",
            side_effect=lambda _context, page: page.target_id,
        ):
            remaining = _close_new_retained_targets(context, added)
        self.assertEqual(remaining, [])
        self.assertFalse(old_page.closed)
        self.assertTrue(new_page.closed)
        self.assertEqual(_merge_retained_page_maps(existing, remaining), existing)

    def test_continuation_keeps_new_target_recoverable_when_close_fails(self):
        page = SimpleNamespace(
            target_id="target-new",
            is_closed=lambda: False,
            close=mock.Mock(side_effect=RuntimeError("still open")),
        )
        context = SimpleNamespace(pages=[page])
        added = [{"record_id": "pd_new", "target_id": "target-new", "page_index": 1}]
        with mock.patch.object(
            playwright_batch_module,
            "_page_target_id",
            side_effect=lambda _context, value: value.target_id,
        ):
            self.assertEqual(_close_new_retained_targets(context, added), added)

    def test_checkpoint_keeps_processed_manual_page_recoverable(self):
        rows = [
            {"record_id": "pd_manual", "record_key": "key-manual"},
            {"record_id": "pd_done", "record_key": "key-done"},
        ]
        manifest_rows = {
            "key-manual": {"status": "page_confirmation_needed"},
            "key-done": {"status": "downloaded"},
        }
        self.assertEqual(
            _checkpoint_retained_record_ids(
                rows,
                {"key-manual", "key-done"},
                manifest_rows,
            ),
            {"pd_manual"},
        )

    def test_checkpoint_keeps_daily_limit_page_recoverable(self):
        rows = [{"record_id": "pd_limited", "record_key": "key-limited"}]
        manifest_rows = {"key-limited": {"status": "daily_limit"}}
        self.assertEqual(
            _checkpoint_retained_record_ids(
                rows,
                {"key-limited"},
                manifest_rows,
            ),
            {"pd_limited"},
        )

    def test_selection_phase_only_defers_automatic_ordinary_records(self):
        items = [
            {"record_id": "pd_auto", "status": "browser_needed"},
            {"record_id": "pd_human", "status": "challenge"},
        ]
        self.assertEqual(
            _selection_phase_defer_ids(items, None, continuation=True),
            {"pd_auto"},
        )
        self.assertEqual(
            _selection_phase_defer_ids(items, ("pd_human",), continuation=True),
            set(),
        )
        self.assertEqual(
            _selection_phase_defer_ids(
                [{"record_id": "pd_human", "status": "challenge"}],
                None,
                continuation=True,
            ),
            set(),
        )

    def test_retained_metadata_partitions_blocked_and_manual_states(self):
        blocked, manual = _partition_retained_metadata(
            [
                {"record_id": "pd_challenge", "state": "challenge"},
                {"record_id": "pd_login", "state": "login"},
                {"record_id": "pd_cookie", "state": "cookie_auth_missing"},
                {"record_id": "pd_limit", "state": "daily_limit"},
                {"record_id": "pd_manual", "state": "page_confirmation_needed"},
            ]
        )
        self.assertEqual(
            [item["record_id"] for item in blocked],
            ["pd_challenge", "pd_login", "pd_cookie", "pd_limit"],
        )
        self.assertEqual([item["record_id"] for item in manual], ["pd_manual"])

    def test_daily_limit_publishers_are_derived_from_owned_records(self):
        entries = [
            {"record_id": "pd_limit", "state": "daily_limit"},
            {"record_id": "pd_login", "state": "login"},
        ]
        rows = [
            {"record_id": "pd_limit", "publisher": "Elsevier"},
            {"record_id": "pd_login", "publisher": "Wiley"},
        ]
        self.assertEqual(_daily_limit_publishers(entries, rows), {"elsevier"})

    def test_legacy_manual_metadata_state_is_preserved_for_owned_page(self):
        session = {
            "pages": [{"record_id": "pd_old", "target_id": "target-old"}],
            "still_blocked": [],
            "manual_review": [{"record_id": "pd_old", "state": "article"}],
        }
        blocked, manual = _normalize_prior_retained_metadata(session)
        self.assertEqual(blocked, [])
        self.assertEqual(manual[0]["record_id"], "pd_old")
        self.assertEqual(manual[0]["state"], "page_confirmation_needed")
        self.assertEqual(manual[0]["observed_state"], "article")

    def test_retained_metadata_coverage_matches_page_ownership(self):
        page_map = [
            {"record_id": "pd_blocked", "target_id": "target-b"},
            {"record_id": "pd_manual", "target_id": "target-m"},
        ]
        blocked = [{"record_id": "pd_blocked", "state": "challenge"}]
        manual = [{"record_id": "pd_manual", "state": "page_confirmation_needed"}]
        playwright_batch_module._validate_retained_metadata_coverage(page_map, blocked, manual)
        with self.assertRaises(playwright_batch_module.PlaywrightBatchError):
            playwright_batch_module._validate_retained_metadata_coverage(page_map, blocked, [])

    def test_resume_completion_sends_browser_close_to_owned_pid(self):
        session = mock.Mock()
        browser = mock.Mock()
        browser.new_browser_cdp_session.return_value = session
        with mock.patch.object(playwright_batch_module, "_cdp_browser_pid", return_value=123), mock.patch.object(
            playwright_batch_module, "_pid_is_running", return_value=False
        ):
            _close_connected_cdp_browser(browser, 123)
        session.send.assert_called_once_with("Browser.close")


if __name__ == "__main__":
    unittest.main()
