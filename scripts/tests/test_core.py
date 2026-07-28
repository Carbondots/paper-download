from __future__ import annotations

import copy
import csv
import json
import os
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.config import load_config, validate_config
from paperdl.http_downloader import download_one_http, run_fast
from paperdl.input_table import build_manifest_records, read_input_rows
from paperdl.lock import WorkspaceLock
from paperdl.net import SafeResponse, candidate_allowed_hosts, host_matches, safe_get, validate_candidate_url, validate_public_http_url
from paperdl.privacy import cleanup_private_data
from paperdl.publishers import classify_page, detect_publisher, publisher_mixed_rows
from paperdl.reconcile import reconcile_files
from paperdl.session import clone_local_profile
from paperdl.util import atomic_write_json, is_pdf_bytes, normalize_doi, read_json, redact_url, sha256_file
from paperdl.workspace import Workspace


def valid_pdf(label: bytes = b"fixture") -> bytes:
    return b"%PDF-1.4\n" + label + b"X" * 1400 + b"\n%%EOF\n"


def write_input(path: Path, rows=None) -> None:
    rows = rows or [{"DOI": "10.1016/S0016-7037(97)00052-0", "Title": "A paper"}]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def make_workspace(base: Path, rows=None) -> Workspace:
    input_path = base / "input.csv"
    write_input(input_path, rows=rows)
    workspace = Workspace(base / "workspace")
    workspace.initialize_from_table(input_path)
    return workspace


class AtomicWriteTests(unittest.TestCase):
    def test_atomic_json_retries_transient_replace_permission_error(self):
        with tempfile.TemporaryDirectory() as raw:
            target = Path(raw) / "state.json"
            original_replace = os.replace
            calls = []

            def flaky_replace(source, destination):
                calls.append((source, destination))
                if len(calls) < 3:
                    raise PermissionError("simulated transient file lock")
                return original_replace(source, destination)

            with mock.patch("paperdl.util.os.replace", side_effect=flaky_replace), mock.patch(
                "paperdl.util.time.sleep"
            ) as sleep:
                atomic_write_json(target, {"ok": True})

            self.assertEqual(read_json(target), {"ok": True})
            self.assertEqual(len(calls), 3)
            self.assertEqual(sleep.call_count, 2)


