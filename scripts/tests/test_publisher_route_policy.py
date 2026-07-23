from __future__ import annotations

import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import paperdl.playwright_batch as batch  # noqa: E402
from paper_download import build_parser  # noqa: E402


class FakeWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = {"policy": {"auto_verification_before_handoff": True, "challenge_auto_attempts": 2}}
        self.events = []

    def update_row(self, _record_key, **changes):
        return {"record_key": "10.1016/example", "record_id": "pd_example", **changes}

    def log_event(self, *args, **kwargs):
        self.events.append((args, kwargs))


class FakePage:
    def __init__(self, url):
        self.url = url

    def is_closed(self):
        return False


class PublisherRoutePolicyTests(unittest.TestCase):
    def test_route_failure_is_private_and_persists_by_publisher(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = FakeWorkspace(Path(raw))
            batch._remember_direct_fetch_failure(
                workspace,
                "Elsevier",
                skip_auto_verification_on_real_challenge=True,
            )
            self.assertTrue(batch._direct_fetch_disabled(workspace, "elsevier"))
            payload = json.loads(
                (Path(raw) / "_private_runtime" / "publisher_route_policy.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertTrue(
                payload["publishers"]["elsevier"][
                    "skip_auto_verification_on_real_challenge"
                ]
            )
            self.assertNotIn("cookie", json.dumps(payload).casefold())

    def test_elsevier_challenge_never_runs_bounded_auto_verification(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = FakeWorkspace(Path(raw))
            probe = {"state": "challenge", "signals": ["robot check"]}
            with mock.patch.object(batch, "attempt_visible_verification") as attempt:
                result = batch._maybe_auto_verify_challenge(
                    workspace,
                    {"publisher": "elsevier", "record_key": "10.1016/example"},
                    object(),
                    probe,
                    "initial",
                )
            self.assertEqual(result, probe)
            attempt.assert_not_called()

    def test_known_elsevier_direct_failure_skips_fetch_and_clicks_visible_pdf(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = FakeWorkspace(Path(raw))
            row = {
                "record_key": "10.1016/example",
                "record_id": "pd_example",
                "publisher": "elsevier",
            }
            decision = {"status": "selected", "selected": {"label": "View PDF"}}
            with ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(batch, "_probe", return_value={"state": "article", "signals": []})
                )
                stack.enter_context(
                    mock.patch.object(batch, "_find_cookie_control", return_value=(None, ""))
                )
                stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_dismiss_sciencedirect_recommendation_modal",
                        return_value=False,
                    )
                )
                select = stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_select_pdf_control",
                        return_value=(object(), decision, []),
                    )
                )
                stack.enter_context(
                    mock.patch.object(batch, "_direct_fetch_disabled", return_value=True)
                )
                fetch = stack.enter_context(
                    mock.patch.object(batch, "_fetch_ranked_pdf_candidate")
                )
                click = stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_click_for_download",
                        return_value=(None, None),
                    )
                )
                result = batch._automate_ordinary_page(workspace, row, object())
            self.assertEqual(result["status"], "page_confirmation_needed")
            fetch.assert_not_called()
            click.assert_called_once()
            select.assert_called_once()

    def test_first_elsevier_direct_failure_is_remembered_then_visible_pdf_is_clicked(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = FakeWorkspace(Path(raw))
            row = {
                "record_key": "10.1016/example",
                "record_id": "pd_example",
                "publisher": "elsevier",
            }
            decision = {"status": "selected", "selected": {"label": "View PDF"}}
            with ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(batch, "_probe", return_value={"state": "article", "signals": []})
                )
                stack.enter_context(
                    mock.patch.object(batch, "_find_cookie_control", return_value=(None, ""))
                )
                stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_dismiss_sciencedirect_recommendation_modal",
                        return_value=False,
                    )
                )
                stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_select_pdf_control",
                        return_value=(object(), decision, []),
                    )
                )
                stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_direct_fetch_disabled",
                        side_effect=(False, True),
                    )
                )
                stack.enter_context(
                    mock.patch.object(batch, "_fetch_ranked_pdf_candidate", return_value=None)
                )
                remember = stack.enter_context(
                    mock.patch.object(batch, "_remember_direct_fetch_failure")
                )
                click = stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_click_for_download",
                        return_value=(None, None),
                    )
                )
                result = batch._automate_ordinary_page(workspace, row, object())
            self.assertEqual(result["status"], "page_confirmation_needed")
            remember.assert_called_once_with(
                workspace,
                "elsevier",
                skip_auto_verification_on_real_challenge=True,
            )
            click.assert_called_once()

    def test_non_elsevier_direct_failure_is_remembered_before_visible_route(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = FakeWorkspace(Path(raw))
            row = {
                "record_key": "10.1002/example",
                "record_id": "pd_example",
                "publisher": "wiley",
            }
            decision = {"status": "selected", "selected": {"label": "PDF"}}
            with ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(batch, "_probe", return_value={"state": "article", "signals": []})
                )
                stack.enter_context(
                    mock.patch.object(batch, "_find_cookie_control", return_value=(None, ""))
                )
                stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_dismiss_sciencedirect_recommendation_modal",
                        return_value=False,
                    )
                )
                stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_select_pdf_control",
                        return_value=(object(), decision, []),
                    )
                )
                fetch = stack.enter_context(
                    mock.patch.object(
                        batch,
                        "_fetch_ranked_pdf_candidate",
                        return_value=None,
                    )
                )
                click = stack.enter_context(
                    mock.patch.object(batch, "_click_for_download", return_value=(None, None))
                )
                result = batch._automate_ordinary_page(workspace, row, object())
            self.assertEqual(result["status"], "page_confirmation_needed")
            self.assertTrue(batch._direct_fetch_disabled(workspace, "wiley"))
            fetch.assert_called_once()
            click.assert_called_once()

    def test_all_real_challenges_are_retained_at_batch_end(self):
        rows = [
            {
                "record_id": "pd_real_challenge",
                "status": "challenge",
                "state_detail": "turnstile",
            },
            {
                "record_id": "pd_old_artificial_state",
                "status": "page_confirmation_needed",
                "state_detail": "publisher_direct_fetch_failed:manual_pdf_interaction_required",
            },
        ]
        self.assertEqual(
            batch._retained_challenge_record_ids(rows),
            {"pd_real_challenge"},
        )

    def test_manual_sciencedirect_pdf_target_uses_exact_current_pii(self):
        article = FakePage(
            "https://www.sciencedirect.com/science/article/pii/S1385894724019235"
        )
        current_pdf = FakePage(
            "https://www.sciencedirect.com/science/article/pii/S1385894724019235/pdfft"
        )
        reference_pdf = FakePage(
            "https://www.sciencedirect.com/science/article/pii/S2590238521005154/pdfft"
        )
        context = type("Context", (), {"pages": [article, reference_pdf, current_pdf]})()
        selected = batch._find_sciencedirect_manual_pdf_page(
            context,
            {"publisher": "elsevier"},
            article,
        )
        self.assertIs(selected, current_pdf)

    def test_manual_sciencedirect_pdf_target_rejects_ambiguous_duplicates(self):
        article = FakePage(
            "https://www.sciencedirect.com/science/article/pii/S1385894724019235"
        )
        first = FakePage(
            "https://www.sciencedirect.com/science/article/pii/S1385894724019235/pdfft"
        )
        second = FakePage(
            "https://pdf.sciencedirectassets.com/S1385894724019235-main.pdf"
        )
        context = type("Context", (), {"pages": [article, first, second]})()
        selected = batch._find_sciencedirect_manual_pdf_page(
            context,
            {"publisher": "elsevier"},
            article,
        )
        self.assertIsNone(selected)

    def test_default_challenge_checkpoints_are_one_ninety_second_round(self):
        parser = build_parser()
        parallel = parser.parse_args(
            ["parallel-challenge-preflight", "--confirm-parallel-challenge-preflight"]
        )
        playwright = parser.parse_args(["playwright-batch", "--confirm-playwright-batch"])
        self.assertEqual((parallel.first_check_seconds, parallel.final_check_seconds), (90, 90))
        self.assertEqual((playwright.first_check_seconds, playwright.final_check_seconds), (90, 90))
        self.assertEqual(batch.DEFAULT_CHALLENGE_CHECKPOINTS, (90,))


if __name__ == "__main__":
    unittest.main()
