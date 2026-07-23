from __future__ import annotations

import base64
import csv
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import paperdl.playwright_batch as module  # noqa: E402
from paperdl.dom_pdf_candidates import normalize_candidate  # noqa: E402
from paperdl.playwright_batch import (  # noqa: E402
    PlaywrightBatchError,
    _assert_no_live_retained_session,
    _automate_page_safely,
    _build_retained_page_map,
    _browser_context_id_for_page,
    _browser_memory_pdf_limit,
    _click_for_download,
    _click_chromium_pdf_viewer_download,
    _chromium_viewer_state_is_unedited,
    _collect_pdf_candidates,
    _fetch_url_pdf_in_page,
    _fetch_url_pdf,
    _find_cookie_control,
    _handle_popup_page,
    _import_download,
    _locator_for_selected,
    _maybe_auto_verify_challenge,
    _persist_resumed_session,
    _persistent_probe_status,
    _probe,
    _resume_retained_pages_in_context,
    _select_pdf_control,
    _sciencedirect_current_pii,
    _save_chromium_pdf_viewer_memory,
    _save_pdf_viewer,
    _set_browser_download_behavior,
    _start_trusted_doi_navigation,
    _is_direct_pdf_viewer_url,
    _download_completed_without_cancel,
    _owned_download_start_guid,
    _wait_for_stable_guid_download,
    _result_requires_retained_page,
)
from paperdl.util import atomic_write_json, read_json  # noqa: E402
from paperdl.workspace import Workspace  # noqa: E402


def valid_pdf() -> bytes:
    return b"%PDF-1.4\n" + b"X" * 1600 + b"\n%%EOF\n"


def doi_workspace(root: Path) -> Workspace:
    source = root / "input.csv"
    with source.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("DOI", "Title"))
        writer.writeheader()
        writer.writerow({"DOI": "10.1038/example", "Title": "Example"})
    workspace = Workspace(root / "workspace")
    workspace.initialize_from_table(source)
    return workspace


class FakeControl:
    def __init__(self, text: str, href: str = "", context_text: str = ""):
        self.text = text
        self.href = href
        self.context_text = context_text

    def is_visible(self):
        return True

    def is_enabled(self):
        return True

    def bounding_box(self):
        return {"x": 10, "y": 10, "width": 120, "height": 30}

    def inner_text(self, timeout=0):
        return self.text

    def get_attribute(self, name):
        return {"href": self.href}.get(name, "")

    def evaluate(self, expression):
        if "parentElement" in expression and "cookie|privacy" in expression:
            return self.context_text
        return "a"

    def element_handle(self, timeout=0):
        return self


class FakeHandle(FakeControl):
    def inner_text(self):
        return self.text


class FakeCollection:
    def __init__(self, items):
        self.items = list(items)

    def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]

    def filter(self, **_kwargs):
        return self


class FakeBody:
    def __init__(self, text):
        self.text = text

    def inner_text(self, timeout=0):
        return self.text


class FakeFrame:
    def __init__(self, url, body, controls=(), title="", challenge_selectors=None, frame_visible=True):
        self.url = url
        self.body = body
        self.controls = list(controls)
        self.frame_title = title
        self.challenge_selectors = dict(challenge_selectors or {})
        self.frame_visible = frame_visible

    def title(self):
        return self.frame_title

    def frame_element(self):
        return SimpleNamespace(is_visible=lambda: self.frame_visible)

    def locator(self, selector):
        if selector == "body":
            return FakeBody(self.body)
        if selector == "iframe,frame":
            return FakeCollection([])
        if selector in {value for _, value in module.NATURE_CHALLENGE_SELECTORS}:
            return FakeCollection(self.challenge_selectors.get(selector, ()))
        return FakeCollection(self.controls)


class TargetedPdfFrame(FakeFrame):
    def __init__(self, url, body, controls=(), pdf_controls=()):
        super().__init__(url, body, controls=controls)
        self.pdf_controls = list(pdf_controls)

    def locator(self, selector):
        if selector.startswith("a[href*='/article-pdf/']"):
            return FakeCollection(self.pdf_controls)
        return super().locator(selector)


class FakeProbePage:
    def __init__(self, frames, main_body="Abstract Results References"):
        self.url = "https://publisher.test/article"
        self.frames = frames
        self.main_frame = frames[0]
        self.main_body = main_body

    def locator(self, selector):
        if selector == "body":
            return FakeBody(self.main_body)
        raise AssertionError(selector)

    def title(self):
        return "Article"

    def evaluate(self, expression):
        if "document.contentType" in expression:
            return "text/html"
        return False