class InputAndClassificationTests(unittest.TestCase):
    def test_daily_limit_outranks_pdf_viewer_shell_evidence(self):
        state = classify_page(
            "https://www.sciencedirect.com/science/article/pii/example/pdfft",
            "PDF Viewer",
            "Page 1 of 8 Zoom in Zoom out Daily bulk download limit",
            "text/html",
        )
        self.assertEqual(state["state"], "daily_limit")

    def test_daily_limit_is_reported_as_pause_not_user_action(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            workspace.update_row(
                row["record_key"],
                status="daily_limit",
                state_detail="daily bulk download limit",
            )
            payload = workspace.write_action_required()
            self.assertFalse(payload["requires_user"])
            self.assertTrue(payload["pause_required"])
            self.assertEqual(payload["pause_event_count"], 1)
            self.assertEqual(payload["events"][0]["status"], "daily_limit")

    def test_target_pdf_uses_explicit_final_sequence_prefix(self):
        accepted, rejected = build_manifest_records([{"DOI": "10.1038/example", "Title": "Paper Title", "最终序号": "423"}])
        self.assertEqual(rejected, [])
        self.assertEqual(accepted[0]["target_pdf"], "423_Paper_Title.pdf")

    def test_target_pdf_falls_back_to_source_row_prefix(self):
        accepted, rejected = build_manifest_records([{"DOI": "10.1038/example", "Title": "Paper Title"}])
        self.assertEqual(rejected, [])
        self.assertEqual(accepted[0]["target_pdf"], "2_Paper_Title.pdf")

    def test_empty_delimited_inputs_return_empty(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            for suffix in (".csv", ".tsv", ".txt", ".list"):
                path = root / ("empty" + suffix)
                path.write_bytes(b"")
                self.assertEqual(read_input_rows(path), [])

    def test_plain_text_direct_pdf_urls_share_the_table_intake(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "pdf_urls.txt"
            path.write_text("https://example.org/one.pdf\n", encoding="utf-8")
            accepted, rejected = build_manifest_records(read_input_rows(path))
            self.assertEqual(rejected, [])
            self.assertEqual(accepted[0]["input_kind"], "pdf_url")
            self.assertEqual(accepted[0]["direct_pdf_url"], "https://example.org/one.pdf")

    def test_unsafe_auxiliary_pdf_url_does_not_discard_valid_doi(self):
        accepted, rejected = build_manifest_records(
            [
                {
                    "DOI": "10.1038/example",
                    "Direct PDF URL": "https://example.org/signed.pdf?token=SECRET",
                }
            ]
        )
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]["doi"], "10.1038/example")
        self.assertEqual(accepted[0]["direct_pdf_url"], "")
        self.assertEqual(rejected[0]["reason"], "unsafe_or_query_bearing_direct_pdf_url")
        self.assertNotIn("SECRET", str(rejected))

    def test_same_direct_pdf_url_is_not_silently_bound_to_two_dois(self):
        accepted, rejected = build_manifest_records(
            [
                {"DOI": "10.1038/first", "Direct PDF URL": "https://example.org/shared.pdf"},
                {"DOI": "10.1038/second", "Direct PDF URL": "https://example.org/shared.pdf"},
            ]
        )
        self.assertEqual(len(accepted), 2)
        self.assertEqual(accepted[0]["direct_pdf_url"], "https://example.org/shared.pdf")
        self.assertEqual(accepted[1]["direct_pdf_url"], "")
        self.assertEqual(rejected[0]["reason"], "direct_pdf_url_identity_conflict_auxiliary_dropped")

    def test_csv_tsv_xlsx_build_identical_doi_records(self):
        rows = [
            {"DOI": "10.1016/S0016-7037(97)00052-0.", "Title": "First"},
            {"DOI": "https://doi.org/10.1021/ACS.JPCC.5C00001?utm_source=x", "Title": "Second"},
            {"DOI": "10.1016/S0016-7037(97)00052-0", "Title": "Duplicate"},
            {"DOI": "not-a-doi", "Title": "Invalid"},
        ]
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            csv_path = root / "input.csv"
            tsv_path = root / "input.tsv"
            write_input(csv_path, rows)
            with tsv_path.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=("DOI", "Title"), delimiter="\t")
                writer.writeheader()
                writer.writerows(rows)
            paths = [csv_path, tsv_path]
            try:
                from openpyxl import Workbook

                xlsx_path = root / "input.xlsx"
                workbook = Workbook()
                sheet = workbook.active
                sheet.append(["DOI", "Title"])
                for row in rows:
                    sheet.append([row["DOI"], row["Title"]])
                workbook.save(str(xlsx_path))
                workbook.close()
                paths.append(xlsx_path)
            except ImportError:
                pass
            snapshots = []
            for path in paths:
                accepted, rejected = build_manifest_records(read_input_rows(path))
                snapshots.append(([(row["doi"], row["record_id"]) for row in accepted], [row["reason"] for row in rejected]))
            self.assertTrue(all(snapshot == snapshots[0] for snapshot in snapshots))
            self.assertEqual(len(snapshots[0][0]), 2)
            self.assertEqual(snapshots[0][1], ["duplicate_doi", "missing_or_invalid_doi"])

    def test_normalize_doi_edge_cases(self):
        cases = {
            "doi:10.1038/S41586-024-00001-2).": "10.1038/s41586-024-00001-2",
            "https://doi.org/10.1021/ACS.JPCC.5C00001?utm_source=x": "10.1021/acs.jpcc.5c00001",
            "10.1002/(SICI)1099-0844(199912)17:4<290::AID-CBF849>3.0.CO;2-P": "10.1002/(sici)1099-0844(199912)17:4<290::aid-cbf849>3.0.co;2-p",
            "not a doi": "",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(normalize_doi(value), expected)

    def test_host_evidence_overrides_doi_prefix(self):
        self.assertEqual(detect_publisher("10.1016/example", "https://onlinelibrary.wiley.com/doi/10.1016/example"), "wiley")
        self.assertEqual(detect_publisher("10.5555/example", "https://evilsciencedirect.com/a"), "generic")
        self.assertEqual(detect_publisher("10.26599/example", "https://www.sciopen.com/article/example"), "sciopen")

    def test_article_header_sign_in_does_not_become_login_wall(self):
        body = "Article Authors DOI Abstract Full text View PDF Cite Sign in"
        self.assertEqual(classify_page("https://journal.example/article", "Paper", body)["state"], "article")

    def test_pdf_viewer_with_header_sign_in_remains_viewer(self):
        body = "PDF viewer Page 1 of 12 Zoom in Zoom out Download file Sign in"
        state = classify_page("https://journal.example/epdf/10.1234/example", "Viewer", body)
        self.assertEqual(state["state"], "pdf")
        self.assertEqual(state["sub_state"], "pdf_viewer_shell")

    def test_pdf_viewer_outranks_institutional_login_header(self):
        body = "PDF viewer Page 1 of 12 Zoom in Download file Institutional access"
        state = classify_page("https://journal.example/epdf/10.1234/example", "Viewer", body)
        self.assertEqual(state["state"], "pdf")

    def test_pdf_header_does_not_override_challenge_dom(self):
        for body in (
            "<html><body>Request Verification: In Progress Request ID: 1</body></html>",
            "<html><iframe src='https://challenges.cloudflare.com/turnstile'></iframe> Verify you are human</html>",
        ):
            state = classify_page("https://example.org/file.pdf", "", body, "application/pdf")
            self.assertEqual(state["state"], "challenge")

    def test_article_mentioning_captcha_remains_article(self):
        body = "Article title Authors DOI Abstract This study measures CAPTCHA usability. View PDF Cite Full text."
        state = classify_page("https://journal.example/article", "A study", body, "text/html")
        self.assertEqual(state["state"], "article")

    def test_article_discussion_of_verification_or_unusual_traffic_remains_article(self):
        for body in (
            "Article Authors DOI Abstract This study discusses CAPTCHA usability and robot verification systems. View PDF Full text.",
            "Article Authors DOI Abstract Our classifier detected unusual traffic in the dataset. View PDF Full text.",
        ):
            with self.subTest(body=body):
                state = classify_page("https://journal.example/article", "A study", body, "text/html")
                self.assertEqual(state["state"], "article")

    def test_verification_overlay_outranks_loaded_article_dom(self):
        body = "Article Authors DOI Abstract View PDF Full text Verify you are human"
        state = classify_page("https://journal.example/article", "Paper", body)
        self.assertEqual(state["state"], "challenge")

    def test_full_page_verification_shell_outranks_loaded_article_dom(self):
        for overlay in (
            "Unable to access your content",
            "Checking your browser before accessing this content",
            "Unusual traffic detected. Please verify.",
        ):
            with self.subTest(overlay=overlay):
                body = "Article Authors DOI Abstract View PDF Full text " + overlay
                state = classify_page("https://journal.example/article", "Paper", body)
                self.assertEqual(state["state"], "challenge")
                self.assertEqual(state["sub_state"], "full_page_verification_shell")

    def test_neutral_viewer_url_uses_strong_dom_evidence(self):
        body = "PDF viewer Page 1 of 12 Zoom in Zoom out Download file"
        state = classify_page("https://journal.example/viewer?id=123", "Viewer", body)
        self.assertEqual(state["state"], "pdf")

    def test_pdf_validation_requires_magic_size_and_eof(self):
        self.assertTrue(is_pdf_bytes(valid_pdf(), 1024, 10_000))
        self.assertFalse(is_pdf_bytes(b"%PDF" + b"X" * 1400, 1024, 10_000))
        self.assertFalse(is_pdf_bytes(b"<html>not pdf</html>" * 100, 1024, 10_000))
        self.assertFalse(is_pdf_bytes(valid_pdf(), 1024, 100))

    def test_pdf_validation_rejects_browser_print_artifacts(self):
        for producer in (
            b"/Producer (Skia/PDF m140)",
            b"/Producer(Microsoft Print To PDF)",
            b"/Producer (Microsoft Print To PDF)",
        ):
            with self.subTest(producer=producer):
                printed_page = valid_pdf(producer)
                self.assertFalse(is_pdf_bytes(printed_page, 1024, 10_000))

    def test_raw_pdf_classification_requires_magic_not_header_alone(self):
        self.assertEqual(classify_page("https://example.org/a", "", "%PDF-1.7 binary", "application/pdf")["state"], "pdf")
        self.assertNotEqual(classify_page("https://example.org/a", "", "plain text", "application/pdf")["state"], "pdf")


class NetworkAndConfigTests(unittest.TestCase):
    def test_playwright_batch_policy_and_checkpoints_are_validated(self):
        from paperdl.config import default_config_path

        config = json.loads(default_config_path().read_text(encoding="utf-8"))
        validate_config(config)
        invalid = copy.deepcopy(config)
        invalid["browser"]["challenge_check_seconds"] = [600, 200]
        with self.assertRaises(ValueError):
            validate_config(invalid)
        single = copy.deepcopy(config)
        single["browser"]["challenge_check_seconds"] = [120]
        validate_config(single)

    def test_oup_allows_its_silverchair_pdf_delivery_host(self):
        allowed = candidate_allowed_hosts("https://academic.oup.com/journal/article/1/1/1", "oup")
        self.assertTrue(host_matches("watermark02.silverchair.com", allowed))

    def test_ssrf_rejects_private_special_and_dns_private_targets(self):
        for url in (
            "http://localhost/a",
            "http://127.0.0.1/a",
            "http://[::1]/a",
            "http://169.254.169.254/latest/meta-data",
            "file:///etc/passwd",
            "ftp://example.org/a",
            "https://user:pass@example.org/a",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_public_http_url(url, resolve_dns=False)
        with mock.patch("paperdl.net._resolved_addresses", return_value=("192.168.1.10",)):
            with self.assertRaises(ValueError):
                validate_public_http_url("https://public-looking.example/a")

    def test_redirect_is_revalidated_before_following(self):
        class Response:
            is_redirect = True
            is_permanent_redirect = False
            headers = {"Location": "http://169.254.169.254/latest/meta-data"}
            url = "https://public.example/start"

            def close(self):
                return None

        class Session:
            def __init__(self):
                self.calls = 0

            def get(self, *args, **kwargs):
                self.calls += 1
                return Response()

        session = Session()
        with mock.patch("paperdl.net._resolved_addresses", return_value=("93.184.216.34",)):
            with self.assertRaises(ValueError):
                safe_get(session, "https://public.example/start", timeout=1)
        self.assertEqual(session.calls, 1)

    def test_non_pdf_stream_uses_html_memory_limit(self):
        class Response:
            is_redirect = False
            is_permanent_redirect = False
            headers = {"Content-Type": "text/html"}
            url = "https://public.example/article"
            status_code = 200

            def iter_content(self, chunk_size):
                yield b"<html>" + b"X" * 80
                yield b"X" * 80

            def close(self):
                return None

        class Session:
            def get(self, *args, **kwargs):
                return Response()

        with mock.patch("paperdl.net._resolved_addresses", return_value=("93.184.216.34",)):
            with self.assertRaises(ValueError):
                safe_get(Session(), "https://public.example/article", timeout=1, max_bytes=1000, max_non_pdf_bytes=100)

    def test_candidate_allowlist_does_not_collapse_public_suffix(self):
        with self.assertRaises(ValueError):
            validate_candidate_url(
                "https://evil.co.uk/a.pdf",
                "https://journal.example.co.uk/article",
                "generic",
                resolve_dns=False,
            )

    def test_sensitive_config_surfaces_are_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            config = load_config(Path(raw))
        bad_env = copy.deepcopy(config)
        bad_env["oa_sources"]["openalex_api_key_env"] = "OPENAI_API_KEY"
        with self.assertRaises(ValueError):
            validate_config(bad_env)
        bad_exec = copy.deepcopy(config)
        bad_exec["browser"]["executable_path"] = "C:/temp/untrusted.exe"
        with self.assertRaises(ValueError):
            validate_config(bad_exec)
        bad_memory = copy.deepcopy(config)
        bad_memory["download"]["max_browser_memory_pdf_bytes"] = bad_memory["download"]["max_pdf_bytes"] + 1
        with self.assertRaises(ValueError):
            validate_config(bad_memory)
        bad_proxy = copy.deepcopy(config)
        bad_proxy["download"]["trust_env"] = True
        with self.assertRaises(ValueError):
            validate_config(bad_proxy)
        bad_type = copy.deepcopy(config)
        bad_type["download"]["max_attempts"] = "3"
        with self.assertRaises(ValueError):
            validate_config(bad_type)
        bad_unknown = copy.deepcopy(config)
        bad_unknown["download"]["surprise_option"] = True
        with self.assertRaises(ValueError):
            validate_config(bad_unknown)

    def test_external_registry_requires_per_invocation_authorization(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = Workspace(root / "workspace")
            workspace.config["paths"]["registry_roots"] = [str(root / "external")]
            with self.assertRaises(RuntimeError):
                workspace.registry_roots()
            authorized = Workspace(root / "workspace", allow_external_registry_roots=True)
            authorized.config["paths"]["registry_roots"] = [str(root / "external")]
            self.assertEqual(len(authorized.registry_roots()), 2)


class StateAndSecurityTests(unittest.TestCase):
    def test_publisher_mixed_rows_puts_elsevier_last(self):
        rows = [{"publisher": "elsevier", "record_id": "e"}, {"publisher": "oup", "record_id": "o"}]
        self.assertEqual([row["record_id"] for row in publisher_mixed_rows(rows)], ["o", "e"])

    def test_manifest_rejects_corruption_and_csv_formula_is_neutralized(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw), [{"DOI": "10.1016/example", "Title": "=DANGEROUS()"}])
            manifest_text = workspace.manifest_path.read_text(encoding="utf-8-sig")
            self.assertIn("'=DANGEROUS()", manifest_text)
            rows = workspace.load_manifest()
            rows[0]["status"] = "made_up_state"
            with workspace.manifest_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
            with self.assertRaises(ValueError):
                workspace.load_manifest()

    def test_resolved_host_publisher_is_persisted(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            html = b"<html><body>Article Authors DOI Abstract Full text</body></html>"
            response = SafeResponse(200, "https://onlinelibrary.wiley.com/doi/example", {"Content-Type": "text/html"}, html, ())
            with mock.patch("paperdl.http_downloader.discover_oa_candidates", return_value=[]), mock.patch(
                "paperdl.http_downloader.validate_public_http_url", return_value="ok"
            ), mock.patch("paperdl.http_downloader.safe_get", return_value=response):
                updated = download_one_http(workspace, row, session=object())
            self.assertEqual(updated["publisher"], "wiley")
            self.assertEqual(workspace.load_manifest()[0]["publisher"], "wiley")

    def test_doi_oa_pass_precedes_auxiliary_direct_pdf(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [{"DOI": "10.1038/example", "Direct PDF URL": "https://repository.example/direct.pdf"}]
            )
            row = workspace.load_manifest()[0]
            oa_response = SafeResponse(
                200,
                "https://oa.example/article.pdf",
                {"Content-Type": "application/pdf"},
                valid_pdf(b"oa"),
                (),
            )
            with mock.patch(
                "paperdl.http_downloader.discover_oa_candidates",
                return_value=[{"url": "https://oa.example/article.pdf", "source": "test"}],
            ), mock.patch("paperdl.http_downloader.safe_get", return_value=oa_response) as getter:
                updated = download_one_http(workspace, row, session=object())
            self.assertEqual(updated["status"], "downloaded")
            self.assertEqual(getter.call_args_list[0].args[1], "https://oa.example/article.pdf")
            self.assertEqual(getter.call_count, 1)

    def test_doi_failure_uses_direct_pdf_only_as_fallback(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [{"DOI": "10.1038/example", "Direct PDF URL": "https://repository.example/direct.pdf"}]
            )
            row = workspace.load_manifest()[0]
            doi_response = SafeResponse(
                404,
                "https://publisher.example/missing",
                {"Content-Type": "text/html"},
                b"<html>not found</html>",
                (),
            )
            direct_response = SafeResponse(
                200,
                "https://repository.example/direct.pdf",
                {"Content-Type": "application/pdf"},
                valid_pdf(b"direct"),
                (),
            )
            with mock.patch("paperdl.http_downloader.discover_oa_candidates", return_value=[]), mock.patch(
                "paperdl.http_downloader.validate_public_http_url", return_value="ok"
            ), mock.patch(
                "paperdl.http_downloader.safe_get", side_effect=[doi_response, direct_response]
            ) as getter:
                updated = download_one_http(workspace, row, session=object())
            self.assertEqual(updated["status"], "downloaded")
            self.assertEqual(
                [call.args[1] for call in getter.call_args_list],
                ["https://doi.org/10.1038/example", "https://repository.example/direct.pdf"],
            )

    def test_init_writes_explicit_progress_state(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            progress = read_json(workspace.progress_path)
            self.assertEqual(progress["stage"], "initialized")
            self.assertEqual(progress["accepted_rows"], 1)

    def test_fast_exhaustion_transitions_to_browser_needed(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            workspace.update_row(row["record_key"], attempts_fast=str(workspace.config["download"]["max_attempts"]))
            with mock.patch("paperdl.http_downloader.make_session", return_value=object()):
                run_fast(workspace)
            updated = workspace.load_manifest()[0]
            self.assertEqual(updated["status"], "browser_needed")
            self.assertEqual(updated["state_detail"], "fast_attempt_ceiling")

    def test_direct_pdf_exhaustion_does_not_create_invalid_doi_browser_route(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows([{"Direct PDF URL": "https://example.org/article.pdf"}])
            row = workspace.load_manifest()[0]
            workspace.update_row(row["record_key"], attempts_fast=str(workspace.config["download"]["max_attempts"]))
            with mock.patch("paperdl.http_downloader.make_session", return_value=object()):
                run_fast(workspace)
            updated = workspace.load_manifest()[0]
            self.assertEqual(updated["status"], "access_denied")
            self.assertIn("no_doi_browser_route", updated["state_detail"])

    def test_persistent_state_is_redacted(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = make_workspace(
                root,
                [{"DOI": "10.1016/example", "URL": "https://user:pass@example.org/a?token=SECRET#frag", "Title": "Paper"}],
            )
            row = workspace.load_manifest()[0]
            workspace.update_row(row["record_key"], last_error="authorization=SECRET", pdf_url="https://x.example/p.pdf?token=SECRET")
            workspace.write_progress("test", current={"url": "https://x.example/a?token=SECRET"}, token="SECRET")
            workspace.log_event("test", row, nested={"cookie": "SECRET"})
            for path in (workspace.manifest_path, workspace.progress_path, workspace.event_path, workspace.action_path):
                text = path.read_text(encoding="utf-8-sig")
                self.assertNotIn("SECRET", text, str(path))
                self.assertNotIn("user:pass", text, str(path))

    def test_workspace_lock_is_exclusive(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = WorkspaceLock(root, "first")
            second = WorkspaceLock(root, "second")
            first.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()

    def test_reconcile_dry_run_and_apply_quarantine(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            target = workspace.target_path(row)
            target.write_bytes(valid_pdf(b"same"))
            duplicate = workspace.pdf_dir / "duplicate.pdf"
            duplicate.write_bytes(target.read_bytes())
            invalid = workspace.pdf_dir / "invalid.pdf"
            invalid.write_bytes(b"<html>blocked</html>")
            dry = reconcile_files(workspace, apply=False)
            self.assertTrue(target.exists() and duplicate.exists() and invalid.exists())
            self.assertEqual(dry["mode"], "dry_run")
            applied = reconcile_files(workspace, apply=True)
            self.assertEqual(applied["mode"], "applied")
            self.assertTrue(target.exists())
            self.assertFalse(duplicate.exists())
            self.assertFalse(invalid.exists())
            self.assertTrue(all("quarantine" in item["target"] for item in applied["moved"]))

    def test_reconcile_preserves_expected_hash_anchor(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            expected = workspace.target_path(row)
            expected.write_bytes(valid_pdf(b"expected"))
            digest = sha256_file(expected)
            workspace.update_row(row["record_key"], status="downloaded", pdf_sha256=digest, resolved_pdf_path=str(expected))
            external = Path(raw) / "external"
            external.mkdir()
            (external / expected.name).write_bytes(valid_pdf(b"different"))
            workspace.config["paths"]["registry_roots"] = [str(external)]
            workspace.allow_external_registry_roots = True
            workspace.reconcile()
            updated = workspace.load_manifest()[0]
            self.assertEqual(updated["status"], "downloaded")
            self.assertEqual(updated["pdf_sha256"], digest)

    def test_reconcile_keeps_two_manifest_referenced_identical_pdfs(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(
                Path(raw),
                [
                    {"DOI": "10.1016/first", "Title": "First"},
                    {"DOI": "10.1016/second", "Title": "Second"},
                ],
            )
            rows = workspace.load_manifest()
            for row in rows:
                workspace.target_path(row).write_bytes(valid_pdf(b"identical"))
            result = reconcile_files(workspace, apply=True)
            self.assertEqual(result["duplicates"], [])
            self.assertTrue(all(workspace.target_path(row).exists() for row in rows))

    def test_initialize_from_rows_migrates_downloaded_local_pdf_to_new_target_name(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw), [{"DOI": "10.1016/example", "Title": "Local Rename", "最终序号": "423"}])
            row = workspace.load_manifest()[0]
            old_target = "pd_legacy_Local_Rename__10_1016_example.pdf"
            old_path = workspace.pdf_dir / old_target
            old_path.write_bytes(valid_pdf(b"legacy"))
            workspace.update_row(
                row["record_key"],
                target_pdf=old_target,
                status="downloaded",
                pdf_sha256=sha256_file(old_path),
                resolved_pdf_path=str(old_path),
            )
            workspace.initialize_from_rows([{"DOI": "10.1016/example", "Title": "Local Rename", "最终序号": "423"}])
            updated = workspace.load_manifest()[0]
            self.assertEqual(updated["target_pdf"], "423_Local_Rename.pdf")
            self.assertFalse(old_path.exists())
            self.assertTrue((workspace.pdf_dir / "423_Local_Rename.pdf").exists())
            self.assertEqual(updated["status"], "downloaded")

    def test_initialize_from_rows_keeps_external_downloaded_pdf_target_name(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = make_workspace(root, [{"DOI": "10.1016/example", "Title": "External Rename", "最终序号": "423"}])
            row = workspace.load_manifest()[0]
            external_dir = root / "external"
            external_dir.mkdir()
            old_target = "pd_legacy_External_Rename__10_1016_example.pdf"
            external_path = external_dir / old_target
            external_path.write_bytes(valid_pdf(b"external"))
            workspace.config["paths"]["registry_roots"] = [str(external_dir)]
            workspace.allow_external_registry_roots = True
            workspace.update_row(
                row["record_key"],
                target_pdf=old_target,
                status="downloaded",
                pdf_sha256=sha256_file(external_path),
                resolved_pdf_path=str(external_path),
            )
            workspace.initialize_from_rows([{"DOI": "10.1016/example", "Title": "External Rename", "最终序号": "423"}])
            updated = workspace.load_manifest()[0]
            self.assertEqual(updated["target_pdf"], old_target)
            self.assertTrue(external_path.exists())

    def test_initialize_from_rows_updates_pending_rows_to_new_target_name(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw), [{"DOI": "10.1016/example", "Title": "Pending Rename", "最终序号": "423"}])
            row = workspace.load_manifest()[0]
            workspace.update_row(row["record_key"], target_pdf="pd_legacy_Pending_Rename__10_1016_example.pdf")
            workspace.initialize_from_rows([{"DOI": "10.1016/example", "Title": "Pending Rename", "最终序号": "423"}])
            updated = workspace.load_manifest()[0]
            self.assertEqual(updated["target_pdf"], "423_Pending_Rename.pdf")

    def test_profile_clone_detects_lock_and_rolls_back_swap_failure(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = Workspace(root / "workspace")
            workspace.config["policy"]["allow_profile_seed"] = True
            source = root / "source"
            profile = source / "Profile 1"
            profile.mkdir(parents=True)
            (source / "Local State").write_text("{}", encoding="utf-8")
            (profile / "Preferences").write_text("{}", encoding="utf-8")
            (source / "SingletonLock").write_text("active", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                clone_local_profile(workspace, source, "Profile 1", authorize=True, source_browser_closed=True)
            (source / "SingletonLock").unlink()
            target = workspace.root / "_private_runtime" / "browser_profile"
            target.mkdir(parents=True)
            (target / ".paper-download-profile").write_text("managed", encoding="utf-8")
            (target / "old.txt").write_text("old", encoding="utf-8")
            original_replace = os.replace

            def fail_new_profile(src, dst):
                if "profile_clone_staging" in str(src) and Path(dst).name == "browser_profile":
                    raise PermissionError("simulated swap failure")
                return original_replace(src, dst)

            with mock.patch("paperdl.session.os.replace", side_effect=fail_new_profile):
                with self.assertRaises(PermissionError):
                    clone_local_profile(workspace, source, "Profile 1", authorize=True, source_browser_closed=True)
            self.assertEqual((target / "old.txt").read_text(encoding="utf-8"), "old")
            self.assertFalse((workspace.root / "session_seed_audit.json").exists())

    def test_private_cleanup_is_dry_run_then_confirmed_apply(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            artifact = workspace.debug_dir / "sensitive.html"
            artifact.write_text("secret", encoding="utf-8")
            dry = cleanup_private_data(workspace, remove_artifacts=True, remove_profile=False)
            self.assertEqual(dry["mode"], "dry_run")
            self.assertTrue(artifact.exists())
            with self.assertRaises(RuntimeError):
                cleanup_private_data(workspace, True, False, apply=True, confirm=False)
            applied = cleanup_private_data(workspace, True, False, apply=True, confirm=True)
            self.assertEqual(applied["mode"], "applied")
            self.assertFalse(artifact.exists())


if __name__ == "__main__":
    unittest.main()
