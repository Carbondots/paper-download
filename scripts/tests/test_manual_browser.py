from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.manual_browser import doi_landing_url, import_manual_pdf, manual_inbox, manual_plan, run_manual_browser
from paperdl.workspace import Workspace


def valid_pdf(label: bytes = b"manual") -> bytes:
    return b"%PDF-1.4\n" + label + b"X" * 1400 + b"\n%%EOF\n"


def make_workspace(base: Path, dois=None) -> Workspace:
    rows = [{"DOI": value, "Title": "Paper %s" % index} for index, value in enumerate(dois or ["10.1016/example"], 1)]
    input_path = base / "input.csv"
    with input_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=("DOI", "Title"))
        writer.writeheader()
        writer.writerows(rows)
    workspace = Workspace(base / "workspace")
    workspace.initialize_from_table(input_path)
    return workspace


class ManualBrowserTests(unittest.TestCase):
    def test_plan_uses_only_doi_landing_url(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            row = workspace.update_row(
                row["record_key"],
                article_url="https://publisher.example/article",
                pdf_url="https://publisher.example/file.pdf",
            )
            item = manual_plan(workspace)[0]
            self.assertEqual(item["doi_url"], "https://doi.org/10.1016/example")
            self.assertNotIn("publisher.example", item["doi_url"])
            self.assertEqual(doi_landing_url(row), item["doi_url"])

    def test_dry_run_never_calls_browser_opener(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))

            def forbidden(_url):
                raise AssertionError("dry-run opened a browser")

            result = run_manual_browser(workspace, dry_run=True, opener=forbidden)
            self.assertEqual(result["opened"], 0)
            self.assertEqual(len(result["items"]), 1)

    def test_confirmation_is_required_before_browser_open(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            opened = []
            with self.assertRaises(RuntimeError):
                run_manual_browser(workspace, confirm=False, opener=lambda url: opened.append(url), input_fn=lambda _: "")
            self.assertEqual(opened, [])

    def test_manual_pdf_is_validated_and_imported(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            (manual_inbox(workspace, row) / "download.pdf").write_bytes(valid_pdf())
            opened = []
            result = run_manual_browser(
                workspace,
                confirm=True,
                opener=lambda url: opened.append(url) or True,
                input_fn=lambda _prompt: "",
            )
            updated = workspace.load_manifest()[0]
            self.assertEqual(opened, ["https://doi.org/10.1016/example"])
            self.assertEqual(result["processed"], 1)
            self.assertEqual(updated["status"], "downloaded")
            self.assertEqual(updated["pdf_url"], "")
            self.assertTrue(workspace.target_path(updated).is_file())

    def test_two_rows_open_strictly_one_at_a_time(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw), ["10.1016/first", "10.1002/second"])
            opened = []
            prompts = []

            def opener(url):
                opened.append(url)
                return True

            def prompt(_message):
                prompts.append(len(opened))
                return "s"

            run_manual_browser(workspace, confirm=True, opener=opener, input_fn=prompt)
            self.assertEqual(prompts, [1, 2])
            self.assertEqual(len(opened), 2)

    def test_multiple_or_invalid_pdfs_are_not_guessed(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = make_workspace(Path(raw))
            row = workspace.load_manifest()[0]
            inbox = manual_inbox(workspace, row)
            (inbox / "one.pdf").write_bytes(valid_pdf(b"one"))
            (inbox / "two.pdf").write_bytes(valid_pdf(b"two"))
            updated = import_manual_pdf(workspace, row)
            self.assertEqual(updated["status"], "page_confirmation_needed")
            self.assertEqual(updated["state_detail"], "manual_invalid_or_multiple_pdfs")
            self.assertFalse(workspace.target_path(updated).exists())


if __name__ == "__main__":
    unittest.main()
