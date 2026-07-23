from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .nature_page_signals import detect_nature_page_state
from .util import normalize_doi, normalize_space


@dataclass(frozen=True)
class PublisherRule:
    key: str
    doi_prefixes: Tuple[str, ...]
    hosts: Tuple[str, ...]
    article_signals: Tuple[str, ...]
    pdf_text_signals: Tuple[str, ...]


RULES: Tuple[PublisherRule, ...] = (
    PublisherRule("elsevier", ("10.1016/",), ("sciencedirect.com", "elsevier.com"), ("view pdf", "get rights and content"), ("view pdf", "download pdf")),
    PublisherRule("wiley", ("10.1002/", "10.1111/"), ("onlinelibrary.wiley.com",), ("full text", "references"), ("epdf", "pdf", "download pdf")),
    PublisherRule("acs", ("10.1021/",), ("pubs.acs.org",), ("article", "acs publications"), ("open pdf", "pdf")),
    PublisherRule("rsc", ("10.1039/",), ("pubs.rsc.org",), ("article landing", "royal society of chemistry"), ("download pdf", "pdf")),
    PublisherRule("mdpi", ("10.3390/",), ("mdpi.com",), ("article", "abstract"), ("download pdf", "pdf")),
    PublisherRule("springer-like", ("10.1007/", "10.1038/"), ("link.springer.com", "nature.com"), ("article", "abstract"), ("download pdf", "pdf")),
    PublisherRule("sciopen", (), ("sciopen.com",), ("article", "abstract"), ("download pdf", "pdf")),
    PublisherRule("taylor-francis", ("10.1080/",), ("tandfonline.com",), ("full article", "abstract"), ("download citation", "pdf")),
    PublisherRule("frontiers", ("10.3389/",), ("frontiersin.org",), ("article", "abstract"), ("download pdf", "pdf")),
    PublisherRule("iop", ("10.1088/",), ("iopscience.iop.org",), ("article", "abstract"), ("pdf", "download")),
    PublisherRule("ieee", ("10.1109/",), ("ieeexplore.ieee.org",), ("abstract", "document"), ("pdf", "download")),
    PublisherRule("oup", ("10.1093/",), ("academic.oup.com",), ("article", "abstract"), ("pdf", "download pdf")),
    PublisherRule("pnas", ("10.1073/",), ("pnas.org",), ("article", "abstract"), ("pdf", "download pdf")),
    PublisherRule("cnki", (), ("cnki.net", "cnki.com.cn"), ("摘要", "作者"), ("pdf下载", "pdf")),
)


FULL_PAGE_CHALLENGE_MARKERS = (
    "unable to access your content",
    "checking your browser before accessing this content",
)
CHALLENGE_MARKERS = (
    "request verification",
    "security verification",
    "verify you are human",
    "are you a robot",
    "captcha",
    "recaptcha",
    "hcaptcha",
    "geetest",
    "turnstile",
    "challenges.cloudflare.com",
    "just a moment",
    "cloudflare",
    "滑块验证",
    "滑动验证",
    "拼图验证",
    "人机验证",
    "验证您是真人",
    *FULL_PAGE_CHALLENGE_MARKERS,
    "unusual traffic detected",
)
LOGIN_MARKERS = (
    "sign in",
    "log in",
    "institutional access",
    "access through your institution",
    "shibboleth",
    "openathens",
    "purchase pdf",
    "get access",
)
COOKIE_AUTH_MARKERS = ("cookies required", "atn-20", "/user/error/atn-20")
DAILY_LIMIT_MARKERS = ("daily bulk download limit", "download-cap-modal", "reached the daily")
NOT_FOUND_MARKERS = ("page not found", "article not found", "404 not found", "doi not found")
ARTICLE_MARKERS = ("abstract", "doi", "authors", "view pdf", "download pdf", "cite", "full text")


def detect_publisher(doi: str = "", url: str = "", journal: str = "") -> str:
    normalized_doi = normalize_doi(doi)
    host = (urlparse(url or "").hostname or "").lower().rstrip(".")
    journal_text = normalize_space(journal).lower()
    for rule in RULES:
        if any(host == candidate or host.endswith("." + candidate) for candidate in rule.hosts):
            return rule.key
    for rule in RULES:
        if any(normalized_doi.startswith(prefix) for prefix in rule.doi_prefixes):
            return rule.key
    if "royal society of chemistry" in journal_text:
        return "rsc"
    if "wiley" in journal_text:
        return "wiley"
    if "springer" in journal_text or "nature" in journal_text:
        return "springer-like"
    return "generic"


