from __future__ import annotations

import hashlib
import random
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin

from .net import candidate_allowed_hosts, safe_get, validate_candidate_url, validate_public_http_url
from .oa_sources import discover_oa_candidates
from .publishers import classify_page, detect_publisher, publisher_mixed_rows, score_pdf_candidate
from .util import atomic_write_bytes, is_pdf_bytes, is_pdf_file, redact_url, sha256_file, unique_preserve
from .workspace import Workspace


class PdfLinkParser(HTMLParser):
    def __init__(self) -> None:
        HTMLParser.__init__(self)
        self.candidates: List[Dict[str, object]] = []
        self._anchor: Optional[Dict[str, object]] = None
        self._anchor_text: List[str] = []

    @staticmethod
    def _attrs(attrs: Sequence[Tuple[str, Optional[str]]]) -> Dict[str, str]:
        return {str(key).lower(): str(value or "") for key, value in attrs}

    def handle_starttag(self, tag: str, attrs: Sequence[Tuple[str, Optional[str]]]) -> None:
        values = self._attrs(attrs)
        lowered = tag.lower()
        if lowered == "meta":
            name = (values.get("name") or values.get("property") or "").lower()
            content = values.get("content", "")
            if name in ("citation_pdf_url", "wkhealth_pdf_url") and content:
                self.candidates.append({"href": content, "text": "", "rel": "", "type": "application/pdf", "source": "citation_pdf_url"})
        elif lowered == "link":
            href = values.get("href", "")
            if href:
                self.candidates.append(
                    {
                        "href": href,
                        "text": values.get("title", ""),
                        "rel": values.get("rel", ""),
                        "type": values.get("type", ""),
                        "source": "link",
                    }
                )
        elif lowered == "a":
            self._anchor = {
                "href": values.get("href", ""),
                "text": values.get("title", "") or values.get("aria-label", ""),
                "rel": values.get("rel", ""),
                "type": values.get("type", ""),
                "source": "anchor",
            }
            self._anchor_text = []

    def handle_data(self, data: str) -> None:
        if self._anchor is not None:
            self._anchor_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._anchor is not None:
            text = " ".join(" ".join(self._anchor_text).split())
            if text:
                self._anchor["text"] = "%s %s" % (self._anchor.get("text", ""), text)
            self.candidates.append(self._anchor)
            self._anchor = None
            self._anchor_text = []


def extract_pdf_candidates(html: str, base_url: str, publisher: str = "generic") -> List[Dict[str, object]]:
    parser = PdfLinkParser()
    try:
        parser.feed(html or "")
    except Exception:
        pass
    deduped: Dict[str, Dict[str, object]] = {}
    for candidate in parser.candidates:
        href = str(candidate.get("href", "")).strip()
        if not href:
            continue
        absolute = urljoin(base_url, href)
        candidate = dict(candidate)
        candidate["href"] = absolute
        candidate["score"] = score_pdf_candidate(candidate, publisher=publisher)
        previous = deduped.get(absolute)
        if previous is None or int(candidate["score"]) > int(previous.get("score", -999)):
            deduped[absolute] = candidate
    return sorted(deduped.values(), key=lambda item: int(item.get("score", 0)), reverse=True)


def make_session(config: Mapping[str, object]):
    try:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
    except ImportError as exc:
        raise RuntimeError("HTTP downloading requires requests; use scripts/paper_download_launcher.py for automatic isolated setup") from exc
    session = requests.Session()
    session.trust_env = bool(config.get("download", {}).get("trust_env", False))
    user_agent = str(config.get("download", {}).get("user_agent", "paper-download/1.0"))
    session.headers.update({"User-Agent": user_agent, "Accept-Language": "en-US,en;q=0.8"})
    retries = Retry(total=2, connect=2, read=2, redirect=3, backoff_factor=0.5, status_forcelist=(429, 500, 502, 503, 504), allowed_methods=("GET", "HEAD"))
    adapter = HTTPAdapter(max_retries=retries, pool_connections=4, pool_maxsize=4)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _response_is_pdf(response, min_bytes: int) -> bool:
    content_type = (response.headers.get("Content-Type") or "").lower()
    return ("application/pdf" in content_type and is_pdf_bytes(response.content, min_bytes)) or is_pdf_bytes(response.content, min_bytes)


def _recent_download_count(workspace: Workspace, publisher: str, seconds: int = 3600) -> int:
    now = time.time()
    count = 0
    for row in workspace.load_manifest():
        if row.get("publisher") != publisher or row.get("status") != "downloaded":
            continue
        path = Path(row.get("resolved_pdf_path") or "")
        try:
            if path.is_file() and now - path.stat().st_mtime <= seconds:
                count += 1
        except OSError:
            continue
    return count


