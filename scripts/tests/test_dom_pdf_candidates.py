from __future__ import annotations

import sys
import unittest
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.dom_pdf_candidates import (  # noqa: E402
    ARTICLE_PDF,
    FETCH_URL,
    VIEWER_DOWNLOAD,
    merge_candidates,
    normalize_candidate,
    rank_candidates,
    select_candidate,
)


def control(
    text="",
    href="",
    *,
    visible=True,
    enabled=True,
    rect=(100, 200, 260, 244),
    tag="a",
    role="link",
    **extra
):
    value = {
        "text": text,
        "href": href,
        "visible": visible,
        "enabled": enabled,
        "rect": list(rect),
        "tag": tag,
        "role": role,
    }
    value.update(extra)
    return value


class DomPdfCandidateTests(unittest.TestCase):
    def test_challenge_has_zero_candidates_even_with_pdf_control(self):
        candidates = [control("Open PDF", "https://publisher.test/doi/pdf/10.1/x")]
        self.assertEqual(rank_candidates(candidates, "challenge", ARTICLE_PDF), [])
        decision = select_candidate(candidates, "challenge_page", ARTICLE_PDF)
        self.assertEqual(decision["status"], "page_state_blocked")
        self.assertIsNone(decision["selected"])
        self.assertEqual(decision["ranked"], [])

    def test_open_pdf_wins_while_citation_and_si_are_hard_rejected(self):
        candidates = [
            control("Download Citation", "https://publisher.test/citation.pdf"),
            control("Supporting Information PDF", "https://publisher.test/suppl_file/x_si_001.pdf"),
            control("Open PDF", "https://publisher.test/doi/pdf/10.1/x"),
        ]
        decision = select_candidate(candidates, "article", ARTICLE_PDF, publisher="acs")
        self.assertEqual(decision["status"], "selected")
        self.assertEqual(decision["selected"]["label"], "Open PDF")
        rejected = [item for item in decision["ranked"] if not item["eligible"]]
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all(item["reject_reasons"] for item in rejected))

    def test_esi_and_abbreviated_supp_info_are_never_main_article_candidates(self):
        for label in ("ESI PDF", "SI PDF", "Electronic Supplementary Information", "Supp Info PDF"):
            with self.subTest(label=label):
                decision = select_candidate(
                    [control(label, "https://publisher.test/files/support.pdf")],
                    "article",
                    ARTICLE_PDF,
                )
                self.assertEqual(decision["status"], "no_eligible_candidates")
                self.assertIn(
                    "hard_negative:supporting_or_supplementary",
                    decision["ranked"][0]["reject_reasons"],
                )

    def test_oup_supplement_issue_number_is_not_supporting_information(self):
        decision = select_candidate(
            [
                control(
                    "PDF",
                    "https://academic.oup.com/nar/article-pdf/37/suppl_1/D37/16757028/gkn597.pdf",
                )
            ],
            "article",
            ARTICLE_PDF,
            publisher="oup",
        )
        self.assertEqual(decision["status"], "selected")

    def test_hidden_and_disabled_controls_are_not_eligible(self):
        candidates = [
            control("Open PDF", "https://publisher.test/a.pdf", visible=False),
            control("Download PDF", "https://publisher.test/b.pdf", enabled=False),
            control("View PDF", "https://publisher.test/c.pdf", rect=(0, 0, 2, 2)),
        ]
        decision = select_candidate(candidates, "article", ARTICLE_PDF)
        self.assertEqual(decision["status"], "no_eligible_candidates")
        self.assertIsNone(decision["selected"])

    def test_same_url_merges_meta_data_attributes_and_visible_control(self):
        url = "https://publisher.test/doi/pdf/10.1/x#toolbar"
        candidates = [
            {
                "source": "citation_pdf_url",
                "candidate_url": url,
                "type": "application/pdf",
            },
            control(
                "",
                "",
                source="anchor",
                ariaLabel="Open PDF",
                dataDownloadUrl="/doi/pdf/10.1/x",
                page_url="https://publisher.test/article/x",
            ),
        ]
        merged = merge_candidates(candidates)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["merged_count"], 2)
        self.assertEqual(set(merged[0]["sources"]), {"citation_pdf_url", "anchor"})
        self.assertTrue(merged[0]["visible"])
        self.assertIn("Open PDF", merged[0]["label_parts"])

        click_decision = select_candidate(candidates, "article", ARTICLE_PDF)
        self.assertEqual(click_decision["status"], "selected")
        fetch_decision = select_candidate(candidates, "article", FETCH_URL)
        self.assertEqual(fetch_decision["status"], "selected")

    def test_two_different_equal_pdf_controls_are_ambiguous(self):
        candidates = [
            control("Open PDF", "https://publisher.test/doi/pdf/10.1/a"),
            control("Open PDF", "https://publisher.test/doi/pdf/10.1/b", rect=(100, 260, 260, 304)),
        ]
        decision = select_candidate(candidates, "article", ARTICLE_PDF)
        self.assertEqual(decision["status"], "ambiguous")
        self.assertIsNone(decision["selected"])
        self.assertIn("top_score_gap_0", decision["reason"])

    def test_sciencedirect_current_article_pdf_beats_reference_pdf(self):
        page_url = "https://www.sciencedirect.com/science/article/pii/S1385894724019235?via=ihub"
        candidates = [
            control(
                "View PDF",
                "https://www.sciencedirect.com/science/article/pii/S1385894724019235/pdfft"
                "?isDTMRedir=true&download=true",
                page_url=page_url,
            ),
            control(
                "View PDF",
                "https://www.sciencedirect.com/science/article/pii/S2590238521005154/pdfft"
                "?isDTMRedir=true&download=true",
                page_url=page_url,
                rect=(100, 260, 260, 304),
            ),
        ]
        decision = select_candidate(
            candidates,
            "article",
            ARTICLE_PDF,
            publisher="elsevier",
            base_url=page_url,
        )
        self.assertEqual(decision["status"], "selected")
        self.assertIn("S1385894724019235/pdfft", decision["selected"]["url"])
        self.assertIn(
            "sciencedirect_current_article_pii:+80",
            decision["selected"]["score_reasons"],
        )
        reference = next(
            item for item in decision["ranked"] if "S2590238521005154/pdfft" in item["url"]
        )
        self.assertIn("sciencedirect_reference_article_pii:-40", reference["score_reasons"])

    def test_explicit_download_pdf_beats_view_pdf_for_article_download(self):
        candidates = [
            control("View PDF", "https://www.pnas.org/doi/epdf/10.1073/example"),
            control(
                "Download PDF",
                "https://www.pnas.org/doi/pdf/10.1073/example?download=true",
                rect=(100, 260, 260, 304),
            ),
        ]
        decision = select_candidate(candidates, "article", ARTICLE_PDF, publisher="pnas")
        self.assertEqual(decision["status"], "selected")
        self.assertEqual(decision["selected"]["label"], "Download PDF")

    def test_viewer_download_is_state_and_action_specific(self):
        candidates = [
            control("Download", "", tag="button", role="button"),
            control("Downloads", "", rect=(300, 200, 440, 244), tag="button", role="button"),
        ]
        decision = select_candidate(candidates, "pdf_page", VIEWER_DOWNLOAD)
        self.assertEqual(decision["status"], "selected")
        self.assertEqual(decision["selected"]["label"], "Download")
        mismatch = select_candidate(candidates, "article", VIEWER_DOWNLOAD)
        self.assertEqual(mismatch["status"], "action_state_mismatch")

    def test_chinese_pdf_beats_cnki_caj_and_html_reading(self):
        candidates = [
            control(
                "PDF下载",
                "https://kns.cnki.net/kcms/download.aspx?filename=x&dflag=pdf",
            ),
            control(
                "CAJ下载",
                "https://kns.cnki.net/kcms/download.aspx?filename=x&dflag=caj",
                rect=(100, 260, 260, 304),
            ),
            control(
                "HTML阅读",
                "https://kns.cnki.net/kcms/detail/html/x",
                rect=(100, 320, 260, 364),
            ),
        ]
        decision = select_candidate(candidates, "article", ARTICLE_PDF, publisher="cnki")
        self.assertEqual(decision["status"], "selected")
        self.assertEqual(decision["selected"]["label"], "PDF下载")
        rejected_labels = {item["label"] for item in decision["ranked"] if not item["eligible"]}
        self.assertEqual(rejected_labels, {"CAJ下载", "HTML阅读"})

    def test_fetch_url_does_not_require_visibility_enabled_or_bbox(self):
        candidate = {
            "source": "citation_pdf_url",
            "candidate_url": "https://publisher.test/content/pdf/article.pdf",
            "type": "application/pdf",
        }
        decision = select_candidate([candidate], "article", FETCH_URL)
        self.assertEqual(decision["status"], "selected")
        self.assertFalse(decision["selected"]["visible"])
        self.assertFalse(decision["selected"]["bbox_valid"])

    def test_normalize_absorbs_nature_style_fields_and_relative_url(self):
        normalized = normalize_candidate(
            {
                "aria-label": "查看 PDF",
                "title": "PDF 全文",
                "data-download-url": "/content/pdf/a.pdf",
                "content_type": "application/pdf",
                "rel": "alternate",
                "bbox": {"x": 10, "y": 20, "width": 100, "height": 30},
                "visible": "true",
                "enabled": "1",
                "tagName": "A",
            },
            base_url="https://publisher.test/article/a",
        )
        self.assertEqual(normalized["url"], "https://publisher.test/content/pdf/a.pdf")
        self.assertEqual(normalized["bbox"], [10.0, 20.0, 110.0, 50.0])
        self.assertTrue(normalized["bbox_valid"])
        self.assertTrue(normalized["visible"])
        self.assertEqual(normalized["tag"], "a")

    def test_nature_data_track_and_pdf_url_attributes_form_one_candidate(self):
        decision = select_candidate(
            [
                control(
                    "",
                    "",
                    data_track_action="Download PDF",
                    data_pdf_url="/content/pdf/article.pdf",
                    page_url="https://publisher.test/article/a",
                )
            ],
            "article",
            ARTICLE_PDF,
        )
        self.assertEqual(decision["status"], "selected")
        self.assertEqual(decision["selected"]["url"], "https://publisher.test/content/pdf/article.pdf")

    def test_frame_page_url_outranks_main_page_base_for_relative_links(self):
        normalized = normalize_candidate(
            {
                "text": "Open PDF",
                "href": "pdf/article.pdf",
                "page_url": "https://frame.example/dir/",
                "visible": True,
                "enabled": True,
                "rect": [0, 0, 100, 30],
                "tag": "a",
            },
            base_url="https://main.example/article/",
        )
        self.assertEqual(normalized["url"], "https://frame.example/dir/pdf/article.pdf")

    def test_malformed_dom_port_is_bounded_evidence_not_an_exception(self):
        normalized = normalize_candidate(
            {"candidate_url": "https://publisher.test:bad/article.pdf"}
        )
        self.assertEqual(normalized["canonical_url"], "https://publisher.test:bad/article.pdf")


if __name__ == "__main__":
    unittest.main()