def classify_page(
    url: str,
    title: str,
    body_text: str,
    content_type: str = "",
    frame_urls: Optional[Sequence[str]] = None,
    visible_controls: Optional[Sequence[str]] = None,
    dom_signals: Optional[Sequence[str]] = None,
) -> Dict[str, object]:
    url_text = normalize_space(url).lower()
    title_text = normalize_space(title).lower()
    body = normalize_space(body_text).lower()
    frame_text = " ".join(normalize_space(value) for value in (frame_urls or [])).lower()
    control_text = " ".join(normalize_space(value) for value in (visible_controls or [])).lower()
    page_text = " ".join((title_text, body, control_text))
    text = " ".join((url_text, page_text, frame_text))
    signals: List[str] = []
    lowered_type = (content_type or "").lower()
    article_hits = [marker for marker in ARTICLE_MARKERS if marker in page_text]
    complete_article = (
        len(article_hits) >= 3
        and any(marker in page_text for marker in ("view pdf", "download pdf"))
    )
    looks_like_html = any(marker in body[:1000] for marker in ("<html", "<!doctype", "<body", "<head"))
    raw_pdf_magic = body.lstrip().startswith("%pdf") and not looks_like_html
    nature_result = detect_nature_page_state(
        url,
        title,
        "" if raw_pdf_magic else body_text,
        frame_urls=frame_urls,
        visible_controls=visible_controls,
        dom_signals=dom_signals,
        article_evidence_count=len(article_hits),
    )
    if nature_result and nature_result.get("state") == "challenge":
        return nature_result
    daily_limit_signals = [
        marker for marker in DAILY_LIMIT_MARKERS if marker in page_text
    ]
    if daily_limit_signals:
        return {
            "state": "daily_limit",
            "sub_state": "",
            "signals": daily_limit_signals,
        }
    if "application/pdf" in lowered_type and not looks_like_html:
        if raw_pdf_magic:
            return {
                "state": "pdf",
                "sub_state": "raw_pdf",
                "signals": ["application/pdf", "%PDF"],
            }
        if not body:
            return {
                "state": "pdf",
                "sub_state": "pdf_document",
                "signals": ["application/pdf"],
            }
    pdf_viewer_hits = [marker for marker in ("page 1 of", "zoom in", "zoom out", "pdf viewer", "download file") if marker in text]
    if len(pdf_viewer_hits) >= 2 or (
        pdf_viewer_hits and re.search(r"(?:\.pdf|/pdf/|/epdf/|/pdfdirect/)", url or "", re.IGNORECASE)
    ):
        return {"state": "pdf", "sub_state": "pdf_viewer_shell", "signals": pdf_viewer_hits}
    for state, markers in (
        ("cookie_auth_missing", COOKIE_AUTH_MARKERS),
        ("not_found", NOT_FOUND_MARKERS),
    ):
        signals = [marker for marker in markers if marker in page_text]
        if signals:
            sub_state = ""
            return {"state": state, "sub_state": sub_state, "signals": signals}
    if (
        nature_result
        and nature_result.get("state") in ("access_denied", "login")
        and not complete_article
    ):
        return nature_result
    login_hits = [marker for marker in LOGIN_MARKERS if marker in page_text]
    strong_login_hits = [
        marker
        for marker in ("institutional access", "access through your institution", "shibboleth", "openathens", "purchase pdf", "get access")
        if marker in page_text
    ]
    login_structural = [marker for marker in LOGIN_MARKERS if marker in " ".join((title_text, control_text))]
    if strong_login_hits and not complete_article:
        return {"state": "login", "sub_state": "", "signals": strong_login_hits}
    if login_hits and ((login_structural and len(article_hits) < 2) or len(article_hits) < 2):
        return {"state": "login", "sub_state": "", "signals": login_structural or login_hits}
    if len(article_hits) >= 2 or any(marker in page_text for marker in ("view pdf", "download pdf")):
        return {"state": "article", "sub_state": "", "signals": article_hits}
    return {"state": "unknown", "sub_state": "", "signals": []}


def score_pdf_candidate(candidate: Mapping[str, object], publisher: str = "generic") -> int:
    href = normalize_space(candidate.get("href", "")).lower()
    text = normalize_space(candidate.get("text", "")).lower()
    rel = normalize_space(candidate.get("rel", "")).lower()
    content_type = normalize_space(candidate.get("type", "")).lower()
    source = normalize_space(candidate.get("source", "")).lower()
    score = 0
    if source == "citation_pdf_url":
        score += 120
    if "application/pdf" in content_type:
        score += 100
    if "alternate" in rel and "pdf" in content_type:
        score += 80
    if re.search(r"(?:\.pdf)(?:$|[?#])", href):
        score += 70
    if any(token in href for token in ("/pdf/", "/epdf/", "/pdfdirect/", "download=pdf")):
        score += 55
    if text in ("pdf", "view pdf", "open pdf", "download pdf", "epdf"):
        score += 55
    elif "pdf" in text:
        score += 30
    if "download" in text or "download" in href:
        score += 15
    if any(token in (text + " " + href) for token in ("download all", "full issue", "multiple pdf", "download (")):
        score -= 100
    if href.startswith("javascript:") or not href:
        score -= 200
    if publisher == "wiley" and any(token in href for token in ("/epdf/", "/pdfdirect/")):
        score += 20
    if publisher == "elsevier" and "/pdfft" in href:
        score -= 25
    return score


def publisher_mixed_rows(rows: Sequence[Dict[str, str]]) -> List[Dict[str, str]]:
    buckets: Dict[str, List[Dict[str, str]]] = {}
    for row in rows:
        buckets.setdefault(row.get("publisher") or "generic", []).append(row)
    ordered: List[Dict[str, str]] = []
    keys = sorted(buckets, key=lambda key: (key == "elsevier", key))
    while any(buckets.values()):
        for key in keys:
            if buckets[key]:
                ordered.append(buckets[key].pop(0))
    return ordered