def _throttle_reason(workspace: Workspace, row: Mapping[str, str]) -> str:
    publisher = row.get("publisher") or "generic"
    throttle = workspace.config.get("throttle", {})
    if publisher == "elsevier":
        cap = int(throttle.get("elsevier_max_per_60_minutes", 10))
    else:
        cap = int(throttle.get("default_max_per_60_minutes", 0))
    if cap > 0 and _recent_download_count(workspace, publisher) >= cap:
        return "local_hourly_cap_reached"
    return ""


def _save_success(workspace: Workspace, row: Mapping[str, str], data: bytes, article_url: str, pdf_url: str, method: str = "http") -> Dict[str, str]:
    target = workspace.target_path(row)
    max_bytes = int(workspace.config["download"].get("max_pdf_bytes", 157286400))
    if not is_pdf_bytes(data, int(workspace.config["download"]["min_pdf_bytes"]), max_bytes):
        raise ValueError("downloaded bytes failed PDF validation")
    incoming_hash = hashlib.sha256(data).hexdigest()
    if target.exists():
        if is_pdf_file(target, int(workspace.config["download"].get("min_pdf_bytes", 1024)), max_bytes) and sha256_file(target) == incoming_hash:
            pass
        else:
            return workspace.update_row(
                row["record_key"],
                status="registry_ambiguous",
                state_detail="existing_target_conflicts_with_download",
                last_error="Run reconcile before retrying this record",
            )
    else:
        atomic_write_bytes(target, data)
    updated = workspace.update_row(
        row["record_key"],
        status="downloaded",
        state_detail="verified_pdf",
        article_url=redact_url(article_url),
        pdf_url=redact_url(pdf_url),
        resolved_pdf_path=str(target.resolve()),
        pdf_sha256=sha256_file(target),
        pdf_size=str(target.stat().st_size),
        last_error="",
    )
    workspace.log_event("downloaded", updated, method=method, path=str(target.resolve()))
    return updated


def _try_direct_pdf_fallback(
    workspace: Workspace,
    row: Mapping[str, str],
    session,
    article_url: str,
    timeout: float,
    min_bytes: int,
) -> Optional[Dict[str, str]]:
    direct_pdf_url = str(row.get("direct_pdf_url") or "")
    if not direct_pdf_url or not row.get("doi"):
        return None
    try:
        validate_public_http_url(direct_pdf_url)
        direct_response = safe_get(
            session,
            direct_pdf_url,
            timeout=timeout,
            headers={"Accept": "application/pdf,*/*;q=0.8"},
            max_bytes=int(workspace.config["download"].get("max_pdf_bytes", 157286400)),
            max_non_pdf_bytes=int(workspace.config["download"].get("max_html_bytes", 2097152)),
        )
        if _response_is_pdf(direct_response, min_bytes):
            return _save_success(
                workspace,
                row,
                direct_response.content,
                article_url,
                direct_response.url or direct_pdf_url,
                "direct_pdf_url_fallback",
            )
        direct_state = classify_page(
            direct_response.url or direct_pdf_url,
            "",
            direct_response.text[:200000],
            direct_response.headers.get("Content-Type", ""),
        )
        workspace.log_event(
            "direct_pdf_fallback_miss",
            row,
            state=str(direct_state.get("state", "unknown")),
        )
    except Exception as exc:
        workspace.log_event(
            "direct_pdf_fallback_error",
            row,
            detail="direct_pdf_fallback_error:%s" % type(exc).__name__,
        )
    return None


