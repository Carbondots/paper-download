from __future__ import annotations

import sys
import unittest
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.nature_page_signals import (  # noqa: E402
    NATURE_CHALLENGE_SELECTORS,
    detect_nature_page_state,
)
from paperdl.publishers import classify_page  # noqa: E402


class NaturePageSignalTests(unittest.TestCase):
    def test_selector_inventory_covers_nature_challenge_families(self):
        names = {name for name, _selector in NATURE_CHALLENGE_SELECTORS}
        self.assertTrue(
            {
                "recaptcha",
                "hcaptcha",
                "cloudflare_turnstile",
                "geetest_slider",
                "yidun_slider",
                "aliyun_slider",
                "dingxiang_slider",
                "generic_slider",
            }.issubset(names)
        )

    def test_dom_signals_classify_without_any_interaction(self):
        for signal in (
            "selector:recaptcha",
            "selector:hcaptcha",
            "selector:cloudflare_turnstile",
            "selector:geetest_slider",
            "selector:yidun_slider",
            "selector:aliyun_slider",
            "selector:dingxiang_slider",
        ):
            with self.subTest(signal=signal):
                result = classify_page(
                    "https://publisher.example/article",
                    "Article",
                    "Abstract Authors DOI Full text",
                    dom_signals=[signal],
                )
                self.assertEqual(result["state"], "challenge")
                self.assertEqual(result["detector"], "nature_detection_only")

    def test_generic_slider_dom_marker_needs_verification_context(self):
        article = classify_page(
            "https://onlinelibrary.wiley.com/doi/epdf/10.1002/example",
            "Article title",
            "Abstract Authors DOI Cite",
            dom_signals=["selector:generic_slider"],
        )
        self.assertEqual(article["state"], "article")
        challenge = classify_page(
            "https://publisher.example/article",
            "Verification",
            "Please drag the slider to continue",
            dom_signals=["selector:generic_slider"],
        )
        self.assertEqual(challenge["state"], "challenge")

    def test_provider_frame_urls_are_challenge_evidence(self):
        cases = (
            "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/h/g/turnstile/if/ov2",
            "https://www.google.com/recaptcha/api2/anchor",
            "https://newassets.hcaptcha.com/captcha/v1/checkbox",
            "https://gcaptcha4.geetest.com/captcha/v4/load",
            "https://cstaticdun.126.net/2.27.2/core.js",
            "https://cf.aliyun.com/nocaptcha/initialize.json",
            "https://captcha.dingxiang-inc.com/api/captcha/init",
        )
        for frame_url in cases:
            with self.subTest(frame_url=frame_url):
                result = classify_page(
                    "https://publisher.example/article",
                    "Article",
                    "Abstract Authors DOI Full text",
                    frame_urls=[frame_url],
                )
                self.assertEqual(result["state"], "challenge")

    def test_cloudflare_robot_and_slider_text_are_detected(self):
        cases = (
            ("Just a moment", "Checking your browser before accessing this content", "full_page_verification_shell"),
            ("Are you a robot?", "Unusual traffic from your computer network", "interactive_verification_gate"),
            ("Verification", "Please drag the slider to complete the puzzle", "interactive_verification_gate"),
            ("Verify", "Please complete the CAPTCHA", "interactive_verification_gate"),
        )
        for title, body, sub_state in cases:
            with self.subTest(title=title):
                result = classify_page("https://publisher.example/article", title, body)
                self.assertEqual(result["state"], "challenge")
                self.assertEqual(result["sub_state"], sub_state)

    def test_sciencedirect_robot_check_keeps_specific_sub_state(self):
        result = classify_page(
            "https://www.sciencedirect.com/science/article/pii/example",
            "Are you a robot?",
            "Verify you are human",
        )
        self.assertEqual(result["state"], "challenge")
        self.assertEqual(result["sub_state"], "sciencedirect_robot_check")

    def test_challenge_precedes_pdf_and_pdf_precedes_login(self):
        challenge = classify_page(
            "https://publisher.example/file.pdf",
            "Verify you are human",
            "<html>CAPTCHA challenge</html>",
            "application/pdf",
        )
        self.assertEqual(challenge["state"], "challenge")
        pdf = classify_page(
            "https://login.university.example/authserver/login",
            "PDF Viewer",
            "PDF viewer Page 1 of 10 Zoom in Zoom out Download file",
        )
        self.assertEqual(pdf["state"], "pdf")

        viewer = classify_page(
            "https://cdn.example/article.pdf",
            "",
            "",
            "application/pdf",
        )
        self.assertEqual(viewer["state"], "pdf")
        self.assertEqual(viewer["sub_state"], "pdf_document")

    def test_institutional_urls_use_host_and_path_not_query(self):
        for url in (
            "https://ds.carsi.edu.cn/wayf",
            "https://login.university.example/authserver/login?service=x",
            "https://identity.university.example/idp/profile/SAML2/Redirect/SSO",
            "https://publisher.example/shibboleth",
            "https://cas.university.example/login",
        ):
            with self.subTest(url=url):
                self.assertEqual(classify_page(url, "Login", "Authentication required")["state"], "login")
        query_only = classify_page(
            "https://publisher.example/article?next=/authserver/login&sso=1",
            "Article",
            "Authors DOI Abstract Full text View PDF",
        )
        self.assertEqual(query_only["state"], "article")

    def test_access_denied_is_explicit_and_outranks_login(self):
        result = classify_page(
            "https://login.university.example/authserver/login",
            "Access Denied",
            "403 Forbidden. You do not have permission to access this resource.",
        )
        self.assertEqual(result["state"], "access_denied")
        self.assertEqual(result["sub_state"], "publisher_or_institution_denied")

    def test_cnki_login_and_permission_signals_are_preserved(self):
        login = classify_page(
            "https://kns.cnki.net/kns8s/defaultresult/index",
            "机构登录",
            "统一身份认证 账号登录 扫码登录",
        )
        self.assertEqual(login["state"], "login")
        denied = classify_page(
            "https://kns.cnki.net/kcms/detail/detail.aspx",
            "权限不足",
            "本机构未订购，暂无下载权限",
        )
        self.assertEqual(denied["state"], "access_denied")

    def test_article_discussion_and_naked_url_words_do_not_false_positive(self):
        articles = (
            (
                "https://journal.example/article?challenge=captcha&next=/sso/login",
                "CAPTCHA and Cloudflare usability study",
                "Article Authors DOI Abstract This paper compares CAPTCHA, reCAPTCHA, hCaptcha, Turnstile, and Cloudflare. View PDF Full text.",
            ),
            (
                "https://journal.example/article",
                "Forbidden traffic patterns",
                "Article Authors DOI Abstract We discuss forbidden states and unusual traffic in a dataset. View PDF Full text.",
            ),
            (
                "https://journal.example/article",
                "Verification systems",
                "Article Authors DOI Abstract We compare security verification, human verification, and slider verification systems. View PDF Full text.",
            ),
        )
        for url, title, body in articles:
            with self.subTest(title=title):
                self.assertEqual(classify_page(url, title, body)["state"], "article")

    def test_broad_verify_selector_requires_context(self):
        for signal in (
            "selector:generic_verify_container",
            "selector:generic_slider_container",
        ):
            with self.subTest(signal=signal):
                article = classify_page(
                    "https://publisher.example/article",
                    "Article",
                    "Authors DOI Abstract Full text View PDF",
                    dom_signals=[signal],
                )
                self.assertEqual(article["state"], "article")
        challenge = classify_page(
            "https://publisher.example/article",
            "Security verification",
            "Complete the CAPTCHA",
            dom_signals=["selector:generic_verify_container"],
        )
        self.assertEqual(challenge["state"], "challenge")

    def test_complete_article_is_not_overridden_by_header_institutional_access(self):
        result = classify_page(
            "https://www.sciencedirect.com/science/article/pii/example",
            "Complete ScienceDirect article",
            "Authors DOI Abstract Full text",
            visible_controls=[
                "Shanghai University Institutional Access",
                "View PDF",
                "Cite",
            ],
        )
        self.assertEqual(result["state"], "article")
        self.assertIn("view pdf", result["signals"])

    def test_detector_returns_none_for_normal_page(self):
        self.assertIsNone(
            detect_nature_page_state(
                "https://www.nature.com/articles/example",
                "Article title",
                "Abstract text",
                article_evidence_count=2,
            )
        )


if __name__ == "__main__":
    unittest.main()
