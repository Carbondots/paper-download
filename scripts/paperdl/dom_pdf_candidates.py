from __future__ import annotations

"""Pure PDF-control candidate normalization, ranking, and selection.

This module deliberately has no browser or network dependency.  A browser
adapter may pass bounded DOM evidence as dictionaries, then use the returned
decision and reasons to decide whether a fresh locator is safe to click.
"""

import hashlib
import re
import unicodedata
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit, urlunsplit


ARTICLE_PDF = "article_pdf"
VIEWER_DOWNLOAD = "viewer_download"
FETCH_URL = "fetch_url"
ACTIONS = (ARTICLE_PDF, VIEWER_DOWNLOAD, FETCH_URL)

DEFAULT_THRESHOLDS = {
    ARTICLE_PDF: 100,
    VIEWER_DOWNLOAD: 120,
    FETCH_URL: 120,
}
DEFAULT_MIN_SCORE_GAP = 25

_STATE_ALIASES = {
    "article": "article",
    "article_page": "article",
    "pdf": "pdf",
    "pdf_page": "pdf",
    "pdf_viewer": "pdf",
    "login": "login",
    "login_page": "login",
    "access": "login",
    "challenge": "challenge",
    "challenge_page": "challenge",
    "verification": "challenge",
    "unknown": "unknown",
}
_BLOCKED_STATES = {
    "challenge",
    "login",
    "unknown",
    "cookie_auth_missing",
    "not_found",
    "daily_limit",
    "library_no_permission",
}

_ARTICLE_PDF_LABELS = {
    "pdf",
    "view pdf",
    "download pdf",
    "open pdf",
    "epdf",
    "get pdf",
    "pdf full text",
    "full text pdf",
    "查看 pdf",
    "下载 pdf",
    "打开 pdf",
    "获取 pdf",
    "pdf 下载",
    "pdf 全文",
}
_ARTICLE_PDF_COMPACT_LABELS = {
    "pdf",
    "viewpdf",
    "downloadpdf",
    "openpdf",
    "epdf",
    "getpdf",
    "查看pdf",
    "下载pdf",
    "打开pdf",
    "获取pdf",
    "pdf下载",
    "pdf全文",
    "全文pdf",
}
_VIEWER_DOWNLOAD_LABELS = {
    "download",
    "download file",
    "save",
    "save file",
    "下载",
    "下载文件",
    "保存",
    "保存文件",
}

_HARD_NEGATIVE_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    (
        "citation_or_bibliography",
        re.compile(
            r"\b(?:download\s+)?citation\b|\bcite\b|\bris\b|\bbibtex\b|\bendnote\b|"
            r"下载引文|引文下载|导出引文|参考文献|引用格式|引用本文",
            re.IGNORECASE,
        ),
    ),
    (
        "supporting_or_supplementary",
        re.compile(
            r"supporting\s+(?:information|info)|electronic\s+supplementary\s+information|\besi\b|"
            r"\bsi\s+(?:pdf|file|download|information)\b|"
            r"\bsupp\.?\s+info(?:rmation)?\b|supplement(?:ary|al)?(?:\s+(?:information|material|data|file|table|figure|video))?|"
            r"source\s+data|/(?:doi/)?suppl(?:ement)?(?:/|$)|/suppl_file/|_si_(?:\d|\b)|\bmmc\d+\b|"
            r"补充材料|补充信息|支持信息|附加材料|附件下载",
            re.IGNORECASE,
        ),
    ),
    (
        "figures_or_tables",
        re.compile(
            r"\bfigures?(?:\s*(?:&|and)\s*tables?)?\b|supplementary\s+tables?|"
            r"download\s+(?:slide|figure|table)|图表下载|下载图片",
            re.IGNORECASE,
        ),
    ),
    (
        "full_issue_or_bulk",
        re.compile(
            r"full\s+issue|whole\s+issue|download\s+all|bulk\s+download|multiple\s+pdf|"
            r"整期下载|全期下载|全部下载|批量下载",
            re.IGNORECASE,
        ),
    ),
    (
        "export",
        re.compile(r"\bexport(?:\s+(?:record|citation|references?))?\b|导出(?:记录|引文|参考文献)?", re.IGNORECASE),
    ),
    (
        "references",
        re.compile(r"\breferences?\b|参考文献", re.IGNORECASE),
    ),
    (
        "permissions_or_rights",
        re.compile(r"\bpermissions?\b|get\s+rights(?:\s+and\s+content)?|版权许可|获取权限", re.IGNORECASE),
    ),
    (
        "non_pdf_caj",
        re.compile(r"(?:^|[^a-z])caj(?:[^a-z]|$)|dflag\s*=\s*caj|caj\s*下载|下载\s*caj", re.IGNORECASE),
    ),
    (
        "non_pdf_html_or_online_reading",
        re.compile(
            r"html\s*(?:full\s*text|reading|read)|read\s+online|online\s+reading|"
            r"html\s*阅读|在线阅读|网页阅读",
            re.IGNORECASE,
        ),
    ),
    (
        "human_verification_control",
        re.compile(
            r"captcha|turnstile|verify\s+(?:you\s+are\s+)?human|are\s+you\s+a\s+robot|"
            r"request\s+verification|security\s+verification|cloudflare|人机验证|安全验证|验证您是真人",
            re.IGNORECASE,
        ),
    ),
)