def download_one_http(workspace: Workspace, row: Mapping[str, str], session=None) -> Dict[str, str]:
    session = session or make_session(workspace.config)
    min_bytes = int(workspace.config["download"].get("min_pdf_bytes", 1024))
    timeout = float(workspace.config["download"].get("timeout_seconds", 45))
    max_candidates = int(workspace.config["download"].get("max_pdf_candidates", 8))
    attempts = int(row.get("attempts_fast") or 0) + 1
    workspace.update_row(row["record_key"], attempts_fast=str(attempts), last_error="")
    reason = _throttle_reason(workspace, row)
    if reason:
        return workspace.update_row(row["record_key"], status="daily_limit", state_detail=reason, last_error=reason)
    direct_pdf_url = str(row.get("direct_pdf_url") or "")
    if direct_pdf_url and not row.get("doi"):
        workspace.write_progress(
            "fast_direct_pdf",
            current={"record_id": row["record_id"], "publisher": row.get("publisher", "generic")},
        )
        try:
            validate_public_http_url(direct_pdf_url)
            direct_response = safe_get(
                session,
                direct_pdf_url,
                timeout=timeout,
                headers={"Accept": "application/pdf,*/*;q=0.8"},
                max_bytes=int(workspace.config["download"].get("max_pdf_bytes", 157286400)),
                max_non_pdf_bytes=int(workspace.config["download"].get("max_html_bytes", 2097152)),
            )
        except Exception as exc:
            detail = "direct_pdf_request_error:%s" % type(exc).__name__
            workspace.log_event("direct_pdf_error", row, detail=detail)
            return workspace.update_row(row["record_key"], status="failed", state_detail=detail, last_error=str(exc)[:500])
        if _response_is_pdf(direct_response, min_bytes):
            return _save_success(
                workspace,
                row,
                direct_response.content,
                direct_response.url or direct_pdf_url,
                direct_response.url or direct_pdf_url,
                "direct_pdf_url",
            )
        direct_state = classify_page(
            direct_response.url or direct_pdf_url,
            "",
            direct_response.text[:200000],
            direct_response.headers.get("Content-Type", ""),
        )
        state = str(direct_state.get("state", "unknown"))
        terminal_status = "access_denied" if state in ("challenge", "login", "cookie_auth_missing") else "not_found"
        return workspace.update_row(
            row["record_key"],
            status=terminal_status,
            state_detail="direct_url_no_verified_pdf:%s:no_doi_browser_route" % state,
            article_url=redact_url(direct_response.url or direct_pdf_url),
            last_error="",
        )
    # The fast pass also enters through the normalized DOI. Stored article/PDF
    # URLs are evidence only and are never trusted as the starting point.
    start_url = "https://doi.org/%s" % row["doi"]
    workspace.write_progress("fast", current={"record_id": row["record_id"], "doi": row["doi"], "publisher": row.get("publisher", "generic")})
    for oa_candidate in discover_oa_candidates(session, row["doi"], workspace.config):
        try:
            oa_response = safe_get(
                session,
                oa_candidate["url"],
                timeout=timeout,
                headers={"Accept": "application/pdf,*/*;q=0.8"},
                max_bytes=int(workspace.config["download"].get("max_pdf_bytes", 157286400)),
            )
            if _response_is_pdf(oa_response, min_bytes):
                landing = oa_candidate.get("landing_url") or ("https://doi.org/%s" % row["doi"])
                return _save_success(workspace, row, oa_response.content, landing, oa_response.url, "oa:%s" % oa_candidate.get("source", "unknown"))
        except Exception:
            continue
    try:
        validate_public_http_url(start_url)
        response = safe_get(
            session,
            start_url,
            timeout=timeout,
            headers={"Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.7"},
            max_bytes=int(workspace.config["download"].get("max_pdf_bytes", 157286400)),
            max_non_pdf_bytes=int(workspace.config["download"].get("max_html_bytes", 2097152)),
        )
    except Exception as exc:
        detail = "request_error:%s" % type(exc).__name__
        workspace.log_event("http_error", row, detail=detail)
        fallback = _try_direct_pdf_fallback(workspace, row, session, start_url, timeout, min_bytes)
        if fallback is not None:
            return fallback
        return workspace.update_row(row["record_key"], status="failed", state_detail=detail, last_error=str(exc)[:500])
    article_url = response.url or start_url
    resolved_publisher = detect_publisher(row.get("doi", ""), article_url, row.get("journal", ""))
    if resolved_publisher != row.get("publisher", "generic"):
        row = workspace.update_row(
            row["record_key"],
            publisher=resolved_publisher,
            article_url=redact_url(article_url),
            state_detail="publisher_updated_from_resolved_host",
        )
    if _response_is_pdf(response, min_bytes):
        return _save_success(workspace, row, response.content, article_url, response.url)
    body = response.text[: int(workspace.config["download"].get("max_html_bytes", 2097152))]
    page_state = classify_page(article_url, "", body, response.headers.get("Content-Type", ""))
    state = str(page_state["state"])
    if response.status_code == 404 or state == "not_found":
        fallback = _try_direct_pdf_fallback(workspace, row, session, article_url, timeout, min_bytes)
        if fallback is not None:
            return fallback
        return workspace.update_row(row["record_key"], status="not_found", state_detail="http_404_or_not_found", article_url=redact_url(article_url), last_error="")
    if state in ("login", "challenge", "cookie_auth_missing", "daily_limit"):
        fallback = _try_direct_pdf_fallback(workspace, row, session, article_url, timeout, min_bytes)
        if fallback is not None:
            return fallback
        return workspace.update_row(
            row["record_key"],
            status=state,
            state_detail=",".join(page_state.get("signals", []))[:500],
            article_url=redact_url(article_url),
            last_error="",
        )
    candidates = extract_pdf_candidates(body, article_url, publisher=row.get("publisher", "generic"))
    if row.get("publisher") == "wiley" and row.get("doi"):
        wiley_direct = "https://onlinelibrary.wiley.com/doi/pdfdirect/%s?download=true" % row["doi"]
        candidates.insert(
            0,
            {
                "href": wiley_direct,
                "text": "download pdf",
                "rel": "",
                "type": "application/pdf",
                "source": "publisher_pdfdirect",
                "score": 220,
            },
        )
    attempted_urls = []
    for candidate in candidates[:max_candidates]:
        if int(candidate.get("score", 0)) <= 0:
            continue
        pdf_url = str(candidate["href"])
        attempted_urls.append(redact_url(pdf_url))
        try:
            validate_candidate_url(pdf_url, article_url, row.get("publisher", "generic"))
            pdf_response = safe_get(
                session,
                pdf_url,
                timeout=timeout,
                headers={"Accept": "application/pdf,*/*;q=0.8", "Referer": redact_url(article_url)},
                max_bytes=int(workspace.config["download"].get("max_pdf_bytes", 157286400)),
                allowed_hosts=candidate_allowed_hosts(article_url, row.get("publisher", "generic")),
            )
        except Exception:
            continue
        if _response_is_pdf(pdf_response, min_bytes):
            return _save_success(workspace, row, pdf_response.content, article_url, pdf_response.url or pdf_url)
        candidate_state = classify_page(pdf_response.url or pdf_url, "", pdf_response.text[:200000], pdf_response.headers.get("Content-Type", ""))
        if candidate_state["state"] in ("login", "challenge", "cookie_auth_missing", "daily_limit"):
            fallback = _try_direct_pdf_fallback(workspace, row, session, article_url, timeout, min_bytes)
            if fallback is not None:
                return fallback
            return workspace.update_row(
                row["record_key"],
                status=str(candidate_state["state"]),
                state_detail=",".join(candidate_state.get("signals", []))[:500],
                article_url=redact_url(article_url),
                pdf_url=redact_url(pdf_url),
                last_error="",
            )
    fallback = _try_direct_pdf_fallback(workspace, row, session, article_url, timeout, min_bytes)
    if fallback is not None:
        return fallback
    detail = "article_page_no_verified_pdf"
    if response.status_code in (401, 403):
        detail = "http_%s_browser_needed" % response.status_code
    workspace.log_event("browser_needed", row, article_url=redact_url(article_url), candidate_count=len(candidates))
    return workspace.update_row(
        row["record_key"],
        status="browser_needed",
        state_detail=detail,
        article_url=redact_url(article_url),
        last_error=";".join(unique_preserve(attempted_urls))[:500],
    )