class PlaywrightSafetyTests(unittest.TestCase):
    def test_daily_limit_is_persistent_and_retains_exact_page(self):
        self.assertEqual(_persistent_probe_status("daily_limit"), "daily_limit")
        self.assertEqual(_persistent_probe_status("not_found"), "not_found")
        self.assertEqual(
            _persistent_probe_status("unknown"),
            "page_confirmation_needed",
        )
        self.assertTrue(_result_requires_retained_page({"status": "daily_limit"}))

    def test_batch_launch_uses_nonblocking_trusted_doi_navigation(self):
        session = mock.Mock()
        session.send.return_value = {"frameId": "frame"}
        context = mock.Mock()
        context.new_cdp_session.return_value = session
        page = object()

        self.assertTrue(
            _start_trusted_doi_navigation(
                context,
                page,
                "10.1016/example",
            )
        )
        session.send.assert_called_once_with(
            "Page.navigate",
            {"url": "https://doi.org/10.1016/example"},
        )
        session.detach.assert_called_once_with()

        implementation = inspect.getsource(module._run_playwright_batch_impl)
        launch = implementation[
            implementation.index("pages = []") : implementation.index("checks = []")
        ]
        self.assertIn("_sleep_open_stagger()", launch)
        self.assertIn("_start_trusted_doi_navigation", launch)
        self.assertNotIn("page.goto(", launch)

    def test_nonblocking_doi_navigation_fails_closed_and_detaches(self):
        page = object()
        context = mock.Mock()
        session = mock.Mock()
        context.new_cdp_session.return_value = session

        self.assertFalse(_start_trusted_doi_navigation(context, page, ""))
        self.assertFalse(
            _start_trusted_doi_navigation(context, page, "10.1016/bad\nvalue")
        )
        context.new_cdp_session.assert_not_called()

        session.send.return_value = {"errorText": "navigation refused"}
        self.assertFalse(
            _start_trusted_doi_navigation(context, page, "10.1016/example")
        )
        session.detach.assert_called_once_with()

        session.reset_mock()
        session.send.side_effect = RuntimeError("cdp failed")
        self.assertFalse(
            _start_trusted_doi_navigation(context, page, "10.1016/example")
        )
        session.detach.assert_called_once_with()

        session.reset_mock()
        session.send.side_effect = None
        session.send.return_value = {"frameId": "frame"}
        session.detach.side_effect = RuntimeError("already detached")
        self.assertTrue(
            _start_trusted_doi_navigation(context, page, "10.1016/example")
        )

    def test_viewer_memory_save_is_unedited_bounded_and_validated(self):
        source = inspect.getsource(_save_chromium_pdf_viewer_memory)
        self.assertIn("pluginController_.save('ANNOTATION')", source)
        self.assertIn("viewer.hasEdits_", source)
        self.assertIn("viewer?.hasSavedEdits_", source)
        self.assertIn("viewer?.hasUnsavedEdits_", source)
        self.assertIn("viewer.hasCommittedInk2Edits_", source)
        self.assertIn("viewer.hasSearchifyText_", source)
        self.assertIn("TextBoxState?.INACTIVE", source)
        self.assertIn("_browser_memory_pdf_limit", source)
        self.assertIn("chunk_size = 256 * 1024", source)
        self.assertIn("base64.b64decode", source)
        self.assertIn("validate=True", source)
        self.assertLess(source.index("is_pdf_file"), source.index("import_visible_pdf"))

        wrapper = inspect.getsource(_save_pdf_viewer)
        self.assertLess(
            wrapper.index("_save_chromium_pdf_viewer_memory"),
            wrapper.index("Browser.downloadWillBegin"),
        )
        self.assertNotIn("Control+S", wrapper)
        self.assertNotIn("keyboard.press", wrapper)

    def test_viewer_unedited_contract_fails_closed(self):
        valid = {
            "controllerReady": True,
            "canSerializeDocument": True,
            "hasEdits": False,
            "hasUnsavedEdits": False,
            "hasCommittedInk2Edits": False,
            "hasSearchifyText": False,
            "hadPassword": False,
            "pdfInk2Enabled": True,
            "textboxState": 0,
            "inactiveTextboxState": 0,
        }
        self.assertTrue(_chromium_viewer_state_is_unedited(valid))
        for key in tuple(valid):
            if key == "hasUnsavedEdits":
                continue
            missing = dict(valid)
            missing.pop(key)
            self.assertFalse(
                _chromium_viewer_state_is_unedited(missing),
                key,
            )
        for key in (
            "hasEdits",
            "hasUnsavedEdits",
            "hasCommittedInk2Edits",
            "hasSearchifyText",
            "hadPassword",
        ):
            edited = dict(valid)
            edited[key] = True
            self.assertFalse(_chromium_viewer_state_is_unedited(edited), key)
        current_saved = dict(valid)
        current_saved.pop("hasUnsavedEdits")
        current_saved["hasSavedEdits"] = False
        self.assertTrue(_chromium_viewer_state_is_unedited(current_saved))
        current_saved["hasSavedEdits"] = True
        self.assertFalse(_chromium_viewer_state_is_unedited(current_saved))
        unknown_saved_state = dict(valid)
        unknown_saved_state.pop("hasUnsavedEdits")
        self.assertFalse(
            _chromium_viewer_state_is_unedited(unknown_saved_state)
        )
        both_saved_states = dict(valid)
        both_saved_states["hasSavedEdits"] = False
        self.assertTrue(_chromium_viewer_state_is_unedited(both_saved_states))
        both_saved_states["hasSavedEdits"] = True
        self.assertFalse(_chromium_viewer_state_is_unedited(both_saved_states))
        edited_textbox = dict(valid)
        edited_textbox["textboxState"] = 2
        self.assertFalse(_chromium_viewer_state_is_unedited(edited_textbox))

    def test_viewer_memory_limit_uses_tighter_configured_ceiling(self):
        workspace = SimpleNamespace(
            config={
                "download": {
                    "max_browser_memory_pdf_bytes": 32 * 1024 * 1024,
                    "max_pdf_bytes": 150 * 1024 * 1024,
                }
            }
        )
        self.assertEqual(_browser_memory_pdf_limit(workspace), 32 * 1024 * 1024)
        workspace.config["download"]["max_pdf_bytes"] = 16 * 1024 * 1024
        self.assertEqual(_browser_memory_pdf_limit(workspace), 16 * 1024 * 1024)

    def test_direct_pdf_viewer_url_accepts_signed_pdf_path(self):
        self.assertTrue(
            _is_direct_pdf_viewer_url(
                "https://pdf.sciencedirectassets.com/path/main.pdf?X-Amz-Signature=redacted"
            )
        )

    def test_sciencedirect_pdf_route_uses_last_article_pii(self):
        self.assertEqual(
            _sciencedirect_current_pii(
                "https://pdf.sciencedirectassets.com/issue/"
                "1-s2.0-S1386142525X0010X/"
                "1-s2.0-S1386142525005657/main.pdf?signature=redacted"
            ),
            "s1386142525005657",
        )
        self.assertEqual(
            _sciencedirect_current_pii(
                "https://pdf.sciencedirectassets.com/main.pdf?next=/pii/S9999999999"
            ),
            "",
        )

    def test_trusted_sciencedirect_pii_rejects_hostile_or_conflicting_routes(self):
        self.assertEqual(
            module._trusted_sciencedirect_pii(
                {"article_url": "https://evil.test/pii/S123", "source_url": ""}
            ),
            "",
        )
        self.assertEqual(
            module._trusted_sciencedirect_pii(
                {
                    "article_url": "https://www.sciencedirect.com/science/article/pii/S123",
                    "source_url": "https://linkinghub.elsevier.com/retrieve/pii/S456",
                }
            ),
            "",
        )
        self.assertEqual(
            module._trusted_sciencedirect_pii(
                {
                    "article_url": "https://www.sciencedirect.com/science/article/pii/S123",
                    "source_url": "https://linkinghub.elsevier.com/retrieve/pii/S123",
                }
            ),
            "s123",
        )

    def test_chromium_pdf_viewer_download_requires_unique_owned_oopif(self):
        class RootSession:
            def __init__(self, duplicate=False):
                self.handler = None
                self.duplicate = duplicate
                self.detached = False

            def send(self, method, params=None):
                if method == "Target.getTargets":
                    targets = [
                        {
                            "targetId": "page-target",
                            "type": "page",
                            "browserContextId": "context-one",
                            "url": "https://publisher.test/main.pdf",
                        },
                        {
                            "targetId": "viewer-one",
                            "type": "iframe",
                            "browserContextId": "context-one",
                            "url": module._CHROMIUM_PDF_VIEWER_PREFIX + "index.html",
                        },
                    ]
                    if self.duplicate:
                        targets.append(
                            {
                                "targetId": "viewer-two",
                                "type": "iframe",
                                "browserContextId": "context-one",
                                "url": module._CHROMIUM_PDF_VIEWER_PREFIX + "index.html",
                            }
                        )
                    return {"targetInfos": targets}
                if method == "Target.attachToTarget":
                    return {"sessionId": "attached-one"}
                if method == "Target.sendMessageToTarget":
                    payload = json.loads(params["message"])
                    if payload["method"] == "Runtime.evaluate":
                        value = {
                            "sourceMatches": True,
                            "saveRects": [
                                {"x": 10, "y": 20, "w": 32, "h": 32}
                            ],
                            "viewport": {"width": 1280, "height": 720},
                        }
                    else:
                        value = True
                    self.handler(
                        {
                            "sessionId": "attached-one",
                            "message": json.dumps(
                                {
                                    "id": payload["id"],
                                    "result": {"result": {"value": value}},
                                }
                            ),
                        }
                    )
                    return {}
                return {}

            def on(self, _event, handler):
                self.handler = handler

            def remove_listener(self, _event, _handler):
                self.handler = None

            def detach(self):
                self.detached = True

        class Browser:
            def __init__(self, duplicate=False):
                self.root = RootSession(duplicate=duplicate)

            def new_browser_cdp_session(self):
                return self.root

        context = SimpleNamespace(pages=[])
        page = SimpleNamespace(
            context=context,
            url="https://pdf.sciencedirectassets.com/1-s2.0-S123456789/main.pdf",
            evaluate=lambda _expression: {"width": 1280, "height": 720},
            bring_to_front=lambda: None,
            mouse=SimpleNamespace(
                move=mock.Mock(),
                down=mock.Mock(),
                up=mock.Mock(),
            ),
            wait_for_timeout=lambda _ms: None,
        )
        context.pages = [page]
        row = {
            "article_url": "https://www.sciencedirect.com/science/article/pii/S123456789",
            "source_url": "",
        }
        with mock.patch.object(module, "_page_target_id", return_value="page-target"):
            self.assertTrue(_click_chromium_pdf_viewer_download(Browser(), page, row))
            self.assertFalse(
                _click_chromium_pdf_viewer_download(
                    Browser(duplicate=True), page, row
                )
            )
            self.assertFalse(
                _click_chromium_pdf_viewer_download(
                    Browser(), page, {"article_url": "", "source_url": ""}
                )
            )
            self.assertFalse(
                _click_chromium_pdf_viewer_download(
                    Browser(),
                    page,
                    {
                        "article_url": "https://www.sciencedirect.com/science/article/pii/S987654321",
                        "source_url": "",
                    },
                )
            )
            duplicate_page = SimpleNamespace(url=page.url)
            context.pages.append(duplicate_page)
            self.assertFalse(
                _click_chromium_pdf_viewer_download(Browser(), page, row)
            )

    def test_download_start_is_bound_to_owned_frame_and_route(self):
        events = [
            {
                "frameId": "other-frame",
                "guid": "other-guid",
                "url": "https://pdf.sciencedirectassets.com/1-s2.0-S999/main.pdf",
            },
            {
                "frameId": "viewer-frame",
                "guid": "owned-guid",
                "url": "https://pdf.sciencedirectassets.com/1-s2.0-S123/main.pdf",
            },
        ]
        self.assertEqual(
            _owned_download_start_guid(events, {"viewer-frame"}, "s123"),
            "owned-guid",
        )
        self.assertEqual(
            _owned_download_start_guid(events, {"viewer-frame"}, "s999"),
            "",
        )
        self.assertEqual(
            _owned_download_start_guid(
                events + [{**events[1], "guid": "second-owned-guid"}],
                {"viewer-frame"},
                "s123",
            ),
            "",
        )
        self.assertFalse(
            _download_completed_without_cancel(
                [
                    {"guid": "owned-guid", "state": "completed"},
                    {"guid": "owned-guid", "state": "canceled"},
                ],
                "owned-guid",
            )
        )

    def test_download_behavior_resolves_the_page_browser_context(self):
        root = mock.Mock()
        root.send.return_value = {
            "targetInfos": [
                {
                    "targetId": "owned-page",
                    "browserContextId": "owned-context",
                }
            ]
        }
        page = SimpleNamespace(context=object())
        with mock.patch.object(module, "_page_target_id", return_value="owned-page"):
            self.assertEqual(
                _browser_context_id_for_page(root, page),
                "owned-context",
            )

    def test_download_behavior_falls_back_when_default_context_id_is_rejected(self):
        root = mock.Mock()
        root.send.side_effect = [
            RuntimeError("Failed to find browser context"),
            {},
        ]
        applied = _set_browser_download_behavior(
            root,
            {
                "behavior": "allow",
                "downloadPath": "C:/safe/downloads",
                "eventsEnabled": True,
            },
            "reported-default-context",
            allow_default_context_fallback=True,
        )
        self.assertEqual(applied, "")
        self.assertEqual(root.send.call_count, 2)
        self.assertIn(
            "browserContextId",
            root.send.call_args_list[0].args[1],
        )
        self.assertNotIn(
            "browserContextId",
            root.send.call_args_list[1].args[1],
        )
        self.assertFalse(
            _is_direct_pdf_viewer_url(
                "https://www.sciencedirect.com/science/article/pii/S0123456789"
            )
        )

    def test_download_behavior_does_not_mask_unrelated_or_reset_errors(self):
        root = mock.Mock()
        root.send.side_effect = RuntimeError("permission denied")
        with self.assertRaisesRegex(RuntimeError, "permission denied"):
            _set_browser_download_behavior(
                root,
                {"behavior": "allow"},
                "context-one",
                allow_default_context_fallback=True,
            )
        self.assertEqual(root.send.call_count, 1)

        root.reset_mock()
        root.send.side_effect = RuntimeError("Failed to find browser context")
        with self.assertRaisesRegex(RuntimeError, "Failed to find browser context"):
            _set_browser_download_behavior(
                root,
                {"behavior": "default"},
                "context-one",
            )
        self.assertEqual(root.send.call_count, 1)

    def test_guid_download_requires_exact_single_stable_file(self):
        with tempfile.TemporaryDirectory() as raw:
            download_dir = Path(raw)
            expected = download_dir / "owned-guid"
            expected.write_bytes(valid_pdf())
            page = SimpleNamespace(wait_for_timeout=lambda _ms: None)
            self.assertEqual(
                _wait_for_stable_guid_download(
                    download_dir,
                    "owned-guid",
                    page,
                    timeout_seconds=0.1,
                ),
                expected,
            )
            (download_dir / "other-guid").write_bytes(valid_pdf())
            self.assertIsNone(
                _wait_for_stable_guid_download(
                    download_dir,
                    "owned-guid",
                    page,
                    timeout_seconds=0.01,
                )
            )

    def test_default_challenge_checkpoint_reprobes_once_at_90_seconds(self):
        default = inspect.signature(module._run_playwright_batch_impl).parameters[
            "checkpoints_seconds"
        ].default
        self.assertEqual(default, (90,))
        self.assertEqual(module.DEFAULT_CHALLENGE_CHECKPOINTS, (90,))

    def test_probe_first_precedes_slow_initial_automation(self):
        implementation = inspect.getsource(module._run_playwright_batch_impl)
        initial = implementation[
            implementation.index("initial_rows = []") : implementation.index(
                "checks.append({\"seconds_after_launch\": 0"
            )
        ]
        self.assertLess(
            initial.index("for item, row, page in pages:"),
            initial.index("for item, row, page, probe in initial_pending:"),
        )
        first_loop = initial[: initial.index("for item, row, page, probe in initial_pending:")]
        self.assertNotIn("_automate_page_safely", first_loop)

    def test_live_edge_cookie_context_requires_the_confirmed_browser_pid(self):
        context = object()
        browser = SimpleNamespace(contexts=[context])
        connect = mock.Mock(return_value=browser)
        runtime = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=connect))
        live = {"cdp_endpoint": "http://127.0.0.1:9222", "browser_pid": 321}
        with mock.patch.object(module, "_cdp_browser_pid", return_value=321):
            returned_browser, returned_context = module._connect_live_edge_cookie_context(
                runtime,
                live,
            )
        self.assertIs(returned_browser, browser)
        self.assertIs(returned_context, context)
        connect.assert_called_once_with("http://127.0.0.1:9222")
        with mock.patch.object(module, "_cdp_browser_pid", return_value=999):
            with self.assertRaises(PlaywrightBatchError):
                module._connect_live_edge_cookie_context(runtime, live)

    def test_live_edge_release_never_closes_or_terminates_the_source_browser(self):
        browser = mock.Mock()
        process = mock.Mock()
        with mock.patch.object(module, "_stop_spawned_process") as stop:
            module._release_source_edge(browser, process, keep_source_open=True)
        browser.close.assert_not_called()
        stop.assert_not_called()

    def test_probe_gives_visible_child_frame_nature_challenge_priority(self):
        selector = dict(module.NATURE_CHALLENGE_SELECTORS)["cloudflare_turnstile"]
        challenge_control = FakeControl("")
        frames = [
            FakeFrame("https://publisher.test/article.pdf", "Abstract DOI PDF viewer page 1 of"),
            FakeFrame(
                "https://publisher.test/challenge-frame",
                "",
                challenge_selectors={selector: [challenge_control]},
            ),
        ]
        probe = _probe(FakeProbePage(frames, main_body="Abstract DOI PDF viewer page 1 of"))
        self.assertEqual(probe["state"], "challenge")
        self.assertIn("child_frame_challenge", probe["signals"])
        self.assertIn("dom:cloudflare_turnstile", probe["nature_dom_signals"])
        self.assertEqual(probe["child_nature_dom_signal_count"], 1)

    def test_probe_ignores_hidden_nature_challenge_marker(self):
        selector = dict(module.NATURE_CHALLENGE_SELECTORS)["recaptcha"]
        hidden = FakeControl("")
        hidden.is_visible = mock.Mock(return_value=False)
        frames = [
            FakeFrame(
                "https://publisher.test/article",
                "",
                challenge_selectors={selector: [hidden]},
            )
        ]
        probe = _probe(FakeProbePage(frames, main_body="Abstract DOI Authors View PDF"))
        self.assertEqual(probe["state"], "article")
        self.assertEqual(probe["nature_dom_signals"], [])

    def test_probe_ignores_hidden_child_challenge_shell(self):
        frames = [
            FakeFrame("https://publisher.test/article", "Abstract DOI Authors View PDF"),
            FakeFrame(
                "https://publisher.test/background-check",
                "Checking your browser",
                frame_visible=False,
            ),
        ]
        probe = _probe(FakeProbePage(frames, main_body="Abstract DOI Authors View PDF"))
        self.assertEqual(probe["state"], "article")
        self.assertEqual(probe["frame_challenge_count"], 0)

    def test_challenge_probe_never_clicks_drags_or_dispatches_verification_control(self):
        selector = dict(module.NATURE_CHALLENGE_SELECTORS)["geetest_slider"]
        challenge_control = FakeControl("")
        challenge_control.click = mock.Mock()
        challenge_control.drag_to = mock.Mock()
        challenge_control.dispatch_event = mock.Mock()
        page = FakeProbePage(
            [
                FakeFrame(
                    "https://publisher.test/article",
                    "",
                    challenge_selectors={selector: [challenge_control]},
                )
            ],
            main_body="Abstract DOI Authors View PDF",
        )
        workspace = mock.Mock()
        workspace.update_row.return_value = {"status": "challenge"}
        row = {"record_key": "doi:10.1038/example", "publisher": "springer-like"}
        result = module._automate_ordinary_page(workspace, row, page)
        self.assertEqual(result["status"], "challenge")
        challenge_control.click.assert_not_called()
        challenge_control.drag_to.assert_not_called()
        challenge_control.dispatch_event.assert_not_called()

    def test_challenge_handoff_attempts_bounded_auto_verification_first(self):
        workspace = mock.Mock()
        workspace.config = {
            "policy": {
                "manual_challenge_only": False,
                "auto_verification_before_handoff": True,
                "challenge_auto_attempts": 2,
            }
        }
        row = {"record_key": "10.1038/example", "record_id": "pd_example", "publisher": "springer-like"}
        challenge = {"state": "challenge", "signals": ["dom:cloudflare_turnstile"]}
        article = {"state": "article", "signals": ["article_metadata"]}
        page = object()
        with mock.patch.object(
            module,
            "attempt_visible_verification",
            return_value={"attempted": True, "passed": True, "probe": article, "methods": ["checkbox:verify"]},
        ) as attempt, mock.patch.object(module, "_save_page_probe") as save_probe:
            result = _maybe_auto_verify_challenge(workspace, row, page, challenge, "initial")
        attempt.assert_called_once()
        save_probe.assert_called_once_with(workspace, row, "initial_auto_verification", page, article)
        workspace.log_event.assert_called_once()
        workspace.update_row.assert_not_called()
        self.assertEqual(result["state"], "article")

    def test_probe_scans_later_challenge_frame_after_control_budget_is_full(self):
        controls = [FakeControl("Menu %s" % index) for index in range(80)]
        frames = [
            FakeFrame("https://publisher.test/article", "", controls),
            FakeFrame("https://publisher.test/navigation", "", controls),
            FakeFrame("https://challenge.test/frame", "Verify you are human to continue"),
        ]
        probe = _probe(FakeProbePage(frames, main_body="Abstract Results References " * 20000))
        self.assertEqual(len(probe["visible_controls"]), 160)
        self.assertIn("https://challenge.test/frame", probe["frame_urls"])
        self.assertEqual(probe["state"], "challenge")

    def test_exact_pdf_route_is_collected_before_generic_control_budget(self):
        menus = [FakeControl("Menu %s" % index) for index in range(180)]
        pdf = FakeControl("PDF", "/nar/article-pdf/49/10/e60/article.pdf")
        frame = TargetedPdfFrame(
            "https://academic.oup.com/nar/article/49/10/e60/example",
            "Abstract DOI Authors",
            controls=menus,
            pdf_controls=[pdf],
        )
        page = FakeProbePage([frame])
        page.url = frame.url
        candidates, locators = _collect_pdf_candidates(page)
        exact = [candidate for candidate in candidates if candidate.get("href") == pdf.href]
        self.assertEqual(len(exact), 1)
        self.assertIn(exact[0]["candidate_id"], locators)

    def test_resume_reprobes_the_same_retained_cdp_target(self):
        retained_page = SimpleNamespace(
            url="https://publisher.test/article",
            is_closed=lambda: False,
        )
        context = SimpleNamespace(pages=[retained_page], new_page=mock.Mock())
        browser = SimpleNamespace(contexts=[context])
        runtime = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=mock.Mock(return_value=browser))
        )
        manager = mock.MagicMock()
        manager.__enter__.return_value = runtime
        sync_api = ModuleType("playwright.sync_api")
        sync_api.sync_playwright = mock.Mock(return_value=manager)
        playwright_package = ModuleType("playwright")
        playwright_package.sync_api = sync_api
        session = {
            "schema_version": 1,
            "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
            "session_retained": True,
            "requires_user": True,
            "chromium_cdp_endpoint": "http://127.0.0.1:9222",
            "chromium_pid": 123,
            "pages": [
                {"record_id": "pd_example", "page_index": 0, "target_id": "target-example"}
            ],
        }
        row = {
            "record_id": "pd_example",
            "record_key": "doi:10.1038/example",
            "doi": "10.1038/example",
            "publisher": "springer-like",
        }
        workspace = mock.Mock()
        workspace.root = Path(tempfile.gettempdir()) / "paperdl-resume-test"
        workspace.selected_rows.return_value = [row]
        workspace.load_manifest.return_value = [
            {**row, "status": "downloaded"}
        ]
        ordinary = {"state": "article", "sub_state": "", "signals": []}
        with mock.patch.dict(
            sys.modules,
            {"playwright": playwright_package, "playwright.sync_api": sync_api},
        ), mock.patch.object(module, "read_json", return_value=session), mock.patch.object(
            module, "_cdp_browser_pid", return_value=123
        ), mock.patch.object(
            module, "_page_target_id", return_value="target-example"
        ), mock.patch.object(
            module, "_probe", return_value=ordinary
        ) as probe, mock.patch.object(
            module, "_save_page_probe"
        ), mock.patch.object(
            module, "_automate_page_safely", return_value={"status": "downloaded"}
        ) as automate, mock.patch.object(
            module, "_persist_resumed_session"
        ):
            result = module.resume_playwright_batch(workspace, confirm_user_verified=True)
        probe.assert_called_once_with(retained_page)
        automate.assert_called_once_with(workspace, row, retained_page)
        context.new_page.assert_not_called()
        self.assertFalse(result["session_retained"])

    def test_retained_refresh_injects_scoped_cookies_into_owned_chromium(self):
        retained_page = SimpleNamespace(
            url="https://link.springer.com/article/10.1038/example",
            is_closed=lambda: False,
            reload=mock.Mock(),
        )
        add_cookies = mock.Mock()
        retained_context = SimpleNamespace(pages=[retained_page], add_cookies=add_cookies)
        retained_browser = SimpleNamespace(contexts=[retained_context])
        source_context = SimpleNamespace(
            cookies=mock.Mock(return_value=[{"domain": ".springer.com", "name": "session", "value": "secret"}])
        )
        source_browser = object()
        runtime = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=mock.Mock(return_value=retained_browser))
        )
        manager = mock.MagicMock()
        manager.__enter__.return_value = runtime
        sync_api = ModuleType("playwright.sync_api")
        sync_api.sync_playwright = mock.Mock(return_value=manager)
        playwright_package = ModuleType("playwright")
        playwright_package.sync_api = sync_api
        session = {
            "schema_version": 1,
            "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
            "session_retained": True,
            "requires_user": True,
            "chromium_cdp_endpoint": "http://127.0.0.1:9222",
            "chromium_pid": 123,
            "pages": [{"record_id": "pd_example", "page_index": 0, "target_id": "target-example"}],
        }
        row = {
            "record_id": "pd_example",
            "record_key": "10.1038/example",
            "doi": "10.1038/example",
            "publisher": "springer-like",
            "article_url": "https://link.springer.com/article/10.1038/example",
            "status": "login",
        }
        workspace = mock.Mock()
        workspace.root = Path(tempfile.gettempdir()) / "paperdl-refresh-test"
        workspace.load_manifest.side_effect = [
            [row],
            [{**row, "status": "page_confirmation_needed"}],
        ]
        ordinary = {"state": "article", "sub_state": "", "signals": ["abstract"]}
        live_edge = {"session_id": "edge-session", "browser_pid": 456}
        written = {}

        def capture_payload(_path, payload):
            written.update(payload)

        with mock.patch.dict(
            sys.modules,
            {"playwright": playwright_package, "playwright.sync_api": sync_api},
        ), mock.patch.object(module, "read_json", return_value=session), mock.patch.object(
            module, "validate_live_edge_session", return_value=live_edge
        ), mock.patch.object(
            module, "validate_login_confirmation"
        ) as validate_confirmation, mock.patch.object(
            module,
            "_connect_live_edge_cookie_context",
            return_value=(source_browser, source_context),
        ), mock.patch.object(
            module, "_cdp_browser_pid", return_value=123
        ), mock.patch.object(
            module, "_page_target_id", return_value="target-example"
        ), mock.patch.object(
            module, "_probe", return_value=ordinary
        ), mock.patch.object(
            module, "_save_page_probe"
        ), mock.patch.object(
            module,
            "_automate_page_safely",
            return_value={"record_id": "pd_example", "status": "page_confirmation_needed"},
        ) as automate, mock.patch.object(
            module, "_build_retained_page_map",
            return_value=[{"record_id": "pd_example", "page_index": 0, "target_id": "target-example"}],
        ), mock.patch.object(
            module, "atomic_write_json", side_effect=capture_payload
        ), mock.patch.object(
            module, "_release_source_edge"
        ) as release:
            result = module.refresh_retained_playwright_session(
                workspace,
                authorize_session_transfer=True,
            )

        validate_confirmation.assert_called_once_with(
            workspace,
            ["springer-like"],
            "Default",
            live_session=live_edge,
        )
        source_context.cookies.assert_called_once()
        add_cookies.assert_called_once()
        retained_page.reload.assert_called_once_with(wait_until="commit", timeout=30000)
        automate.assert_called_once_with(workspace, row, retained_page)
        release.assert_called_once_with(source_browser, None, keep_source_open=True)
        self.assertEqual(result["source_edge_pid"], 456)
        self.assertEqual(result["edge_cookies_refreshed"], 1)
        self.assertTrue(result["requires_user"])
        self.assertEqual(written["pages"][0]["target_id"], "target-example")

    def test_retained_refresh_probes_all_pages_before_limit_blocks_pdf_actions(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = Workspace(Path(raw) / "workspace")
            workspace.initialize_from_rows(
                [
                    {"DOI": "10.1016/first", "Title": "First"},
                    {"DOI": "10.1016/limit", "Title": "Limit"},
                ]
            )
            rows = workspace.load_manifest()
            for row in rows:
                workspace.update_row(row["record_key"], status="login")
            rows = workspace.load_manifest()

            pages = [
                SimpleNamespace(
                    target_id="target-%s" % index,
                    url="https://www.sciencedirect.com/science/article/pii/%s"
                    % index,
                    is_closed=lambda: False,
                    reload=mock.Mock(),
                )
                for index in range(2)
            ]
            retained_context = SimpleNamespace(
                pages=pages,
                add_cookies=mock.Mock(),
            )
            retained_browser = SimpleNamespace(contexts=[retained_context])
            source_context = SimpleNamespace(cookies=mock.Mock(return_value=[]))
            source_browser = object()
            runtime = SimpleNamespace(
                chromium=SimpleNamespace(
                    connect_over_cdp=mock.Mock(return_value=retained_browser)
                )
            )
            manager = mock.MagicMock()
            manager.__enter__.return_value = runtime
            sync_api = ModuleType("playwright.sync_api")
            sync_api.sync_playwright = mock.Mock(return_value=manager)
            playwright_package = ModuleType("playwright")
            playwright_package.sync_api = sync_api
            session = {
                "schema_version": 1,
                "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
                "session_retained": True,
                "requires_user": True,
                "chromium_cdp_endpoint": "http://127.0.0.1:9222",
                "chromium_pid": 123,
                "pages": [
                    {
                        "record_id": row["record_id"],
                        "page_index": index,
                        "target_id": pages[index].target_id,
                    }
                    for index, row in enumerate(rows)
                ],
            }
            probes = [
                {"state": "article", "sub_state": "", "signals": ["abstract"]},
                {
                    "state": "daily_limit",
                    "sub_state": "",
                    "signals": ["daily bulk download limit"],
                },
            ]
            live_edge = {"session_id": "edge-session", "browser_pid": 456}

            with mock.patch.dict(
                sys.modules,
                {"playwright": playwright_package, "playwright.sync_api": sync_api},
            ), mock.patch.object(
                module, "read_json", return_value=session
            ), mock.patch.object(
                module, "validate_live_edge_session", return_value=live_edge
            ), mock.patch.object(
                module, "validate_login_confirmation"
            ), mock.patch.object(
                module,
                "_connect_live_edge_cookie_context",
                return_value=(source_browser, source_context),
            ), mock.patch.object(
                module, "_cdp_browser_pid", return_value=123
            ), mock.patch.object(
                module,
                "_page_target_id",
                side_effect=lambda _context, page: page.target_id,
            ), mock.patch.object(
                module, "_probe", side_effect=probes
            ) as probe, mock.patch.object(
                module, "_save_page_probe"
            ), mock.patch.object(
                module, "_automate_page_safely"
            ) as automate, mock.patch.object(
                module, "_release_source_edge"
            ):
                result = module.refresh_retained_playwright_session(
                    workspace,
                    authorize_session_transfer=True,
                )

            self.assertEqual(probe.call_count, 2)
            automate.assert_not_called()
            self.assertTrue(result["publisher_limit_reached"])
            self.assertTrue(result["pause_required"])
            self.assertFalse(result["requires_user"])
            self.assertEqual(
                {row["status"] for row in workspace.load_manifest()},
                {"daily_limit"},
            )

    def test_new_popup_is_returned_only_when_owned_by_the_clicked_page(self):
        class Popup:
            def __init__(self, owner):
                self.owner = owner
                self.closed = False

            def opener(self):
                return self.owner

            def close(self):
                self.closed = True

        class Pending:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                raise RuntimeError("no download event")

        class Page:
            def __init__(self):
                self.context = SimpleNamespace(pages=[self])

            def expect_download(self, timeout=0):
                return Pending()

            def wait_for_timeout(self, timeout):
                return None

        page = Page()
        popup = Popup(page)
        locator = SimpleNamespace(click=lambda timeout=0: page.context.pages.append(popup))
        download, selected_popup = _click_for_download(page, locator, timeout_ms=1)
        self.assertIsNone(download)
        self.assertIs(selected_popup, popup)

    def test_event_popup_returns_without_waiting_for_full_download_timeout(self):
        class Popup:
            def __init__(self, owner):
                self.owner = owner

            def opener(self):
                return self.owner

        class Page:
            def __init__(self):
                self.context = SimpleNamespace(pages=[self])
                self.listeners = {}
                self.waits = []

            def on(self, name, handler):
                self.listeners[name] = handler

            def remove_listener(self, name, handler):
                if self.listeners.get(name) is handler:
                    self.listeners.pop(name)

            def wait_for_timeout(self, timeout):
                self.waits.append(timeout)

        page = Page()
        popup = Popup(page)
        locator = SimpleNamespace(click=lambda timeout=0: page.listeners["popup"](popup))
        download, selected_popup = _click_for_download(page, locator, timeout_ms=8000)
        self.assertIsNone(download)
        self.assertIs(selected_popup, popup)
        self.assertEqual(page.waits, [100])

    def test_external_popup_is_rejected_before_classification_or_automation(self):
        class Popup:
            url = "https://bank.example/private"

            def __init__(self):
                self.closed = False

            def wait_for_load_state(self, state, timeout=0):
                return None

            def close(self):
                self.closed = True

        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            popup = Popup()
            tracked = SimpleNamespace(url="https://publisher.test/article")
            with mock.patch.object(module, "validate_candidate_url", side_effect=ValueError("outside")), mock.patch.object(
                module, "_probe"
            ) as probe, mock.patch.object(module, "_automate_ordinary_page") as automate:
                result = _handle_popup_page(workspace, row, tracked, popup, 0)
            self.assertTrue(popup.closed)
            self.assertEqual(result["status"], "page_confirmation_needed")
            self.assertEqual(result["state_detail"], "playwright_popup_url_rejected")
            probe.assert_not_called()
            automate.assert_not_called()

    def test_cookie_picker_rejects_chinese_negative_controls(self):
        page = SimpleNamespace(
            frames=[
                FakeFrame(
                    "https://publisher.test/article",
                    "",
                    [
                        FakeControl("不同意"),
                        FakeControl("拒绝"),
                        FakeControl("仅必要"),
                        FakeControl("管理 Cookie"),
                        FakeControl("同意并继续", context_text="Cookie 隐私设置 同意并继续"),
                    ],
                )
            ]
        )
        locator, label = _find_cookie_control(page)
        self.assertIsNotNone(locator)
        self.assertEqual(label, "同意并继续")

    def test_cookie_picker_rechecks_the_pinned_element_before_click(self):
        class SwappingControl(FakeControl):
            def element_handle(self, timeout=0):
                return FakeHandle("不同意")

        page = SimpleNamespace(
            frames=[FakeFrame("https://publisher.test/article", "", [SwappingControl("同意", context_text="Cookie consent")])]
        )
        locator, label = _find_cookie_control(page)
        self.assertIsNone(locator)
        self.assertEqual(label, "")

    def test_cookie_picker_requires_cookie_context_for_generic_agreement(self):
        terms_page = SimpleNamespace(
            frames=[
                FakeFrame(
                    "https://publisher.test/article",
                    "",
                    [FakeControl("I agree", context_text="License terms and purchase authorization")],
                )
            ]
        )
        locator, label = _find_cookie_control(terms_page)
        self.assertIsNone(locator)
        self.assertEqual(label, "")

        cookie_page = SimpleNamespace(
            frames=[
                FakeFrame(
                    "https://publisher.test/article",
                    "",
                    [FakeControl("I agree", context_text="Cookie consent and privacy choices")],
                )
            ]
        )
        locator, label = _find_cookie_control(cookie_page)
        self.assertIsNotNone(locator)
        self.assertEqual(label, "i agree")

    def test_retained_page_map_omits_closed_success_tab(self):
        success = SimpleNamespace(is_closed=lambda: True)
        blocked = SimpleNamespace(is_closed=lambda: False, target_id="target-blocked")
        context = SimpleNamespace(pages=[blocked], new_page=mock.Mock())
        rows = [
            ({"record_id": "pd_success", "doi": "10.1000/success"}, success),
            ({"record_id": "pd_blocked", "doi": "10.1000/blocked"}, blocked),
        ]
        with mock.patch.object(module, "_page_target_id", side_effect=lambda _context, page: page.target_id):
            page_map = _build_retained_page_map(context, rows, {"pd_blocked"})
        self.assertEqual(
            page_map,
            [{"record_id": "pd_blocked", "page_index": 0, "target_id": "target-blocked"}],
        )
        context.new_page.assert_not_called()

    def test_retained_page_map_rebuilds_all_closed_targets_by_doi(self):
        context = SimpleNamespace(pages=[])
        created = []

        def new_page():
            page = SimpleNamespace(
                is_closed=lambda: False,
                target_id="target-%s" % (len(created) + 1),
                goto=mock.Mock(),
            )
            created.append(page)
            context.pages.append(page)
            return page

        context.new_page = new_page
        rows = [
            ({"record_id": "pd_one", "doi": "10.1000/one"}, SimpleNamespace(is_closed=lambda: True)),
            ({"record_id": "pd_two", "doi": "10.1000/two"}, SimpleNamespace(is_closed=lambda: True)),
        ]
        with mock.patch.object(module, "_page_target_id", side_effect=lambda _context, page: page.target_id):
            page_map = _build_retained_page_map(context, rows, {"pd_one", "pd_two"})
        self.assertEqual([item["record_id"] for item in page_map], ["pd_one", "pd_two"])
        self.assertEqual([item["target_id"] for item in page_map], ["target-1", "target-2"])
        created[0].goto.assert_called_once_with("https://doi.org/10.1000/one", wait_until="commit", timeout=30000)
        created[1].goto.assert_called_once_with("https://doi.org/10.1000/two", wait_until="commit", timeout=30000)

    def test_unresolved_popup_is_retained_when_opener_closes(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            tracked = SimpleNamespace(
                url="https://www.nature.com/articles/example",
                is_closed=lambda: True,
            )
            popup = SimpleNamespace(
                url="https://www.nature.com/articles/example.pdf",
                wait_for_load_state=lambda state, timeout=0: None,
                is_closed=lambda: False,
                target_id="target-popup",
            )
            popup.closed = False
            popup.close = lambda: setattr(popup, "closed", True)
            popup.context = SimpleNamespace(pages=[popup])
            challenge = {"state": "challenge", "sub_state": "full_page_verification_shell", "signals": ["checking your browser"]}
            with mock.patch.object(module, "validate_candidate_url"), mock.patch.object(
                module, "_probe", return_value=challenge
            ), mock.patch.object(module, "_save_page_probe"), mock.patch.object(
                module, "_page_target_id", return_value="target-popup"
            ):
                result = _handle_popup_page(workspace, row, tracked, popup, 0)
            self.assertEqual(result["status"], "challenge")
            self.assertEqual(result[module._RETAINED_TARGET_FIELD], "target-popup")
            self.assertFalse(popup.closed)

    def test_unresolved_popup_replaces_live_opener_without_navigating_it(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            tracked_closed = {"value": False}
            tracked = SimpleNamespace(
                url="https://www.nature.com/articles/example",
                is_closed=lambda: tracked_closed["value"],
                close=lambda: tracked_closed.__setitem__("value", True),
                goto=mock.Mock(),
            )
            popup = SimpleNamespace(
                url="https://www.nature.com/articles/example.pdf",
                wait_for_load_state=lambda state, timeout=0: None,
                is_closed=lambda: False,
                close=mock.Mock(),
            )
            popup.context = SimpleNamespace(pages=[popup])
            challenge = {"state": "challenge", "sub_state": "full_page_verification_shell", "signals": ["checking your browser"]}
            with mock.patch.object(module, "validate_candidate_url"), mock.patch.object(
                module, "_probe", return_value=challenge
            ), mock.patch.object(module, "_save_page_probe"), mock.patch.object(
                module, "_page_target_id", return_value="target-popup"
            ):
                result = _handle_popup_page(workspace, row, tracked, popup, 0)
            self.assertTrue(tracked_closed["value"])
            tracked.goto.assert_not_called()
            popup.close.assert_not_called()
            self.assertEqual(result[module._RETAINED_TARGET_FIELD], "target-popup")

    def test_retained_reprobe_adopts_unresolved_popup_before_indexing_closed_opener(self):
        opener_closed = {"value": False}
        opener = SimpleNamespace(is_closed=lambda: opener_closed["value"])
        popup = SimpleNamespace(is_closed=lambda: False)
        context = SimpleNamespace(pages=[opener])
        row = {
            "record_id": "pd_example",
            "record_key": "10.1038/example",
            "doi": "10.1038/example",
            "publisher": "springer-like",
        }
        workspace = mock.Mock()
        workspace.selected_rows.return_value = [row]
        ordinary = {"state": "article", "sub_state": "", "signals": []}

        def automate(_workspace, _row, _page):
            opener_closed["value"] = True
            context.pages = [popup]
            return {
                "status": "page_confirmation_needed",
                module._RETAINED_TARGET_FIELD: "target-popup",
            }

        def target_id(_context, page):
            return "target-popup" if page is popup else "target-opener"

        with mock.patch.object(module, "_probe", return_value=ordinary), mock.patch.object(
            module, "_save_page_probe"
        ), mock.patch.object(
            module, "_maybe_auto_verify_challenge", return_value=ordinary
        ), mock.patch.object(
            module, "_automate_page_safely", side_effect=automate
        ), mock.patch.object(
            module, "_page_target_id", side_effect=target_id
        ):
            remaining, entries, results = _resume_retained_pages_in_context(
                workspace,
                context,
                [{"record_id": "pd_example", "target_id": "target-opener", "page_index": 0}],
                human_challenge_review=False,
            )

        self.assertEqual(
            remaining,
            [{"record_id": "pd_example", "target_id": "target-popup", "page_index": 0}],
        )
        self.assertEqual(entries, [{"record_id": "pd_example", "state": "page_confirmation_needed"}])
        self.assertEqual(results, [{"status": "page_confirmation_needed"}])

    def test_retained_reprobe_processes_pdf_before_article(self):
        article = SimpleNamespace(is_closed=lambda: False)
        pdf = SimpleNamespace(is_closed=lambda: False)
        context = SimpleNamespace(pages=[article, pdf])
        rows = {
            "pd_article": {
                "record_id": "pd_article",
                "record_key": "10.1038/article",
                "doi": "10.1038/article",
                "publisher": "springer-like",
            },
            "pd_pdf": {
                "record_id": "pd_pdf",
                "record_key": "10.1038/pdf",
                "doi": "10.1038/pdf",
                "publisher": "springer-like",
            },
        }
        workspace = mock.Mock()
        workspace.selected_rows.side_effect = lambda statuses, ids: [rows[ids[0]]]
        seen = []

        def target_id(_context, page):
            return "target-pdf" if page is pdf else "target-article"

        def probe(page):
            state = "pdf" if page is pdf else "article"
            return {"state": state, "sub_state": "", "signals": []}

        def automate(_workspace, row, _page):
            seen.append(row["record_id"])
            return {"status": "downloaded"}

        with mock.patch.object(module, "_probe", side_effect=probe), mock.patch.object(
            module, "_save_page_probe"
        ), mock.patch.object(
            module, "_maybe_auto_verify_challenge", side_effect=lambda _w, _r, _p, value, _s: value
        ), mock.patch.object(
            module, "_automate_page_safely", side_effect=automate
        ), mock.patch.object(
            module, "_page_target_id", side_effect=target_id
        ):
            remaining, entries, results = _resume_retained_pages_in_context(
                workspace,
                context,
                [
                    {"record_id": "pd_article", "target_id": "target-article", "page_index": 0},
                    {"record_id": "pd_pdf", "target_id": "target-pdf", "page_index": 1},
                ],
                human_challenge_review=False,
            )

        self.assertEqual(seen, ["pd_pdf", "pd_article"])
        self.assertEqual(remaining, [])
        self.assertEqual(entries, [])
        self.assertEqual(results, [{"status": "downloaded"}, {"status": "downloaded"}])

    def test_selected_pdf_control_is_pinned_and_fingerprint_rechecked(self):
        raw = {
            "candidate_id": "control-1",
            "source": "nature_dom_control",
            "page_url": "https://publisher.test/article",
            "text": "Open PDF",
            "href": "/article.pdf",
            "tag": "a",
            "visible": True,
            "enabled": True,
            "bbox": {"x": 10, "y": 10, "width": 120, "height": 30},
        }
        selected = normalize_candidate(raw)
        handle = FakeHandle("Open PDF", "/article.pdf")
        locator = SimpleNamespace(element_handle=lambda timeout=0: handle)
        pinned = _locator_for_selected(selected, [raw], {"control-1": locator}, raw["page_url"])
        self.assertIs(pinned, handle)
        handle.href = "/different.pdf"
        self.assertIsNone(
            _locator_for_selected(selected, [raw], {"control-1": locator}, raw["page_url"])
        )
        handle.href = "/article.pdf"
        handle.text = "Supporting Information PDF"
        self.assertIsNone(
            _locator_for_selected(selected, [raw], {"control-1": locator}, raw["page_url"])
        )

    def test_pdf_click_candidate_outside_public_publisher_allowlist_is_rejected(self):
        raw = {
            "candidate_id": "control-1",
            "source": "nature_dom_control",
            "page_url": "https://publisher.test/article",
            "text": "Open PDF",
            "href": "file:///private/article.pdf",
            "tag": "a",
            "visible": True,
            "enabled": True,
            "bbox": {"x": 10, "y": 10, "width": 120, "height": 30},
        }
        selected = normalize_candidate(raw)
        decision = {"status": "selected", "selected": selected}
        page = SimpleNamespace(url="https://publisher.test/article")
        with mock.patch.object(module, "_collect_pdf_candidates", return_value=([raw], {"control-1": object()})), mock.patch.object(
            module, "select_candidate", return_value=decision
        ), mock.patch.object(module, "validate_candidate_url", side_effect=ValueError("unsafe")):
            locator, resolved, _ = _select_pdf_control(
                page,
                {"state": "article", "url": page.url},
                "article_pdf",
                "generic",
            )
        self.assertIsNone(locator)
        self.assertEqual(resolved["status"], "candidate_url_rejected")

    def test_invalid_download_isolated_to_one_manifest_row(self):
        class BadDownload:
            suggested_filename = "publisher.pdf"

            def save_as(self, path):
                target = Path(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"<html>not a pdf</html>")

        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            result = _import_download(workspace, row["record_id"], BadDownload())
            self.assertEqual(result["status"], "page_confirmation_needed")
            self.assertIn("failed_pdf_validation", result["state_detail"])

    def test_page_automation_exception_does_not_abort_other_channels(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            with mock.patch.object(module, "_automate_ordinary_page", side_effect=RuntimeError("bad page")):
                result = _automate_page_safely(workspace, row, object())
            self.assertEqual(result["status"], "page_confirmation_needed")
            self.assertEqual(result["state_detail"], "playwright_page_automation_failed:RuntimeError")

    def test_page_automation_closes_downloaded_page(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]

            class Page:
                def __init__(self):
                    self.closed = False

                def is_closed(self):
                    return self.closed

                def close(self):
                    self.closed = True

            page = Page()
            with mock.patch.object(module, "_automate_ordinary_page", return_value={"status": "downloaded"}):
                result = _automate_page_safely(workspace, row, page)
            self.assertEqual(result["status"], "downloaded")
            self.assertTrue(page.closed)

    def test_page_automation_retains_manual_review_page(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]

            class Page:
                def __init__(self):
                    self.closed = False

                def is_closed(self):
                    return self.closed

                def close(self):
                    self.closed = True

            page = Page()
            with mock.patch.object(
                module,
                "_automate_ordinary_page",
                return_value={"status": "page_confirmation_needed"},
            ):
                result = _automate_page_safely(workspace, row, page)
            self.assertEqual(result["status"], "page_confirmation_needed")
            self.assertFalse(page.closed)

    def test_nature_in_page_fetch_transfers_authenticated_bytes_in_chunks(self):
        data = valid_pdf()

        class Page:
            url = "https://publisher.test/article"

            def __init__(self):
                self.initializer = ""

            def evaluate(self, expression, argument=None):
                if "async ({url, maxBytes" in expression:
                    self.initializer = expression
                    return {"ok": True, "status": 200, "size": len(data), "head": list(data[:8])}
                if "const source = window[variable]" in expression:
                    chunk = data[argument["start"] : argument["end"]]
                    return base64.b64encode(chunk).decode("ascii")
                return None

        with tempfile.TemporaryDirectory() as raw:
            workspace = doi_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            page = Page()
            with mock.patch.object(module, "validate_candidate_url", return_value="https://publisher.test/a.pdf"):
                result = _fetch_url_pdf_in_page(
                    workspace,
                    row,
                    page,
                    "https://publisher.test/a.pdf",
                    "test",
                )
            self.assertEqual(result["status"], "downloaded")
            self.assertIn('credentials: "include"', page.initializer)
            self.assertIn('redirect: "error"', page.initializer)

    def test_in_page_too_large_result_never_triggers_a_second_request(self):
        class Page:
            url = "https://publisher.test/article"
            context = SimpleNamespace(cookies=lambda _urls: [])

            def evaluate(self, expression, argument=None):
                if "async ({url, maxBytes" in expression:
                    return {"ok": False, "failure": "too_large", "status": 200}
                return None

        workspace = SimpleNamespace(
            root=Path(tempfile.gettempdir()),
            config={"download": {"max_browser_memory_pdf_bytes": 1024}, "browser": {"navigation_timeout_ms": 1000}},
        )
        with mock.patch.object(module, "validate_candidate_url", return_value="https://publisher.test/a.pdf"), mock.patch(
            "requests.Session"
        ) as session:
            result = _fetch_url_pdf(
                workspace,
                {"record_id": "pd_example"},
                Page(),
                "https://publisher.test/a.pdf",
                "test",
            )
        self.assertIsNone(result)
        session.assert_not_called()

    def test_streaming_fallback_aborts_chunked_response_at_byte_ceiling(self):
        class Response:
            status_code = 200
            headers = {}

            def iter_content(self, chunk_size=0):
                yield b"%PDF-1.4\n" + b"X" * 2000

            def close(self):
                return None

        class Page:
            url = "https://publisher.test/article"
            context = SimpleNamespace(cookies=lambda _urls: [])

            def evaluate(self, expression, argument=None):
                if "async ({url, maxBytes" in expression:
                    return {"ok": False, "failure": "page_fetch_unavailable"}
                return None

        session = mock.Mock()
        session.headers = {}
        session.cookies = mock.Mock()
        session.get.return_value = Response()
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = SimpleNamespace(
                root=root,
                config={"download": {"max_browser_memory_pdf_bytes": 1024}, "browser": {"navigation_timeout_ms": 1000}},
            )
            with mock.patch.object(module, "validate_candidate_url", return_value="https://publisher.test/a.pdf"), mock.patch(
                "requests.Session", return_value=session
            ):
                result = _fetch_url_pdf(
                    workspace,
                    {"record_id": "pd_example"},
                    Page(),
                    "https://publisher.test/a.pdf",
                    "test",
                )
            self.assertIsNone(result)
            self.assertEqual(list(root.rglob("*.pdf")), [])

    def test_live_retained_session_cannot_be_overwritten(self):
        with tempfile.TemporaryDirectory() as raw:
            session_path = Path(raw) / "playwright_batch_session.json"
            atomic_write_json(session_path, {"session_retained": True, "chromium_pid": 123})
            with mock.patch.object(module, "_pid_is_running", return_value=True):
                with self.assertRaises(PlaywrightBatchError):
                    _assert_no_live_retained_session(session_path)
            with mock.patch.object(module, "_pid_is_running", return_value=False):
                _assert_no_live_retained_session(session_path)

    def test_resume_session_file_is_cleared_only_after_browser_exit(self):
        with tempfile.TemporaryDirectory() as raw:
            session_path = Path(raw) / "playwright_batch_session.json"
            original = {"session_retained": True, "chromium_cdp_endpoint": "http://127.0.0.1:9222"}
            completed = {"session_retained": False, "chromium_cdp_endpoint": ""}
            atomic_write_json(session_path, original)
            with mock.patch.object(
                module,
                "_close_connected_cdp_browser",
                side_effect=PlaywrightBatchError("still alive"),
            ):
                with self.assertRaises(PlaywrightBatchError):
                    _persist_resumed_session(session_path, completed, object(), 123)
            self.assertEqual(read_json(session_path, {}), original)
            with mock.patch.object(module, "_close_connected_cdp_browser") as close:
                _persist_resumed_session(session_path, completed, object(), 123)
            close.assert_called_once()
            self.assertEqual(read_json(session_path, {}), completed)


if __name__ == "__main__":
    unittest.main()