_PDF_ROUTE_RE = re.compile(
    r"/doi/(?:pdf|epdf)(?:/|\?|$)|/pdfdirect(?:/|\?|$)|/content/pdf(?:/|\?|$)|"
    r"/pdf(?:/|\?|$)|/pdfft(?:\?|$)|(?:[?&](?:download|format)=pdf)(?:&|$)|"
    r"(?:[?&]dflag=pdf)(?:&|$)|stamppdf|getpdf",
    re.IGNORECASE,
)
_PDF_EXTENSION_RE = re.compile(r"\.pdf(?:$|[?#])", re.IGNORECASE)
_SCIENCEDIRECT_PII_RE = re.compile(r"/science/article/pii/([^/?#]+)", re.IGNORECASE)
_ALLOWED_CLICK_TAGS = {"a", "button", "input"}
_ALLOWED_CLICK_ROLES = {"button", "link", "menuitem"}


def _display_text(value: Any) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).replace("\u00a0", " ")
    return " ".join(value.split()).strip()


def _match_text(value: Any) -> str:
    return _display_text(value).casefold()


def _label_key(value: Any) -> str:
    value = _match_text(value)
    value = re.sub(r"[^\w\u3400-\u9fff]+", " ", value, flags=re.UNICODE)
    return " ".join(value.split())


def _compact_label(value: Any) -> str:
    return re.sub(r"[^a-z0-9\u3400-\u9fff]+", "", _match_text(value))


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in {"", "0", "false", "no", "off", "none", "null"}:
            return False
        if normalized in {"1", "true", "yes", "on"}:
            return True
    return bool(value)


def _normalize_bbox(candidate: Mapping[str, Any]) -> List[float]:
    raw = candidate.get("bbox")
    if isinstance(raw, Mapping):
        try:
            left = float(raw.get("x", 0))
            top = float(raw.get("y", 0))
            width = float(raw.get("width", 0))
            height = float(raw.get("height", 0))
            return [left, top, left + width, top + height]
        except (TypeError, ValueError):
            return []
    raw = candidate.get("rect", raw)
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)) and len(raw) == 4:
        try:
            return [float(value) for value in raw]
        except (TypeError, ValueError):
            return []
    return []


def _bbox_is_valid(rect: Sequence[float]) -> bool:
    return len(rect) == 4 and rect[2] - rect[0] >= 4 and rect[3] - rect[1] >= 4