def run_fast(workspace: Workspace, limit: int = 0) -> Dict[str, object]:
    # browser_needed is deliberately not retried by HTTP. Once the fast path
    # is exhausted, records remain eligible for browser recovery.
    candidates = workspace.selected_rows(statuses=("pending", "failed"))
    max_attempts = int(workspace.config["download"].get("max_attempts", 3))
    exhausted = [row for row in candidates if int(row.get("attempts_fast") or 0) >= max_attempts]
    for row in exhausted:
        if row.get("direct_pdf_url") and not row.get("doi"):
            workspace.update_row(
                row["record_key"],
                status="access_denied",
                state_detail="direct_pdf_fast_attempt_ceiling:no_doi_browser_route",
            )
        else:
            workspace.update_row(row["record_key"], status="browser_needed", state_detail="fast_attempt_ceiling")
    candidates = [row for row in candidates if int(row.get("attempts_fast") or 0) < max_attempts]
    candidates = publisher_mixed_rows(candidates)
    if limit > 0:
        candidates = candidates[:limit]
    session = make_session(workspace.config)
    before = workspace.write_summary()
    delay_range = workspace.config["download"].get("delay_seconds", [1.5, 4.0])
    for index, row in enumerate(candidates):
        download_one_http(workspace, row, session=session)
        if index + 1 < len(candidates):
            low, high = float(delay_range[0]), float(delay_range[1])
            if high > 0:
                time.sleep(random.uniform(max(0.0, low), max(low, high)))
    workspace.write_progress("fast_finished", processed=len(candidates))
    after = workspace.write_summary()
    workspace.write_action_required()
    return {"processed": len(candidates), "before": before, "after": after}
