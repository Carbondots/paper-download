from __future__ import annotations

import sys
import unittest
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.intake import ROW_FIELDS, resolve_intake_rows


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses=(), error=None):
        self.responses = list(responses)
        self.error = error
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
        if self.error is not None:
            raise self.error
        if not self.responses:
            raise AssertionError("unexpected metadata request")
        return self.responses.pop(0)


def crossref_payload(items):
    return {"message": {"items": items}}


class IntakeResolutionTests(unittest.TestCase):
    def test_exact_title_uses_strict_normalized_unique_match(self):
        session = FakeSession(
            [
                FakeResponse(
                    crossref_payload(
                        [
                            {
                                "DOI": "10.1000/EXACT",
                                "title": ["  Exact\u00a0Title  "],
                                "container-title": ["Journal One"],
                                "URL": "https://doi.org/10.1000/exact",
                            },
                            {"DOI": "10.1000/fuzzy", "title": ["Exact Title Extended"]},
                        ]
                    )
                )
            ]
        )

        result = resolve_intake_rows(titles=["exact title"], session=session)

        self.assertEqual(len(result["rows"]), 1)
        row = result["rows"][0]
        self.assertEqual(tuple(row), ROW_FIELDS)
        self.assertEqual(row["DOI"], "10.1000/exact")
        self.assertEqual(row["Input Kind"], "title")
        self.assertEqual(row["Query"], "exact title")
        self.assertEqual(result["rejected"], [])
        self.assertEqual(session.calls[0]["params"], {"query.title": "exact title", "rows": 5})

    def test_exact_title_rejects_distinct_exact_doi_matches_as_ambiguous(self):
        session = FakeSession(
            [
                FakeResponse(
                    crossref_payload(
                        [
                            {"DOI": "10.1000/one", "title": ["Shared Title"]},
                            {"DOI": "10.1000/two", "title": ["shared title"]},
                        ]
                    )
                )
            ]
        )

        result = resolve_intake_rows(titles=["Shared Title"], session=session)

        self.assertEqual(result["rows"], [])
        self.assertEqual(result["rejected"][0]["reason"], "title_exact_match_ambiguous")

    def test_topic_count_is_bounded_and_limits_results(self):
        for value in (0, 101, True, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    resolve_intake_rows(topic_count=value)

        session = FakeSession(
            [
                FakeResponse(
                    crossref_payload(
                        [
                            {"DOI": "10.1000/a", "title": ["A"]},
                            {"DOI": "10.1000/b", "title": ["B"]},
                            {"DOI": "10.1000/c", "title": ["C"]},
                        ]
                    )
                )
            ]
        )
        result = resolve_intake_rows(topics=["rice resistance"], topic_count=2, session=session)
        self.assertEqual([row["DOI"] for row in result["rows"]], ["10.1000/a", "10.1000/b"])
        self.assertEqual(
            session.calls[0]["params"],
            {"query.bibliographic": "rice resistance", "rows": 2},
        )

    def test_deduplicates_dois_across_input_and_resolved_requests(self):
        session = FakeSession(
            [
                FakeResponse(
                    crossref_payload(
                        [{"DOI": "10.1000/SAME", "title": ["Same Paper"]}]
                    )
                )
            ]
        )

        result = resolve_intake_rows(
            dois=["doi:10.1000/same", "https://doi.org/10.1000/SAME"],
            titles=["Same Paper"],
            session=session,
        )

        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0]["DOI"], "10.1000/same")
        self.assertEqual(len(result["request_links"]), 3)
        self.assertEqual([link["duplicate"] for link in result["request_links"]], [False, True, True])

    def test_direct_pdf_url_rows_are_explicit_and_deduplicated(self):
        result = resolve_intake_rows(
            pdf_urls=[
                "HTTPS://Example.org/paper.pdf#page=1",
                "https://example.org/paper.pdf",
                "https://example.org/signed.pdf?token=secret",
                "ftp://example.org/not-allowed.pdf",
            ]
        )

        self.assertEqual(len(result["rows"]), 1)
        row = result["rows"][0]
        self.assertEqual(row["Input Kind"], "pdf_url")
        self.assertEqual(row["Direct PDF URL"], "https://example.org/paper.pdf")
        self.assertEqual(row["DOI"], "")
        self.assertEqual(len(result["request_links"]), 2)
        self.assertTrue(result["request_links"][1]["duplicate"])
        self.assertEqual(
            [item["reason"] for item in result["rejected"]],
            ["missing_or_invalid_pdf_url", "missing_or_invalid_pdf_url"],
        )
        self.assertNotIn("secret", str(result["rejected"]).lower())

    def test_metadata_network_failures_are_rejected_per_request(self):
        session = FakeSession(error=OSError("offline"))

        result = resolve_intake_rows(
            titles=["Unavailable Title"],
            topics=["unavailable topic"],
            session=session,
        )

        self.assertEqual(result["rows"], [])
        self.assertEqual(
            [item["reason"] for item in result["rejected"]],
            ["metadata_lookup_failed", "metadata_lookup_failed"],
        )
        self.assertEqual([item["detail"] for item in result["rejected"]], ["OSError", "OSError"])
        self.assertEqual(len(session.calls), 2)


if __name__ == "__main__":
    unittest.main()