def _first_value(candidate: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = candidate.get(key)
        if value not in (None, ""):
            return value
    return ""


def _candidate_url(candidate: Mapping[str, Any], base_url: str) -> str:
    values = (
        _first_value(candidate, "candidate_url"),
        _first_value(candidate, "href"),
        _first_value(candidate, "data_download_url", "data-download-url", "dataDownloadUrl"),
        _first_value(candidate, "data_pdf_url", "data-pdf-url", "dataPdfUrl"),
        _first_value(candidate, "data_file_url", "data-file-url", "dataFileUrl"),
        _first_value(candidate, "data_href", "data-href", "dataHref"),
        _first_value(candidate, "data_url", "data-url", "dataUrl"),
        _first_value(candidate, "url"),
    )
    for value in values:
        value = _display_text(value)
        if not value or value.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue
        try:
            return urljoin(base_url, value) if base_url else value
        except ValueError:
            continue
    return ""


def _canonical_url(value: str) -> str:
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return value
    scheme = parsed.scheme.casefold()
    hostname = (parsed.hostname or "").casefold()
    if not scheme or not hostname:
        return value.split("#", 1)[0]
    default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
    netloc = hostname
    if parsed.username:
        netloc = "%s@%s" % (parsed.username, netloc)
    if port and not default_port:
        netloc = "%s:%s" % (netloc, port)
    return urlunsplit((scheme, netloc, parsed.path or "/", parsed.query, ""))


def normalize_page_state(page_state: Any) -> str:
    normalized = _match_text(page_state).replace("-", "_").replace(" ", "_")
    return _STATE_ALIASES.get(normalized, normalized or "unknown")


def normalize_candidate(candidate: Mapping[str, Any], base_url: str = "") -> Dict[str, Any]:
    """Return a bounded, JSON-friendly normalized candidate dictionary."""

    if not isinstance(candidate, Mapping):
        raise TypeError("candidate must be a mapping")

    page_url = _display_text(_first_value(candidate, "page_url", "base_url") or base_url)
    text = _display_text(_first_value(candidate, "text", "inner_text", "innerText"))
    aria_label = _display_text(_first_value(candidate, "aria_label", "aria-label", "ariaLabel"))
    title = _display_text(candidate.get("title", ""))
    label_parts: List[str] = []
    value_label = _display_text(candidate.get("value", ""))
    data_label = _display_text(
        _first_value(candidate, "data_track_action", "data-track-action", "data_test", "data-test")
    )
    for value in (aria_label, text, title, value_label, data_label):
        if value and value.casefold() not in {item.casefold() for item in label_parts}:
            label_parts.append(value)

    resolved_url = _candidate_url(candidate, page_url)
    canonical_url = _canonical_url(resolved_url)
    source_value = _match_text(candidate.get("source", "dom")) or "dom"
    sources: List[str] = []
    for value in list(candidate.get("sources", []) or []) + [source_value]:
        normalized = _match_text(value)
        if normalized and normalized not in sources:
            sources.append(normalized)

    bbox = _normalize_bbox(candidate)
    mime_type = _match_text(_first_value(candidate, "type", "content_type", "mime_type"))
    rel = _match_text(candidate.get("rel", ""))
    download_value = candidate.get("download", "")
    if download_value is True:
        download = "true"
    else:
        download = _display_text(download_value)

    fingerprint_source = canonical_url or "|".join(
        (
            _compact_label(" ".join(label_parts)),
            _match_text(candidate.get("tag", candidate.get("tag_name", ""))),
            _match_text(candidate.get("role", "")),
            ",".join(str(value) for value in bbox),
        )
    )
    generated_id = hashlib.sha256(fingerprint_source.encode("utf-8", "replace")).hexdigest()[:16]

    normalized_candidate: Dict[str, Any] = {
        "candidate_id": _display_text(candidate.get("candidate_id", candidate.get("id", ""))) or generated_id,
        "source": source_value,
        "sources": sources,
        "text": text,
        "aria_label": aria_label,
        "title": title,
        "label": label_parts[0] if label_parts else "",
        "label_parts": label_parts,
        "match_text": _match_text(" ".join(label_parts)),
        "url": resolved_url,
        "canonical_url": canonical_url,
        "page_url": page_url,
        "rel": rel,
        "type": mime_type,
        "download": download,
        "data_href": _display_text(_first_value(candidate, "data_href", "data-href", "dataHref")),
        "data_url": _display_text(_first_value(candidate, "data_url", "data-url", "dataUrl")),
        "data_download_url": _display_text(
            _first_value(candidate, "data_download_url", "data-download-url", "dataDownloadUrl")
        ),
        "data_pdf_url": _display_text(_first_value(candidate, "data_pdf_url", "data-pdf-url", "dataPdfUrl")),
        "data_file_url": _display_text(_first_value(candidate, "data_file_url", "data-file-url", "dataFileUrl")),
        "tag": _match_text(_first_value(candidate, "tag", "tag_name", "tagName")),
        "role": _match_text(candidate.get("role", "")),
        "visible": _coerce_bool(candidate.get("visible"), False),
        "enabled": _coerce_bool(candidate.get("enabled"), False),
        "bbox": bbox,
        "bbox_valid": _bbox_is_valid(bbox),
        "merged_count": int(candidate.get("merged_count", 1) or 1),
    }
    return normalized_candidate


def _merge_key(candidate: Mapping[str, Any]) -> str:
    if candidate.get("canonical_url"):
        return "url:" + str(candidate["canonical_url"])
    return "control:%s|%s|%s|%s" % (
        _compact_label(candidate.get("match_text", "")),
        candidate.get("tag", ""),
        candidate.get("role", ""),
        ",".join(str(value) for value in candidate.get("bbox", [])),
    )


def _prefer_pdf_mime(first: str, second: str) -> str:
    if "application/pdf" in second and "application/pdf" not in first:
        return second
    return first or second


def merge_candidates(candidates: Iterable[Mapping[str, Any]], base_url: str = "") -> List[Dict[str, Any]]:
    """Merge duplicate DOM/meta evidence without losing safety-significant labels."""

    grouped: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for raw in candidates:
        item = normalize_candidate(raw, base_url=base_url)
        key = _merge_key(item)
        if key not in grouped:
            grouped[key] = item
            continue

        merged = grouped[key]
        merged["merged_count"] = int(merged.get("merged_count", 1)) + int(item.get("merged_count", 1))
        for source in item.get("sources", []):
            if source not in merged["sources"]:
                merged["sources"].append(source)
        for label in item.get("label_parts", []):
            if label.casefold() not in {value.casefold() for value in merged["label_parts"]}:
                merged["label_parts"].append(label)
        for field in ("text", "aria_label", "title", "tag", "role", "download", "rel"):
            if not merged.get(field) and item.get(field):
                merged[field] = item[field]
        for field in (
            "data_href",
            "data_url",
            "data_download_url",
            "data_pdf_url",
            "data_file_url",
            "url",
            "canonical_url",
            "page_url",
        ):
            if not merged.get(field) and item.get(field):
                merged[field] = item[field]
        merged["type"] = _prefer_pdf_mime(str(merged.get("type", "")), str(item.get("type", "")))
        merged["visible"] = bool(merged.get("visible")) or bool(item.get("visible"))
        merged["enabled"] = bool(merged.get("enabled")) or bool(item.get("enabled"))
        if not merged.get("bbox_valid") and item.get("bbox_valid"):
            merged["bbox"] = list(item.get("bbox", []))
            merged["bbox_valid"] = True
        merged["label"] = merged["label_parts"][0] if merged["label_parts"] else ""
        merged["match_text"] = _match_text(" ".join(merged["label_parts"]))
        merged["candidate_id"] = hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()[:16]
    return list(grouped.values())


def _individual_labels(candidate: Mapping[str, Any]) -> List[str]:
    return [str(value) for value in candidate.get("label_parts", []) if str(value)]


def _has_exact_article_pdf_label(candidate: Mapping[str, Any]) -> bool:
    for label in _individual_labels(candidate):
        if _label_key(label) in _ARTICLE_PDF_LABELS or _compact_label(label) in _ARTICLE_PDF_COMPACT_LABELS:
            return True
    return False


def _has_explicit_download_pdf_label(candidate: Mapping[str, Any]) -> bool:
    return any(
        _compact_label(label) in {"downloadpdf", "下载pdf", "pdf下载"}
        for label in _individual_labels(candidate)
    )


def _has_exact_viewer_label(candidate: Mapping[str, Any]) -> bool:
    return any(_label_key(label) in _VIEWER_DOWNLOAD_LABELS for label in _individual_labels(candidate))


def _hard_negative_hits(candidate: Mapping[str, Any]) -> List[str]:
    haystack = " ".join(
        str(candidate.get(field, ""))
        for field in ("match_text", "url", "rel", "download", "type")
    )
    return [name for name, pattern in _HARD_NEGATIVE_PATTERNS if pattern.search(haystack)]


def _is_clickable_control(candidate: Mapping[str, Any]) -> bool:
    tag = str(candidate.get("tag", ""))
    role = str(candidate.get("role", ""))
    return tag in _ALLOWED_CLICK_TAGS or role in _ALLOWED_CLICK_ROLES


def _reject_reasons(candidate: Mapping[str, Any], action: str) -> List[str]:
    reasons = ["hard_negative:%s" % value for value in _hard_negative_hits(candidate)]
    if action == FETCH_URL:
        url = str(candidate.get("canonical_url", ""))
        try:
            scheme = urlsplit(url).scheme.casefold()
        except ValueError:
            scheme = ""
        if not url:
            reasons.append("fetch_url_missing")
        elif scheme not in {"http", "https"}:
            reasons.append("fetch_url_scheme_not_allowed")
        return reasons

    if not candidate.get("visible"):
        reasons.append("control_not_visible")
    if not candidate.get("enabled"):
        reasons.append("control_not_enabled")
    if not candidate.get("bbox_valid"):
        reasons.append("control_bbox_missing_or_too_small")
    if not _is_clickable_control(candidate):
        reasons.append("control_type_not_clickable")
    return reasons


def _add_score(reasons: List[str], score: int, points: int, reason: str) -> int:
    reasons.append("%s:+%s" % (reason, points))
    return score + points


def _sciencedirect_pii(value: str) -> str:
    match = _SCIENCEDIRECT_PII_RE.search(value or "")
    return match.group(1).casefold() if match else ""


def _score_candidate(candidate: Mapping[str, Any], action: str, publisher: str) -> Tuple[int, List[str]]:
    score = 0
    reasons: List[str] = []
    sources = {str(value).casefold() for value in candidate.get("sources", [])}
    mime_type = str(candidate.get("type", "")).casefold()
    rel = str(candidate.get("rel", "")).casefold()
    url = str(candidate.get("canonical_url", ""))
    match_text = str(candidate.get("match_text", ""))
    publisher = _match_text(publisher)

    if sources.intersection({"citation_pdf_url", "meta_pdf", "citation-meta"}):
        score = _add_score(reasons, score, 140, "citation_pdf_url")
    if "alternate" in rel and "application/pdf" in mime_type:
        score = _add_score(reasons, score, 130, "alternate_pdf_link")
    if "application/pdf" in mime_type:
        score = _add_score(reasons, score, 120, "pdf_mime_type")

    if action in {ARTICLE_PDF, FETCH_URL} and _has_exact_article_pdf_label(candidate):
        score = _add_score(reasons, score, 100, "exact_article_pdf_label")
    if action == ARTICLE_PDF and _has_explicit_download_pdf_label(candidate):
        score = _add_score(reasons, score, 30, "explicit_download_pdf_label")
    if action == VIEWER_DOWNLOAD and _has_exact_viewer_label(candidate):
        score = _add_score(reasons, score, 120, "exact_viewer_download_label")

    if _PDF_EXTENSION_RE.search(url):
        score = _add_score(reasons, score, 80, "pdf_extension")
    if _PDF_ROUTE_RE.search(url):
        score = _add_score(reasons, score, 65, "pdf_route")
    if candidate.get("download"):
        score = _add_score(reasons, score, 25, "download_attribute")
    if "pdf" in match_text and not _has_exact_article_pdf_label(candidate):
        score = _add_score(reasons, score, 30, "label_contains_pdf")
    if re.search(r"[?&]dflag=pdf(?:&|$)", url, re.IGNORECASE):
        score = _add_score(reasons, score, 30, "cnki_pdf_flag")

    if publisher == "wiley" and re.search(r"/(?:e?pdf|pdfdirect)/", url, re.IGNORECASE):
        score = _add_score(reasons, score, 20, "wiley_pdf_route")
    elif publisher in {"elsevier", "sciencedirect"} and "/pdfft" in url.casefold():
        score = _add_score(reasons, score, 20, "elsevier_pdfft_route")
        page_pii = _sciencedirect_pii(str(candidate.get("page_url", "")))
        candidate_pii = _sciencedirect_pii(url)
        if page_pii and candidate_pii:
            if page_pii == candidate_pii:
                score = _add_score(reasons, score, 80, "sciencedirect_current_article_pii")
            else:
                reasons.append("sciencedirect_reference_article_pii:-40")
                score -= 40
    elif publisher in {"acs", "rsc", "springer-like", "springer_nature", "nature", "cnki"} and _PDF_ROUTE_RE.search(url):
        score = _add_score(reasons, score, 20, "publisher_pdf_route")

    return score, reasons


def _state_allows_action(page_state: str, action: str) -> bool:
    if action == ARTICLE_PDF:
        return page_state == "article"
    if action == VIEWER_DOWNLOAD:
        return page_state == "pdf"
    if action == FETCH_URL:
        return page_state in {"article", "pdf"}
    return False


def rank_candidates(
    candidates: Iterable[Mapping[str, Any]],
    page_state: str,
    action: str,
    publisher: str = "generic",
    base_url: str = "",
) -> List[Dict[str, Any]]:
    """Return merged candidates with scores and auditable accept/reject reasons.

    Blocked or action-incompatible page states intentionally return an empty
    list, ensuring a challenge can never leak a clickable candidate.
    """

    if action not in ACTIONS:
        raise ValueError("unsupported action: %s" % action)
    state = normalize_page_state(page_state)
    if state in _BLOCKED_STATES or not _state_allows_action(state, action):
        return []

    ranked: List[Dict[str, Any]] = []
    for candidate in merge_candidates(candidates, base_url=base_url):
        reject_reasons = _reject_reasons(candidate, action)
        score, score_reasons = _score_candidate(candidate, action, publisher)
        result = dict(candidate)
        result.update(
            {
                "action": action,
                "page_state": state,
                "eligible": not reject_reasons,
                "score": score,
                "score_reasons": score_reasons,
                "reject_reasons": reject_reasons,
            }
        )
        ranked.append(result)
    ranked.sort(
        key=lambda item: (
            0 if item["eligible"] else 1,
            -int(item["score"]),
            str(item.get("candidate_id", "")),
        )
    )
    return ranked


def select_candidate(
    candidates: Iterable[Mapping[str, Any]],
    page_state: str,
    action: str,
    publisher: str = "generic",
    base_url: str = "",
    threshold: Optional[int] = None,
    min_score_gap: int = DEFAULT_MIN_SCORE_GAP,
) -> Dict[str, Any]:
    """Fail-closed selection with a stable decision reason for the audit log."""

    if action not in ACTIONS:
        raise ValueError("unsupported action: %s" % action)
    state = normalize_page_state(page_state)
    required_score = DEFAULT_THRESHOLDS[action] if threshold is None else int(threshold)
    if state in _BLOCKED_STATES:
        return {
            "status": "page_state_blocked",
            "reason": "page_state_%s_has_zero_candidates" % state,
            "selected": None,
            "ranked": [],
            "threshold": required_score,
            "min_score_gap": int(min_score_gap),
        }
    if not _state_allows_action(state, action):
        return {
            "status": "action_state_mismatch",
            "reason": "action_%s_not_allowed_on_%s" % (action, state),
            "selected": None,
            "ranked": [],
            "threshold": required_score,
            "min_score_gap": int(min_score_gap),
        }

    ranked = rank_candidates(candidates, state, action, publisher=publisher, base_url=base_url)
    if not ranked:
        return {
            "status": "no_candidates",
            "reason": "no_normalized_candidates",
            "selected": None,
            "ranked": [],
            "threshold": required_score,
            "min_score_gap": int(min_score_gap),
        }

    eligible = [item for item in ranked if item["eligible"]]
    if not eligible:
        return {
            "status": "no_eligible_candidates",
            "reason": "all_candidates_hard_rejected",
            "selected": None,
            "ranked": ranked,
            "threshold": required_score,
            "min_score_gap": int(min_score_gap),
        }

    qualified = [item for item in eligible if int(item["score"]) >= required_score]
    if not qualified:
        top = eligible[0]
        return {
            "status": "below_threshold",
            "reason": "top_score_%s_below_%s" % (top["score"], required_score),
            "selected": None,
            "ranked": ranked,
            "threshold": required_score,
            "min_score_gap": int(min_score_gap),
        }

    top = qualified[0]
    if len(qualified) > 1:
        runner_up = qualified[1]
        gap = int(top["score"]) - int(runner_up["score"])
        if gap < int(min_score_gap):
            return {
                "status": "ambiguous",
                "reason": "top_score_gap_%s_below_%s:%s,%s" % (
                    gap,
                    int(min_score_gap),
                    top["candidate_id"],
                    runner_up["candidate_id"],
                ),
                "selected": None,
                "ranked": ranked,
                "threshold": required_score,
                "min_score_gap": int(min_score_gap),
            }

    return {
        "status": "selected",
        "reason": "selected_%s_score_%s" % (top["candidate_id"], top["score"]),
        "selected": top,
        "ranked": ranked,
        "threshold": required_score,
        "min_score_gap": int(min_score_gap),
    }


# Short aliases make the four pure pipeline phases explicit to callers.
normalize = normalize_candidate
merge = merge_candidates
rank = rank_candidates
select = select_candidate


__all__ = [
    "ARTICLE_PDF",
    "VIEWER_DOWNLOAD",
    "FETCH_URL",
    "ACTIONS",
    "DEFAULT_THRESHOLDS",
    "DEFAULT_MIN_SCORE_GAP",
    "normalize_page_state",
    "normalize_candidate",
    "merge_candidates",
    "rank_candidates",
    "select_candidate",
    "normalize",
    "merge",
    "rank",
    "select",
]
