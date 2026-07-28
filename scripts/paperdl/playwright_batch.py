from __future__ import annotations

import base64
import json
import os
import random
import re
import shutil
import socket
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse, urlunsplit

from .auto_verification import attempt_visible_verification
from .browser_session import (
    assert_source_browser_closed,
    launch_cdp_browser,
    validate_live_edge_session,
    validate_login_confirmation,
)
from .dom_pdf_candidates import ARTICLE_PDF, FETCH_URL, VIEWER_DOWNLOAD, normalize_candidate, select_candidate
from .manual_browser import detect_edge_executable
from .nature_page_signals import NATURE_CHALLENGE_SELECTORS
from .net import validate_candidate_url, validate_public_http_url
from .publishers import classify_page, detect_publisher
from .util import atomic_write_json, is_pdf_file, read_json, redact_text, redact_url, resolve_within, safe_filename, timestamp_slug, utc_now
from .visible_ui import import_visible_pdf, visible_plan
from .workspace import Workspace


COOKIE_LABELS = ("accept all", "accept cookies", "allow cookies", "allow all", "agree", "i agree", "全部接受", "接受全部", "同意")
EXPLICIT_COOKIE_LABELS = ("accept cookies", "allow cookies")
COOKIE_CONTEXT_MARKERS = ("cookie", "privacy", "consent", "tracking", "隐私", "私隱")
NEGATIVE_LABELS = (
    "citation",
    "supplementary",
    "supporting information",
    "full issue",
    "download all",
    "figures",
    "export",
    "references",
    "permissions",
    "get rights",
)
PUBLISHER_DOMAINS = {
    "oup": ("oup.com", "academic.oup.com", "silverchair.com"),
    "rsc": ("rsc.org", "pubs.rsc.org"),
    "wiley": ("wiley.com", "onlinelibrary.wiley.com"),
    "pnas": ("pnas.org",),
    "acs": ("acs.org", "pubs.acs.org"),
    "elsevier": ("elsevier.com", "sciencedirect.com", "www.sciencedirect.com"),
    "mdpi": ("mdpi.com",),
    "springer-like": ("springer.com", "link.springer.com", "nature.com", "www.nature.com"),
    "sciopen": ("sciopen.com",),
    "taylor-francis": ("tandfonline.com",),
    "frontiers": ("frontiersin.org",),
    "iop": ("iop.org", "iopscience.iop.org"),
    "ieee": ("ieee.org", "ieeexplore.ieee.org"),
    "cnki": ("cnki.net", "cnki.com.cn"),
}


class PlaywrightBatchError(RuntimeError):
    pass


class NoRunnableRecordsError(PlaywrightBatchError):
    """The selected browser queue has no runnable publisher record."""


_ACTIVE_PRIVATE_PROCESSES = set()
_IN_PAGE_FETCH_FALLBACK = object()
_RETAINED_TARGET_FIELD = "_paperdl_retained_target_id"
DEFAULT_CHALLENGE_CHECKPOINTS = (90,)
_RNG = random.SystemRandom()
_SCIENCEDIRECT_ARTICLE_PII_RE = re.compile(
    r"/science/article/pii/([a-z0-9]+)",
    re.IGNORECASE,
)
_SCIENCEDIRECT_ANY_PII_RE = re.compile(
    r"(?:/pii/|1-s2\.0-)([a-z0-9]+)",
    re.IGNORECASE,
)
_CHROMIUM_PDF_VIEWER_PREFIX = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/"
_RETAINED_BLOCKED_STATES = {
    "challenge",
    "login",
    "cookie_auth_missing",
    "daily_limit",
}
_PERSISTABLE_NONORDINARY_STATES = _RETAINED_BLOCKED_STATES | {
    "access_denied",
    "not_found",
}
_ELSEVIER_PERMISSION_RETRY_MAX = 3
_ELSEVIER_PERMISSION_RETRY_RE = re.compile(
    r"^elsevier_permission_retry_pending_(\d+)_of_3(?:[:]|$)"
)


def _page_target_id(context, page) -> str:
    try:
        session = context.new_cdp_session(page)
        try:
            payload = session.send("Target.getTargetInfo")
            return str(payload.get("targetInfo", {}).get("targetId", ""))
        finally:
            session.detach()
    except Exception:
        return ""


def _page_is_closed(page) -> bool:
    try:
        return bool(page.is_closed())
    except Exception:
        return False


def _result_requires_retained_page(result: Mapping[str, Any]) -> bool:
    status = str((result or {}).get("status", ""))
    return status in _RETAINED_BLOCKED_STATES | {"page_confirmation_needed"}


def _persistent_probe_status(
    state: Any,
    fallback: str = "page_confirmation_needed",
) -> str:
    """Keep operational stop states distinct from ambiguous manual review."""

    normalized = str(state or "unknown")
    return normalized if normalized in _PERSISTABLE_NONORDINARY_STATES else fallback


def _permission_retry_round(value: Mapping[str, Any]) -> int:
    if str(value.get("publisher", "")).strip().lower() != "elsevier":
        return 0
    matched = _ELSEVIER_PERMISSION_RETRY_RE.match(
        str(value.get("state_detail", "")).strip()
    )
    if not matched:
        return 0
    return min(_ELSEVIER_PERMISSION_RETRY_MAX, max(1, int(matched.group(1))))


def _is_elsevier_permission_retry(value: Mapping[str, Any]) -> bool:
    return _permission_retry_round(value) > 0


def _apply_elsevier_permission_recovery(
    workspace: Workspace,
    row: Mapping[str, str],
    result: Mapping[str, str],
) -> Dict[str, str]:
    if (
        str(result.get("status", "")).strip().lower() != "access_denied"
        or str(row.get("publisher", "")).strip().lower() != "elsevier"
    ):
        return dict(result)
    current_round = _permission_retry_round(row)
    evidence = str(result.get("state_detail", "")).strip()
    if current_round >= _ELSEVIER_PERMISSION_RETRY_MAX:
        detail = "elsevier_manual_download_required_after_permission_retry_3_of_3"
        if evidence:
            detail = "%s:%s" % (detail, evidence)
        updated = workspace.update_row(
            row["record_key"],
            status="access_denied",
            state_detail=detail[:500],
            last_error="",
        )
        workspace.log_event(
            "elsevier_permission_retry_exhausted",
            updated,
            retry_round=_ELSEVIER_PERMISSION_RETRY_MAX,
            next_action="manual_download_then_import_visible",
        )
        return updated
    next_round = current_round + 1
    detail = "elsevier_permission_retry_pending_%s_of_3" % next_round
    if evidence:
        detail = "%s:%s" % (detail, evidence)
    updated = workspace.update_row(
        row["record_key"],
        status="browser_needed",
        state_detail=detail[:500],
        last_error="",
    )
    workspace.log_event(
        "elsevier_permission_retry_scheduled",
        updated,
        retry_round=next_round,
        after_other_accessible_records=True,
        requires_full_page_reopen=True,
    )
    return updated


def _close_resolved_page(page) -> None:
    if page is None or _page_is_closed(page):
        return
    try:
        page.close()
    except Exception:
        pass


def _sleep_open_stagger() -> None:
    time.sleep(_RNG.uniform(0.8, 4.8))


def _start_trusted_doi_navigation(context, page, doi: str) -> bool:
    """Start one manifest DOI navigation without waiting on publisher I/O."""

    normalized = str(doi or "").strip()
    if not normalized or any(ord(character) <= 32 for character in normalized):
        return False
    session = None
    try:
        session = context.new_cdp_session(page)
        result = session.send(
            "Page.navigate",
            {"url": "https://doi.org/%s" % normalized},
        )
        return not str((result or {}).get("errorText", "")).strip()
    except Exception:
        return False
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass


def _build_retained_page_map(
    context,
    row_pages: Sequence[Tuple[Mapping[str, str], Any]],
    retained_record_ids: Iterable[str],
    replacement_target_ids: Optional[Mapping[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Map only unresolved records, rebuilding an owned DOI target when needed."""
    retained = {str(value) for value in retained_record_ids if str(value)}
    if not retained:
        return []
    replacements = dict(replacement_target_ids or {})
    mappings: List[Dict[str, Any]] = []
    mapped = set()
    for row, original_page in row_pages:
        record_id = str(row.get("record_id", ""))
        if record_id not in retained:
            continue
        live_pages = list(context.pages)
        page = original_page if original_page in live_pages and not _page_is_closed(original_page) else None
        replacement_target_id = str(replacements.get(record_id, ""))
        if page is None and replacement_target_id:
            for candidate in live_pages:
                if not _page_is_closed(candidate) and _page_target_id(context, candidate) == replacement_target_id:
                    page = candidate
                    break
        target_id = _page_target_id(context, page) if page is not None else ""
        if page is None or not target_id:
            doi = str(row.get("doi", "")).strip()
            if not doi:
                raise PlaywrightBatchError("An unresolved browser record has no DOI for target reconstruction")
            page = context.new_page()
            try:
                page.goto("https://doi.org/%s" % doi, wait_until="commit", timeout=30000)
            except Exception:
                pass
            target_id = _page_target_id(context, page)
            if not target_id or page not in list(context.pages) or _page_is_closed(page):
                raise PlaywrightBatchError("A retained browser page could not be assigned a live CDP target")
        live_pages = list(context.pages)
        if page not in live_pages or _page_is_closed(page):
            raise PlaywrightBatchError("A retained browser page closed before session ownership was recorded")
        mappings.append(
            {
                "record_id": record_id,
                "page_index": live_pages.index(page),
                "target_id": target_id,
            }
        )
        mapped.add(record_id)
    if mapped != retained:
        raise PlaywrightBatchError("The retained session does not cover every unresolved browser record")
    return mappings


def _resume_page_for_row(
    pages,
    row: Mapping[str, str],
    recorded_index: int,
    recorded_target_id: str = "",
    live_target_ids: Optional[Mapping[str, Any]] = None,
):
    """Prefer live DOI/host evidence over an index that can shift after a PDF navigation."""
    if recorded_target_id:
        return (live_target_ids or {}).get(recorded_target_id)
    doi = _normal(row.get("doi", ""))
    doi_matches = [page for page in pages if doi and doi in _normal(page.url)]
    if len(doi_matches) == 1:
        return doi_matches[0]
    publisher = _normal(row.get("publisher", "generic"))
    suffixes = PUBLISHER_DOMAINS.get(publisher, ())
    host_matches = [
        page
        for page in pages
        if any(
            (urlparse(page.url).hostname or "").lower().rstrip(".").endswith(suffix)
            for suffix in suffixes
        )
    ]
    if len(host_matches) == 1:
        return host_matches[0]
    nonblank = [page for page in pages if page.url != "about:blank"]
    if len(nonblank) == 1:
        return nonblank[0]
    return None


def _validated_resume_session(session: Mapping[str, Any]) -> Tuple[str, List[Mapping[str, Any]]]:
    if session.get("schema_version") != 1:
        raise PlaywrightBatchError("Unsupported Playwright batch session schema")
    if session.get("mode") != "paper_fast_first_nature_dom_fused_playwright_batch":
        raise PlaywrightBatchError("Playwright batch session mode is not resumable")
    if session.get("session_retained") is not True:
        raise PlaywrightBatchError("The recorded private Chromium session is not retained")
    endpoint = str(session.get("chromium_cdp_endpoint", ""))
    try:
        parsed = urlparse(endpoint)
        port = parsed.port
    except ValueError as exc:
        raise PlaywrightBatchError("The recorded CDP endpoint is invalid") from exc
    if (
        parsed.scheme.lower() != "http"
        or parsed.hostname != "127.0.0.1"
        or not port
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise PlaywrightBatchError("Resume accepts only a bare loopback HTTP CDP endpoint")
    pid = session.get("chromium_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise PlaywrightBatchError("The recorded private Chromium PID is invalid")
    page_map = session.get("pages", [])
    if not isinstance(page_map, list) or (not page_map and session.get("requires_user") is not False):
        raise PlaywrightBatchError("The retained session has no page ownership map")
    if any(not isinstance(item, Mapping) or not str(item.get("target_id", "")) for item in page_map):
        raise PlaywrightBatchError("The retained session is missing CDP target ownership IDs")
    return endpoint, page_map


def _validated_warm_private_session(session: Mapping[str, Any]) -> str:
    endpoint, _ = _validated_resume_session(session)
    return endpoint


def _retained_record_ids(session: Mapping[str, Any]) -> set:
    return {
        str(item.get("record_id", ""))
        for item in session.get("pages", [])
        if isinstance(item, Mapping) and str(item.get("record_id", ""))
    }


def _selection_retained_ownership(
    session: Mapping[str, Any],
    requested_ids: Optional[Iterable[str]],
) -> Tuple[int, set, bool]:
    """Release dead target slots before selecting work for a profile restart."""

    retained_ids = _retained_record_ids(session)
    pid = session.get("chromium_pid")
    stopped_profile_recovery = bool(
        isinstance(pid, int)
        and not isinstance(pid, bool)
        and pid > 0
        and not _pid_is_running(pid)
    )
    if stopped_profile_recovery:
        return 0, set(), True
    return len(retained_ids), retained_ids, False


def _available_batch_slots(batch_size: int, retained_count: int) -> int:
    """Keep the live browser at the five-page ceiling, including retained gates."""

    ceiling = max(1, min(5, int(batch_size)))
    return max(0, ceiling - max(0, int(retained_count)))


def _merge_retained_page_maps(
    existing: Sequence[Mapping[str, Any]],
    added: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Append newly retained targets without replacing existing ownership."""
    merged: List[Dict[str, Any]] = []
    record_ids = set()
    target_ids = set()
    for item in list(existing) + list(added):
        record_id = str(item.get("record_id", ""))
        target_id = str(item.get("target_id", ""))
        if not record_id or not target_id:
            raise PlaywrightBatchError("A retained page map entry is missing ownership data")
        if record_id in record_ids or target_id in target_ids:
            raise PlaywrightBatchError("A retained page map cannot overwrite existing ownership")
        merged.append(dict(item))
        record_ids.add(record_id)
        target_ids.add(target_id)
    return merged


def _close_new_retained_targets(
    context,
    page_map: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Close deferred continuation targets, retaining only close failures."""
    live_targets = {
        _page_target_id(context, page): page
        for page in context.pages
        if not _page_is_closed(page)
    }
    for item in page_map:
        page = live_targets.get(str(item.get("target_id", "")))
        if page is not None:
            _close_resolved_page(page)
    remaining_targets = {
        _page_target_id(context, page)
        for page in context.pages
        if not _page_is_closed(page)
    }
    return [
        dict(item)
        for item in page_map
        if str(item.get("target_id", "")) in remaining_targets
    ]


def _checkpoint_retained_record_ids(
    rows: Iterable[Mapping[str, str]],
    processed_record_keys: Iterable[str],
    manifest_rows: Mapping[str, Mapping[str, str]],
) -> set:
    processed = {str(value) for value in processed_record_keys}
    retained_statuses = {
        "challenge",
        "login",
        "cookie_auth_missing",
        "daily_limit",
        "page_confirmation_needed",
    }
    return {
        str(row.get("record_id", ""))
        for row in rows
        if str(row.get("record_key", "")) not in processed
        or str(manifest_rows.get(str(row.get("record_key", "")), {}).get("status", ""))
        in retained_statuses
    }


def _selection_phase_defer_ids(
    selected_items: Sequence[Mapping[str, Any]],
    requested_ids: Optional[Iterable[str]],
    continuation: bool,
) -> set:
    """Return only automatic ordinary records eligible for continuation defer."""
    if not continuation or any(str(value).strip() for value in (requested_ids or ())):
        return set()
    automatic = {"pending", "failed", "browser_needed", "retry_exhausted"}
    return {
        str(item.get("record_id", ""))
        for item in selected_items
        if str(item.get("status", "")) in automatic and str(item.get("record_id", ""))
    }


def _retained_challenge_record_ids(
    manifest_rows: Iterable[Mapping[str, str]],
) -> set:
    """Keep real challenge targets for user verification between batches."""

    return {
        str(row.get("record_id", ""))
        for row in manifest_rows
        if str(row.get("status", "")) == "challenge"
        and str(row.get("record_id", ""))
    }


def _partition_retained_metadata(
    entries: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    blocked_states = _RETAINED_BLOCKED_STATES
    blocked: List[Dict[str, Any]] = []
    manual: List[Dict[str, Any]] = []
    for item in entries:
        state = str(item.get("state", ""))
        if state in blocked_states:
            blocked.append(dict(item))
        else:
            normalized = dict(item)
            if state and state != "page_confirmation_needed":
                normalized["observed_state"] = state
            normalized["state"] = "page_confirmation_needed"
            manual.append(normalized)
    return blocked, manual


def _daily_limit_publishers(
    entries: Iterable[Mapping[str, Any]],
    manifest_rows: Iterable[Mapping[str, str]],
) -> set:
    """Return normalized publishers represented by retained daily-limit pages."""

    limited_ids = {
        str(item.get("record_id", ""))
        for item in entries
        if str(item.get("state", "")) == "daily_limit"
        and str(item.get("record_id", ""))
    }
    return {
        str(row.get("publisher", "generic")).strip().lower() or "generic"
        for row in manifest_rows
        if str(row.get("record_id", "")) in limited_ids
    }


def _release_daily_limit_rows_after_sentinel(
    workspace: Workspace,
    sentinel_record_ids: Iterable[str],
    row: Mapping[str, str],
    result: Mapping[str, Any],
) -> List[str]:
    """Requeue same-publisher pauses only after a stopped-profile sentinel downloads."""

    record_id = str(row.get("record_id", ""))
    if (
        record_id not in {str(value) for value in sentinel_record_ids}
        or str(result.get("status", "")) != "downloaded"
    ):
        return []
    publisher = str(row.get("publisher", "generic")).strip().lower() or "generic"
    released: List[str] = []
    for candidate in workspace.load_manifest():
        candidate_id = str(candidate.get("record_id", ""))
        if (
            candidate_id == record_id
            or str(candidate.get("status", "")) != "daily_limit"
            or (str(candidate.get("publisher", "generic")).strip().lower() or "generic")
            != publisher
        ):
            continue
        workspace.update_row(
            candidate["record_key"],
            status="browser_needed",
            state_detail="publisher_daily_limit_reset_confirmed:%s" % record_id,
            last_error="",
        )
        released.append(candidate_id)
    if released:
        workspace.log_event(
            "publisher_daily_limit_reset_confirmed",
            row,
            publisher=publisher,
            released_record_ids=sorted(released),
        )
    return sorted(released)


def _normalize_prior_retained_metadata(
    session: Mapping[str, Any],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    page_ids = [
        str(item.get("record_id", ""))
        for item in session.get("pages", [])
        if isinstance(item, Mapping) and str(item.get("record_id", ""))
    ]
    raw_entries = list(session.get("still_blocked", [])) + list(
        session.get("manual_review", [])
    )
    by_record: Dict[str, Mapping[str, Any]] = {}
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        record_id = str(item.get("record_id", ""))
        if record_id in page_ids and record_id not in by_record:
            by_record[record_id] = item
    owned_entries = [
        dict(by_record.get(record_id, {"record_id": record_id, "state": "page_confirmation_needed"}))
        for record_id in page_ids
    ]
    return _partition_retained_metadata(owned_entries)


def _validate_retained_metadata_coverage(
    page_map: Sequence[Mapping[str, Any]],
    blocked: Sequence[Mapping[str, Any]],
    manual: Sequence[Mapping[str, Any]],
) -> None:
    page_ids = {str(item.get("record_id", "")) for item in page_map}
    blocked_ids = {str(item.get("record_id", "")) for item in blocked}
    manual_ids = {str(item.get("record_id", "")) for item in manual}
    if blocked_ids & manual_ids or page_ids != blocked_ids | manual_ids:
        raise PlaywrightBatchError(
            "Retained page ownership must match blocked and manual-review metadata"
        )


def _auto_verification_enabled(workspace: Workspace) -> bool:
    config = getattr(workspace, "config", {}) or {}
    policy = config.get("policy", {}) if isinstance(config, Mapping) else {}
    return bool(
        policy.get("auto_verification_before_handoff")
        and not policy.get("manual_challenge_only")
        and int(policy.get("challenge_auto_attempts", 0) or 0) > 0
    )


def _challenge_auto_attempts(workspace: Workspace) -> int:
    try:
        config = getattr(workspace, "config", {}) or {}
        policy = config.get("policy", {}) if isinstance(config, Mapping) else {}
        return max(0, min(2, int(policy.get("challenge_auto_attempts", 0) or 0)))
    except (TypeError, ValueError):
        return 0


def _retain_private_chromium_enabled(workspace: Workspace) -> bool:
    config = getattr(workspace, "config", {}) or {}
    browser = config.get("browser", {}) if isinstance(config, Mapping) else {}
    return bool(browser.get("retain_private_chromium", False))


def _maybe_auto_verify_challenge(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    probe: Mapping[str, Any],
    checkpoint: str,
) -> Dict[str, Any]:
    if str(row.get("publisher", "")).strip().lower() == "elsevier":
        return dict(probe)
    if probe.get("state") != "challenge" or not _auto_verification_enabled(workspace):
        return dict(probe)
    result = attempt_visible_verification(
        page,
        probe,
        _probe,
        max_attempts=_challenge_auto_attempts(workspace),
    )
    if not result.get("attempted"):
        return dict(result.get("probe") or probe)
    updated_probe = dict(result.get("probe") or probe)
    methods = [str(value) for value in result.get("methods", [])][:4]
    workspace.log_event(
        "playwright_auto_verification",
        row,
        checkpoint=checkpoint,
        passed=bool(result.get("passed")),
        methods=methods,
        state_after=str(updated_probe.get("state", "unknown")),
    )
    _save_page_probe(
        workspace,
        row,
        "%s_auto_verification" % checkpoint,
        page,
        updated_probe,
    )
    if updated_probe.get("state") == "challenge":
        updated_probe["signals"] = ["auto_verification_failed"] + [
            str(value) for value in updated_probe.get("signals", [])
        ][:7]
        workspace.update_row(
            row["record_key"],
            status="challenge",
            state_detail=("auto_verification_failed:" + ",".join(methods))[:500],
            last_error="",
        )
    return updated_probe


def _normal(value: object) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip().lower()


def _cookie_context_text(control) -> str:
    try:
        value = control.evaluate(
            """element => {
              let node = element;
              for (let depth = 0; node && depth < 6; depth += 1, node = node.parentElement) {
                const attrs = [node.id || '', String(node.className || ''),
                  node.getAttribute && (node.getAttribute('role') || ''),
                  node.getAttribute && (node.getAttribute('aria-label') || '')].join(' ');
                const text = String(node.innerText || '').slice(0, 2000);
                const evidence = (attrs + ' ' + text).slice(0, 2500);
                if (/cookie|privacy|consent|tracking|隐私|私隱/i.test(evidence)) return evidence;
              }
              return '';
            }"""
        )
    except Exception:
        return ""
    return _normal(value)[:2500]


def _cookie_control_has_context(label: str, control) -> bool:
    if any(marker in label for marker in EXPLICIT_COOKIE_LABELS):
        return True
    context = _cookie_context_text(control)
    return any(marker in context for marker in COOKIE_CONTEXT_MARKERS)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_cdp(port: int, timeout_seconds: int = 30) -> str:
    endpoint = "http://127.0.0.1:%s" % port
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(endpoint + "/json/version", timeout=2) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if payload.get("webSocketDebuggerUrl"):
                return endpoint
        except Exception:
            time.sleep(0.25)
    raise PlaywrightBatchError("The locally launched browser did not expose its loopback CDP endpoint")


def _managed_profile(workspace: Workspace) -> Path:
    # First launch gets a dedicated profile.  Retained-session restarts reuse
    # this exact path after the recorded PID has exited, so browser-owned
    # cookies/local storage survive without exporting their values.
    profile = resolve_within(workspace.root, "_private_runtime/playwright_chromium_profile_%s" % timestamp_slug())
    profile.mkdir(parents=True, exist_ok=True)
    return profile


def _profile_relative_path(workspace: Workspace, profile: Path) -> str:
    root = workspace.root.resolve()
    private_root = resolve_within(root, "_private_runtime")
    resolved = Path(profile).resolve()
    try:
        resolved.relative_to(private_root)
        relative = resolved.relative_to(root)
    except ValueError as exc:
        raise PlaywrightBatchError("Private Chromium profile must remain under workspace _private_runtime") from exc
    return relative.as_posix()


def _validated_retained_profile(workspace: Workspace, session: Mapping[str, Any]) -> Tuple[Path, str]:
    relative = str(session.get("chromium_profile_root", "")).strip()
    if not relative:
        raise PlaywrightBatchError(
            "The stopped retained Chromium has no recorded profile path; inspect and migrate the legacy session before restart"
        )
    if Path(relative).is_absolute():
        raise PlaywrightBatchError("Retained Chromium profile must be recorded as a workspace-relative path")
    try:
        profile = resolve_within(workspace.root, relative)
        canonical_relative = _profile_relative_path(workspace, profile)
    except (OSError, RuntimeError, ValueError) as exc:
        raise PlaywrightBatchError("The retained Chromium profile path is invalid") from exc
    if not profile.is_dir():
        raise PlaywrightBatchError("The retained Chromium profile directory no longer exists")
    return profile, canonical_relative


def _select_representatives(
    workspace: Workspace,
    batch_size: int,
    ids: Optional[Iterable[str]],
    publishers: Optional[Iterable[str]],
    include_elsevier: bool,
    excluded_record_ids: Iterable[str] = (),
    excluded_publishers: Iterable[str] = (),
) -> List[Dict[str, Any]]:
    plan = visible_plan(workspace, limit=0, ids=ids, publishers=publishers, include_elsevier=include_elsevier)
    requested = {str(value).strip() for value in (ids or []) if str(value).strip()}
    excluded = {str(value) for value in excluded_record_ids if str(value)}
    excluded_publisher_names = {
        str(value).strip().lower()
        for value in excluded_publishers
        if str(value).strip()
    }
    available = [
        dict(item)
        for item in plan.get("items", [])
        if str(item.get("record_id", "")) not in excluded
    ]
    if not requested:
        available = [
            item
            for item in available
            if str(item.get("status", "")) != "daily_limit"
            and (str(item.get("publisher", "generic")).strip().lower() or "generic")
            not in excluded_publisher_names
        ]
        deferred = {
            "challenge",
            "login",
            "cookie_auth_missing",
            "page_confirmation_needed",
        }
        nonhuman = [
            item for item in available if str(item.get("status", "")) not in deferred
        ]
        ordinary = [
            item for item in nonhuman if not _is_elsevier_permission_retry(item)
        ]
        permission_retries = [
            item for item in nonhuman if _is_elsevier_permission_retry(item)
        ]
        # An Elsevier entitlement denial is retried only after all other
        # ordinary records have used their available routes.  Human-retained
        # gates stay behind this autonomous retry lane.
        available = ordinary or permission_retries or available
    limit = max(1, min(5, int(batch_size)))
    selected: List[Dict[str, Any]] = []
    if requested:
        selected = available[:limit]
    else:
        # First diversify publishers, then fill the remaining channels.  A
        # single-publisher backlog can therefore still use all five pages.
        seen = set()
        for item in available:
            publisher = str(item.get("publisher", "generic"))
            if publisher in seen:
                continue
            seen.add(publisher)
            selected.append(item)
            if len(selected) >= limit:
                break
        selected_ids = {item.get("record_id") for item in selected}
        if len(selected) < limit:
            for item in available:
                if item.get("record_id") in selected_ids:
                    continue
                selected.append(item)
                if len(selected) >= limit:
                    break
    if not selected:
        raise NoRunnableRecordsError("No confirmed publisher records are available for the Playwright batch")
    return selected


def _allowed_cookie(
    cookie: Mapping[str, Any],
    publishers: Iterable[str],
    record_hosts: Iterable[str] = (),
) -> bool:
    domain = _normal(cookie.get("domain", "")).lstrip(".")
    allowed = {"doi.org"}
    for publisher in publishers:
        allowed.update(PUBLISHER_DOMAINS.get(str(publisher), ()))
    for host in record_hosts:
        normalized = (urlparse(str(host)).hostname or str(host)).lower().strip(".")
        if normalized:
            allowed.add(normalized)
    return any(
        domain == suffix
        or domain.endswith("." + suffix)
        or (domain.count(".") >= 1 and suffix.endswith("." + domain))
        for suffix in allowed
    )


def _cookie_scope_urls(publishers: Iterable[str], record_urls: Iterable[str]) -> List[str]:
    domains = {"doi.org"}
    for publisher in publishers:
        domains.update(PUBLISHER_DOMAINS.get(str(publisher), ()))
    urls = {"https://%s/" % domain for domain in domains if domain}
    for value in record_urls:
        try:
            parsed = urlparse(str(value or ""))
            if parsed.scheme.lower() in ("http", "https") and parsed.hostname:
                urls.add(
                    urlunsplit(
                        (
                            parsed.scheme.lower(),
                            parsed.hostname.lower(),
                            parsed.path or "/",
                            "",
                            "",
                        )
                    )
                )
        except ValueError:
            continue
    return sorted(urls)


def _authorized_record_cookie_urls(
    publishers: Sequence[str],
    record_urls: Sequence[str],
) -> List[str]:
    authorized = []
    for publisher, value in zip(publishers, record_urls):
        try:
            host = (urlparse(str(value or "")).hostname or "").lower().strip(".")
        except ValueError:
            continue
        if not host:
            continue
        known = PUBLISHER_DOMAINS.get(str(publisher), ())
        if not known or not any(host == suffix or host.endswith("." + suffix) for suffix in known):
            continue
        authorized.append(str(value))
    return authorized


def _edge_executable() -> str:
    executable = detect_edge_executable()
    if not executable:
        raise FileNotFoundError("Microsoft Edge is required for the source login session")
    return executable


def _stop_spawned_process(process) -> None:
    if process is None:
        return
    try:
        process.terminate()
        process.wait(timeout=10)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass


def _cdp_browser_pid(browser) -> int:
    try:
        session = browser.new_browser_cdp_session()
        try:
            payload = session.send("SystemInfo.getProcessInfo")
            for item in payload.get("processInfo", []):
                if item.get("type") == "browser":
                    return int(item.get("id", 0))
        finally:
            session.detach()
    except Exception:
        return 0
    return 0


def _connect_live_edge_cookie_context(playwright, live_session: Mapping[str, Any]):
    browser = playwright.chromium.connect_over_cdp(str(live_session["cdp_endpoint"]))
    expected_pid = int(live_session["browser_pid"])
    if _cdp_browser_pid(browser) != expected_pid:
        raise PlaywrightBatchError("Live Edge CDP PID did not match the confirmed login session")
    if len(browser.contexts) != 1:
        raise PlaywrightBatchError("Live Edge has an unexpected context layout")
    return browser, browser.contexts[0]


def _release_source_edge(edge_browser, edge_process, keep_source_open: bool) -> None:
    if keep_source_open:
        # sync_playwright teardown disconnects the CDP transport.  Calling
        # Browser.close here would terminate the user's still-running Edge.
        return
    if edge_browser is not None:
        try:
            edge_browser.close()
        except Exception:
            pass
    _stop_spawned_process(edge_process)


def _pid_is_running(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            kernel32.OpenProcess.restype = ctypes.c_void_p
            handle = kernel32.OpenProcess(0x1000, False, pid)
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return False
                return int(exit_code.value) == 259
            finally:
                kernel32.CloseHandle(handle)
        except (AttributeError, OSError, ValueError):
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def bind_stopped_retained_profile(workspace: Workspace, relative_profile: str) -> Dict[str, Any]:
    """One-time fail-closed migration for a legacy stopped private session."""
    session_path = workspace.root / "playwright_batch_session.json"
    session = read_json(session_path, {})
    _validated_resume_session(session)
    pid = int(session["chromium_pid"])
    if _pid_is_running(pid):
        raise PlaywrightBatchError(
            "Legacy profile binding is allowed only after the recorded private Chromium PID has exited"
        )
    _, canonical_relative = _validated_retained_profile(
        workspace,
        {"chromium_profile_root": str(relative_profile)},
    )
    existing = str(session.get("chromium_profile_root", "")).strip()
    if existing and existing != canonical_relative:
        raise PlaywrightBatchError("The retained session is already bound to a different private profile")
    payload = {
        **session,
        "chromium_profile_root": canonical_relative,
        "legacy_profile_bound_at": utc_now(),
    }
    atomic_write_json(session_path, payload)
    return payload


def _close_restarted_profile_tabs(context) -> None:
    """Remove crash-restored tabs before the ordinary queue reuses a profile."""
    for page in list(context.pages):
        if _page_is_closed(page) or str(getattr(page, "url", "")) == "about:blank":
            continue
        _close_resolved_page(page)
    if any(
        not _page_is_closed(page) and str(getattr(page, "url", "")) != "about:blank"
        for page in context.pages
    ):
        raise PlaywrightBatchError("A crash-restored private Chromium tab could not be closed safely")


def _reset_elsevier_permission_retry_pages(context) -> int:
    """Close every task article/PDF tab before an entitlement retry round."""

    live_pages = [page for page in list(context.pages) if not _page_is_closed(page)]
    blank_pages = [
        page
        for page in live_pages
        if str(getattr(page, "url", "") or "").strip().lower() == "about:blank"
    ]
    if blank_pages:
        anchor = blank_pages[0]
    else:
        anchor = context.new_page()
    closed = 0
    for page in list(context.pages):
        if page is anchor or _page_is_closed(page):
            continue
        _close_resolved_page(page)
        closed += 1
    remaining_nonblank = [
        page
        for page in list(context.pages)
        if not _page_is_closed(page)
        and str(getattr(page, "url", "") or "").strip().lower() != "about:blank"
    ]
    if remaining_nonblank:
        raise PlaywrightBatchError(
            "Elsevier permission retry requires every task article/PDF page to close"
        )
    return closed


def _close_connected_cdp_browser(browser, expected_pid: int, timeout_seconds: float = 10.0) -> None:
    live_pid = _cdp_browser_pid(browser)
    if not live_pid or live_pid != expected_pid:
        raise PlaywrightBatchError("Refusing to close a CDP browser whose PID does not match the retained session")
    try:
        session = browser.new_browser_cdp_session()
        try:
            session.send("Browser.close")
        finally:
            try:
                session.detach()
            except Exception:
                pass
    except Exception:
        # Browser.close commonly closes the transport before Playwright can
        # receive the response.  Process exit below is the decisive evidence.
        pass
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while _pid_is_running(expected_pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    if _pid_is_running(expected_pid):
        raise PlaywrightBatchError("Private Chromium did not exit after the CDP Browser.close request")


def _assert_no_live_retained_session(session_path: Path) -> None:
    """Never overwrite the recovery handle for an existing private browser."""
    session = read_json(session_path, {})
    if not isinstance(session, Mapping) or session.get("session_retained") is not True:
        return
    pid = session.get("chromium_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise PlaywrightBatchError(
            "A retained Playwright session is recorded with invalid ownership data; inspect it before starting a new batch"
        )
    if _pid_is_running(pid):
        raise PlaywrightBatchError(
            "A retained private Chromium session is still running; resume that session before starting a new batch"
        )


def _persist_resumed_session(
    session_path: Path,
    payload: Mapping[str, Any],
    browser,
    expected_pid: int,
) -> None:
    """Clear a retained endpoint only after the owned browser has exited."""
    if payload.get("session_retained") is not True:
        _close_connected_cdp_browser(browser, expected_pid)
    atomic_write_json(session_path, payload)


def _save_page_probe(workspace: Workspace, row: Mapping[str, str], checkpoint: str, page, probe: Mapping[str, Any]) -> None:
    filename = "%s_playwright_%s_%s.json" % (
        safe_filename(row.get("record_id", "row"), 24),
        safe_filename(checkpoint, 32),
        timestamp_slug(),
    )
    path = workspace.debug_dir / filename
    atomic_write_json(
        path,
        {
            "captured_at": utc_now(),
            "mode": "playwright_managed_chromium",
            "page_state": probe.get("state", "unknown"),
            "sub_state": probe.get("sub_state", ""),
            "signals": probe.get("signals", []),
            "title": redact_text(probe.get("title", ""))[:1000],
            "url": redact_url(probe.get("url", "")),
        },
    )
    try:
        page.screenshot(path=str(path.with_suffix(".png")), full_page=False)
    except Exception:
        pass


def _visible_nature_challenge_signals(frame) -> List[str]:
    """Collect visible Nature challenge markers without interacting with them."""
    signals: List[str] = []
    for signal_name, selector in NATURE_CHALLENGE_SELECTORS:
        try:
            matches = frame.locator(selector)
            count = min(8, matches.count())
        except Exception:
            continue
        for index in range(count):
            try:
                if matches.nth(index).is_visible():
                    signals.append("dom:%s" % signal_name)
                    break
            except Exception:
                continue
    return signals


def _frame_is_visible(page, frame) -> bool:
    """Return whether a child frame is visibly mounted in the page shell."""
    if frame is getattr(page, "main_frame", None):
        return True
    try:
        return bool(frame.frame_element().is_visible())
    except Exception:
        # If visibility cannot be inspected, preserve the existing fail-closed
        # behavior and keep the frame eligible as challenge evidence.
        return True


def _probe(page) -> Dict[str, Any]:
    try:
        body = page.locator("body").inner_text(timeout=8000)[:200000]
    except Exception:
        body = ""
    try:
        title = page.title()
    except Exception:
        title = ""
    frame_urls = []
    frame_texts = []
    frame_descriptors = []
    frame_challenge_signals = []
    nature_dom_signals = []
    child_nature_dom_signals = []
    visible_controls = []
    try:
        frames = list(page.frames)[:24]
    except Exception:
        frames = []
    for frame in frames:
        try:
            frame_urls.append(str(frame.url or "")[:2000])
            frame_visible = _frame_is_visible(page, frame)
            frame_dom_signals = (
                _visible_nature_challenge_signals(frame) if frame_visible else []
            )
            nature_dom_signals.extend(frame_dom_signals)
            if frame is not page.main_frame:
                child_nature_dom_signals.extend(frame_dom_signals)
                if not frame_visible:
                    continue
                frame_text = ""
                frame_title = ""
                try:
                    frame_text = frame.locator("body").inner_text(timeout=750)[:12000]
                    if frame_text:
                        frame_texts.append(frame_text)
                except Exception:
                    pass
                try:
                    frame_title = frame.title()[:500]
                    if frame_title:
                        frame_descriptors.append(frame_title)
                except Exception:
                    pass
                try:
                    if frame_visible:
                        frame_result = classify_page(
                            str(frame.url or ""),
                            frame_title,
                            frame_text,
                            content_type="",
                            frame_urls=(),
                            visible_controls=(),
                            dom_signals=frame_dom_signals,
                        )
                        if frame_result.get("state") == "challenge":
                            frame_challenge_signals.extend(
                                str(value) for value in frame_result.get("signals", [])
                            )
                except Exception:
                    pass
            try:
                frame_elements = frame.locator("iframe,frame")
                frame_count = min(24, frame_elements.count())
                for frame_index in range(frame_count):
                    element = frame_elements.nth(frame_index)
                    try:
                        if not element.is_visible():
                            continue
                    except Exception:
                        pass
                    descriptor = " ".join(
                        value
                        for value in (
                            element.get_attribute("title") or "",
                            element.get_attribute("aria-label") or "",
                            element.get_attribute("name") or "",
                        )
                        if value
                    )
                    if descriptor:
                        frame_descriptors.append(descriptor[:500])
                        descriptor_result = classify_page(
                            "",
                            descriptor[:500],
                            "",
                            content_type="",
                            frame_urls=(),
                            visible_controls=(),
                        )
                        if descriptor_result.get("state") == "challenge":
                            frame_challenge_signals.extend(
                                str(value) for value in descriptor_result.get("signals", [])
                            )
            except Exception:
                pass
            if len(visible_controls) >= 160:
                # Keep traversing later frames for their URL/body/title.  A
                # control-heavy publisher shell must not hide a challenge in
                # a later iframe merely because the control evidence budget
                # has already been exhausted.
                continue
            controls = frame.locator("a,button,input[type='button'],input[type='submit'],[role='button'],[role='link']")
            count = min(80, controls.count())
        except Exception:
            continue
        for index in range(count):
            locator = controls.nth(index)
            try:
                if not locator.is_visible() or not locator.is_enabled():
                    continue
                label = _normal(
                    locator.inner_text(timeout=500)
                    or locator.get_attribute("aria-label")
                    or locator.get_attribute("title")
                    or locator.get_attribute("value")
                )
            except Exception:
                continue
            if label:
                visible_controls.append(label[:240])
            if len(visible_controls) >= 160:
                break
    try:
        content_type = str(page.evaluate("() => document.contentType || ''") or "")
        embedded_pdf = bool(
            page.evaluate(
                "() => !!document.querySelector(\"embed[type*='pdf'],object[type*='pdf'],iframe[src*='.pdf'],iframe[src*='/pdf/']\")"
            )
        )
    except Exception:
        content_type = ""
        embedded_pdf = False
    remaining = max(0, 200000 - len(body))
    child_text = "\n".join(frame_texts + frame_descriptors)[:remaining]
    classifier_body = body + "\n" + child_text + (" pdf viewer page 1 of " if embedded_pdf else "")
    result = classify_page(
        page.url,
        title,
        classifier_body,
        content_type=content_type,
        frame_urls=frame_urls,
        visible_controls=visible_controls,
        dom_signals=list(dict.fromkeys(nature_dom_signals)),
    )
    if frame_challenge_signals:
        result = {
            "state": "challenge",
            "sub_state": "verification",
            "signals": ["child_frame_challenge"] + frame_challenge_signals[:7],
        }
    return {
        "state": str(result.get("state", "unknown")),
        "sub_state": str(result.get("sub_state", "")),
        "signals": [str(value) for value in result.get("signals", [])][:8],
        "title": title,
        "url": page.url,
        "content_type": content_type,
        "frame_urls": frame_urls,
        "frame_text_evidence_count": len(frame_texts),
        "frame_descriptor_count": len(frame_descriptors),
        "frame_challenge_count": len(frame_challenge_signals),
        "nature_dom_signals": list(dict.fromkeys(nature_dom_signals))[:16],
        "child_nature_dom_signal_count": len(set(child_nature_dom_signals)),
        "visible_controls": visible_controls,
        "embedded_pdf": embedded_pdf,
    }


def _frame_sequence(page):
    try:
        return list(page.frames)[:24]
    except Exception:
        return []


def _collect_pdf_candidates(page) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Collect bounded Nature-style DOM/meta evidence across frames.

    Playwright CSS locators pierce open shadow roots.  Closed shadow roots and
    cross-origin frame content remain fail-closed rather than triggering a
    coordinate click.
    """
    candidates: List[Dict[str, Any]] = []
    locators: Dict[str, Any] = {}
    seen_fingerprints = set()
    total_controls = 0

    def fingerprint(evidence: Mapping[str, Any]) -> Tuple[str, ...]:
        values = tuple(
            str(evidence.get(key, "")).strip().casefold()
            for key in ("text", "aria_label", "title", "href", "data_href", "data_url", "data_download_url")
        )
        # Responsive publisher shells often expose one hidden and one visible
        # copy of the same URL.  Preserve both so the standard merge stage can
        # carry forward the visible node and its valid bounding box.
        return values + (str(bool(evidence.get("visible"))),)

    def collect_control(frame, locator, candidate_id):
        try:
            visible = bool(locator.is_visible())
            enabled = bool(locator.is_enabled())
            bbox = locator.bounding_box() or {}
            evidence = {
                "candidate_id": candidate_id,
                "source": "nature_dom_control",
                "page_url": str(frame.url or page.url),
                "text": locator.inner_text(timeout=500)[:500],
                "aria_label": locator.get_attribute("aria-label") or "",
                "title": locator.get_attribute("title") or "",
                "href": locator.get_attribute("href") or "",
                "type": locator.get_attribute("type") or "",
                "rel": locator.get_attribute("rel") or "",
                "download": locator.get_attribute("download") or "",
                "value": locator.get_attribute("value") or "",
                "data_href": locator.get_attribute("data-href") or "",
                "data_url": locator.get_attribute("data-url") or "",
                "data_download_url": locator.get_attribute("data-download-url") or "",
                "data_pdf_url": locator.get_attribute("data-pdf-url") or "",
                "data_file_url": locator.get_attribute("data-file-url") or "",
                "data_track_action": locator.get_attribute("data-track-action") or "",
                "data_test": locator.get_attribute("data-test") or "",
                "tag": str(locator.evaluate("element => element.tagName.toLowerCase()") or ""),
                "role": locator.get_attribute("role") or "",
                "visible": visible,
                "enabled": enabled,
                "bbox": bbox,
            }
        except Exception:
            return False
        key = fingerprint(evidence)
        if key in seen_fingerprints:
            return False
        seen_fingerprints.add(key)
        candidates.append(evidence)
        locators[candidate_id] = locator
        return True

    def is_actionable_pdf_target(evidence: Mapping[str, Any]) -> bool:
        if not evidence.get("visible") or not evidence.get("enabled") or not evidence.get("bbox"):
            return False
        text = " ".join(
            str(evidence.get(key, ""))
            for key in ("text", "aria_label", "title", "href")
        ).casefold()
        if any(
            marker in text
            for marker in (
                "supporting information",
                "supplementary",
                "/doi/suppl/",
                "/suppl_file/",
                "_si_",
                "citation",
                "download slide",
                "figure",
            )
        ):
            return False
        return bool(
            re.search(r"(?:^|\s)(?:view|open|download)?\s*pdf(?:\s|$)", text)
            or re.search(r"/(?:article-pdf|doi/(?:pdf|epdf)|pdfdirect)/", text)
        )

    for frame_index, frame in enumerate(_frame_sequence(page)):
        # Publisher pages often put the primary PDF action after a long
        # navigation/figure control list.  Collect exact PDF routes first so
        # the bounded generic-control budget cannot hide them.
        pdf_control_groups = []
        try:
            pdf_control_groups.append(
                frame.locator(
                    "a[href*='/article-pdf/'],a[href*='/doi/pdf/'],a[href*='/doi/epdf/'],"
                    "a[href*='/pdfdirect/'],a[href$='.pdf'],a[aria-label*='pdf' i],"
                    "button[aria-label*='pdf' i],[title*='pdf' i]"
                )
            )
        except Exception:
            pass
        try:
            pdf_control_groups.append(
                frame.locator("a,button,[role='button'],[role='link']").filter(
                    has_text=re.compile(
                        r"^\s*(?:pdf|view\s+pdf|open\s+pdf|download\s+pdf|epdf)\s*$",
                        re.IGNORECASE,
                    )
                )
            )
        except Exception:
            pass
        frame_pdf_candidates = []
        for group_index, pdf_controls in enumerate(pdf_control_groups):
            try:
                pdf_count = min(64, pdf_controls.count())
            except Exception:
                continue
            for control_index in range(pdf_count):
                if total_controls >= 320:
                    break
                before = len(candidates)
                if collect_control(
                    frame,
                    pdf_controls.nth(control_index),
                    "frame_%02d_pdf_%02d_%03d" % (frame_index, group_index, control_index),
                ):
                    total_controls += 1
                    frame_pdf_candidates.extend(candidates[before:])
        try:
            if any(is_actionable_pdf_target(item) for item in frame_pdf_candidates):
                controls = None
                count = 0
            else:
                controls = frame.locator(
                    "a,button,input[type='button'],input[type='submit'],[role='button'],[role='link'],[role='menuitem']"
                )
                count = min(120, controls.count())
        except Exception:
            count = 0
        for control_index in range(count):
            if total_controls >= 320:
                break
            locator = controls.nth(control_index)
            if collect_control(frame, locator, "frame_%02d_control_%03d" % (frame_index, control_index)):
                total_controls += 1
        try:
            metadata = frame.locator(
                "meta[name='citation_pdf_url'],link[rel~='alternate'][type*='pdf'],embed[type*='pdf'],object[type*='pdf'],iframe[src*='.pdf'],iframe[src*='/pdf/']"
            )
            meta_count = min(32, metadata.count())
        except Exception:
            meta_count = 0
        for meta_index in range(meta_count):
            locator = metadata.nth(meta_index)
            try:
                tag = str(locator.evaluate("element => element.tagName.toLowerCase()") or "")
                candidate_url = (
                    locator.get_attribute("content")
                    or locator.get_attribute("href")
                    or locator.get_attribute("src")
                    or locator.get_attribute("data")
                    or ""
                )
                candidates.append(
                    {
                        "candidate_id": "frame_%02d_meta_%03d" % (frame_index, meta_index),
                        "source": "citation_pdf_url" if tag == "meta" else "nature_pdf_metadata",
                        "page_url": str(frame.url or page.url),
                        "candidate_url": candidate_url,
                        "type": locator.get_attribute("type") or ("application/pdf" if tag == "meta" else ""),
                        "rel": locator.get_attribute("rel") or "",
                        "tag": tag,
                        "visible": False,
                        "enabled": False,
                    }
                )
            except Exception:
                continue
    return candidates, locators


def _locator_for_selected(
    selected: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    locators: Mapping[str, Any],
    base_url: str,
):
    def pinned(locator, raw_candidate):
        """Pin and re-check the exact element selected from fresh evidence.

        Playwright locators are lazy.  Keeping only ``nth(index)`` would let a
        DOM reorder silently retarget the eventual click.  An ElementHandle
        stays bound to one node; detachment therefore fails closed.
        """
        try:
            handle = locator.element_handle(timeout=2000)
            if handle is None or not handle.is_visible() or not handle.is_enabled() or not handle.bounding_box():
                return None
            current = {
                "candidate_id": str(raw_candidate.get("candidate_id", "")),
                "source": str(raw_candidate.get("source", "nature_dom_control")),
                "page_url": str(raw_candidate.get("page_url", base_url)),
                "text": (handle.inner_text() or "")[:500],
                "aria_label": handle.get_attribute("aria-label") or "",
                "title": handle.get_attribute("title") or "",
                "href": handle.get_attribute("href") or "",
                "type": handle.get_attribute("type") or "",
                "rel": handle.get_attribute("rel") or "",
                "download": handle.get_attribute("download") or "",
                "value": handle.get_attribute("value") or "",
                "data_href": handle.get_attribute("data-href") or "",
                "data_url": handle.get_attribute("data-url") or "",
                "data_download_url": handle.get_attribute("data-download-url") or "",
                "data_pdf_url": handle.get_attribute("data-pdf-url") or "",
                "data_file_url": handle.get_attribute("data-file-url") or "",
                "data_track_action": handle.get_attribute("data-track-action") or "",
                "data_test": handle.get_attribute("data-test") or "",
                "tag": str(handle.evaluate("element => element.tagName.toLowerCase()") or ""),
                "role": handle.get_attribute("role") or "",
                "visible": True,
                "enabled": True,
                "bbox": handle.bounding_box() or {},
            }
            normalized = normalize_candidate(current, base_url=base_url)
            expected = normalize_candidate(raw_candidate, base_url=base_url)
            selected_url = str(selected.get("canonical_url", ""))
            if selected_url and normalized.get("canonical_url") != selected_url:
                return None
            if normalized.get("match_text") != expected.get("match_text"):
                return None
            return handle
        except Exception:
            return None

    direct = locators.get(str(selected.get("candidate_id", "")))
    if direct is not None:
        raw = next(
            (
                candidate
                for candidate in candidates
                if str(candidate.get("candidate_id", "")) == str(selected.get("candidate_id", ""))
            ),
            {},
        )
        matched = pinned(direct, raw)
        if matched is not None:
            return matched
    selected_url = str(selected.get("canonical_url", ""))
    selected_text = str(selected.get("match_text", ""))
    for candidate in candidates:
        candidate_id = str(candidate.get("candidate_id", ""))
        if candidate_id not in locators:
            continue
        normalized = normalize_candidate(candidate, base_url=base_url)
        if selected_url and normalized.get("canonical_url") == selected_url:
            matched = pinned(locators[candidate_id], candidate)
            if matched is not None:
                return matched
        if not selected_url and selected_text and normalized.get("match_text") == selected_text:
            matched = pinned(locators[candidate_id], candidate)
            if matched is not None:
                return matched
    return None


def _select_pdf_control(page, probe: Mapping[str, Any], action: str, publisher: str):
    candidates, locators = _collect_pdf_candidates(page)
    decision = select_candidate(
        candidates,
        str(probe.get("state", "unknown")),
        action,
        publisher=publisher,
        base_url=str(probe.get("url", page.url)),
    )
    selected = decision.get("selected")
    locator = None
    if isinstance(selected, Mapping):
        selected_url = str(selected.get("canonical_url", ""))
        if selected_url:
            try:
                validate_candidate_url(
                    selected_url,
                    str(probe.get("url", page.url)),
                    publisher,
                )
            except Exception:
                decision = {
                    **decision,
                    "status": "candidate_url_rejected",
                    "reason": "candidate_url_outside_public_publisher_allowlist",
                    "selected": None,
                }
                return None, decision, candidates
        locator = _locator_for_selected(selected, candidates, locators, str(probe.get("url", page.url)))
    return locator, decision, candidates


def _find_cookie_control(page):
    matches = []
    labels = {_normal(value) for value in COOKIE_LABELS}
    blocked = tuple(NEGATIVE_LABELS) + (
        "captcha",
        "verify human",
        "robot",
        "turnstile",
        "验证",
        "disagree",
        "decline",
        "reject",
        "essential only",
        "necessary only",
        "manage cookies",
        "cookie settings",
        "不同意",
        "拒绝",
        "拒絕",
        "仅必要",
        "僅必要",
        "只接受必要",
        "管理 cookie",
        "管理cookie",
        "设置 cookie",
        "设置cookie",
        "設定 cookie",
        "設定cookie",
    )
    for frame in _frame_sequence(page):
        try:
            controls = frame.locator("button,a,input[type='button'],input[type='submit'],[role='button']")
            count = min(100, controls.count())
        except Exception:
            continue
        for index in range(count):
            locator = controls.nth(index)
            try:
                text = _normal(
                    locator.inner_text(timeout=500)
                    or locator.get_attribute("aria-label")
                    or locator.get_attribute("title")
                    or locator.get_attribute("value")
                )
                if not text or any(value in text for value in blocked):
                    continue
                score = 2 if text in labels else 0
                if not score:
                    for label in labels:
                        is_cjk = any("\u3400" <= character <= "\u9fff" for character in label)
                        if not is_cjk and len(label) < 4:
                            continue
                        if is_cjk:
                            matched = label in text
                        else:
                            matched = bool(
                                re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(label), text)
                            )
                        if matched:
                            score = 1
                            break
                if (
                    score
                    and _cookie_control_has_context(text, locator)
                    and locator.is_visible()
                    and locator.is_enabled()
                    and locator.bounding_box()
                ):
                    matches.append((score, text, locator))
            except Exception:
                continue
    matches.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    if not matches or (len(matches) > 1 and matches[0][0] == matches[1][0] and matches[0][1] != matches[1][1]):
        return None, ""
    _, expected_text, selected_locator = matches[0]
    try:
        handle = selected_locator.element_handle(timeout=2000)
        if handle is None or not handle.is_visible() or not handle.is_enabled() or not handle.bounding_box():
            return None, ""
        current_text = _normal(
            handle.inner_text()
            or handle.get_attribute("aria-label")
            or handle.get_attribute("title")
            or handle.get_attribute("value")
        )
        if (
            current_text != expected_text
            or any(value in current_text for value in blocked)
            or not _cookie_control_has_context(current_text, handle)
        ):
            return None, ""
    except Exception:
        return None, ""
    return handle, current_text


def _import_download(workspace: Workspace, record_id: str, download) -> Dict[str, str]:
    name = safe_filename(download.suggested_filename or (record_id + ".pdf"), 100)
    target = workspace.root / "_private_runtime" / ("playwright_%s_%s" % (timestamp_slug(), name))
    download.save_as(str(target))
    try:
        try:
            return import_visible_pdf(workspace, record_id, target)
        except (OSError, RuntimeError, ValueError) as exc:
            rows = workspace.selected_rows(ids=(record_id,))
            if not rows:
                raise
            row = rows[0]
            workspace.log_event(
                "playwright_download_validation_failed",
                row,
                error_type=type(exc).__name__,
            )
            return workspace.update_row(
                row["record_key"],
                status="page_confirmation_needed",
                state_detail="playwright_download_failed_pdf_validation:%s" % type(exc).__name__,
                last_error="",
            )
    finally:
        try:
            target.unlink()
        except FileNotFoundError:
            pass


def _click_for_download(page, locator, timeout_ms: int = 8000):
    try:
        before_pages = set(page.context.pages)
    except Exception:
        before_pages = set()
    if hasattr(page, "on") and hasattr(page, "remove_listener"):
        downloads = []
        popups = []

        def on_download(download):
            downloads.append(download)

        def on_popup(popup):
            popups.append(popup)

        page.on("download", on_download)
        page.on("popup", on_popup)
        try:
            locator.click(timeout=timeout_ms)
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while time.monotonic() < deadline and not downloads and not popups:
                page.wait_for_timeout(50)
            if downloads or popups:
                page.wait_for_timeout(100)
        except Exception:
            pass
        finally:
            try:
                page.remove_listener("download", on_download)
            except Exception:
                pass
            try:
                page.remove_listener("popup", on_popup)
            except Exception:
                pass
        owned_popups = []
        for popup in popups:
            try:
                if popup.opener() is page:
                    owned_popups.append(popup)
            except Exception:
                continue
        if len(downloads) == 1 and not owned_popups:
            return downloads[0], None
        if len(owned_popups) == 1 and not downloads:
            return None, owned_popups[0]
        if len(owned_popups) > 1 or (downloads and owned_popups):
            for popup in owned_popups:
                try:
                    popup.close()
                except Exception:
                    pass
            return None, None
        # A pure in-tab navigation has no event and is classified by caller.
        return None, None
    try:
        with page.expect_download(timeout=timeout_ms) as pending:
            locator.click(timeout=timeout_ms)
        return pending.value, None
    except Exception:
        # Many publishers navigate from an article control to an embedded PDF
        # rather than emitting a Download event.  Do not click the stale
        # article control a second time after that navigation; the caller
        # will re-probe and then operate the PDF viewer if appropriate.
        page.wait_for_timeout(500)
        try:
            new_pages = []
            for candidate in page.context.pages:
                if candidate in before_pages:
                    continue
                try:
                    if candidate.opener() is page:
                        new_pages.append(candidate)
                except Exception:
                    continue
        except Exception:
            new_pages = []
        if len(new_pages) > 1:
            for candidate in new_pages:
                try:
                    candidate.close()
                except Exception:
                    pass
        return None, new_pages[0] if len(new_pages) == 1 else None


def _record_stage_timing(
    workspace: Workspace,
    row: Mapping[str, str],
    stage: str,
    started: float,
    **extra: Any,
) -> None:
    workspace.log_event(
        "playwright_stage_timing",
        row,
        stage=str(stage)[:80],
        elapsed_ms=max(0, int(round((time.monotonic() - started) * 1000))),
        **extra,
    )


def _compact_daily_limit_retained_targets(
    workspace: Workspace,
    context,
    page_map: Sequence[Mapping[str, Any]],
    entries: Sequence[Mapping[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Keep one live limit sentinel per publisher and release duplicate slots."""

    if not any(str(item.get("state", "")) == "daily_limit" for item in entries):
        return [dict(item) for item in page_map], [dict(item) for item in entries]
    entry_by_record = {
        str(item.get("record_id", "")): dict(item)
        for item in entries
        if str(item.get("record_id", ""))
    }
    missing_publisher_ids = {
        record_id
        for record_id, item in entry_by_record.items()
        if str(item.get("state", "")) == "daily_limit"
        and not str(item.get("publisher", "")).strip()
    }
    manifest_by_id = (
        {
            str(row.get("record_id", "")): row
            for row in workspace.load_manifest()
            if str(row.get("record_id", "")) in missing_publisher_ids
        }
        if missing_publisher_ids
        else {}
    )
    live_targets = {
        target_id: page
        for page in list(context.pages)
        for target_id in (_page_target_id(context, page),)
        if target_id and not _page_is_closed(page)
    }
    kept_pages: List[Dict[str, Any]] = []
    kept_entries: List[Dict[str, Any]] = []
    sentinel_by_publisher: Dict[str, str] = {}
    for item in page_map:
        record_id = str(item.get("record_id", ""))
        entry = entry_by_record.get(
            record_id,
            {"record_id": record_id, "state": "page_confirmation_needed"},
        )
        if str(entry.get("state", "")) != "daily_limit":
            kept_pages.append(dict(item))
            kept_entries.append(entry)
            continue
        row = manifest_by_id.get(record_id, {})
        publisher = (
            str(entry.get("publisher", "")).strip().lower()
            or str(row.get("publisher", "generic")).strip().lower()
            or "generic"
        )
        if publisher not in sentinel_by_publisher:
            sentinel_by_publisher[publisher] = record_id
            kept_pages.append(dict(item))
            kept_entries.append(entry)
            continue
        page = live_targets.get(str(item.get("target_id", "")))
        _close_resolved_page(page)
        if page is None or not _page_is_closed(page):
            kept_pages.append(dict(item))
            kept_entries.append(entry)
            continue
        if row:
            workspace.log_event(
                "publisher_daily_limit_extra_target_closed",
                row,
                publisher=publisher,
                retained_sentinel_record_id=sentinel_by_publisher[publisher],
            )
    return kept_pages, kept_entries


def _resume_retained_pages_in_context(
    workspace: Workspace,
    context,
    existing_page_map: Sequence[Mapping[str, Any]],
    human_challenge_review: bool,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Reprobe owned retained targets and automate any page already ordinary."""

    if not existing_page_map:
        return [], [], []
    live_targets = {
        target_id: page
        for page in list(context.pages)
        for target_id in (_page_target_id(context, page),)
        if target_id and not _page_is_closed(page)
    }
    remaining: List[Dict[str, Any]] = []
    entries: List[Dict[str, Any]] = []
    results: List[Dict[str, Any]] = []
    retained_work: List[Tuple[int, str, str, Any, Dict[str, str], Dict[str, Any]]] = []
    for item in existing_page_map:
        record_id = str(item.get("record_id", ""))
        target_id = str(item.get("target_id", ""))
        page = live_targets.get(target_id)
        rows = workspace.selected_rows(
            statuses=(
                "pending",
                "failed",
                "browser_needed",
                "login",
                "challenge",
                "cookie_auth_missing",
                "daily_limit",
                "page_confirmation_needed",
                "retry_exhausted",
            ),
            ids=(record_id,),
        )
        if page is None or not rows:
            continue
        row = rows[0]
        probe_started = time.monotonic()
        probe = _probe(page)
        _save_page_probe(workspace, row, "rolling_retained", page, probe)
        if not human_challenge_review:
            probe = _maybe_auto_verify_challenge(
                workspace,
                row,
                page,
                probe,
                "rolling_retained",
            )
        _record_stage_timing(
            workspace,
            row,
            "retained_classification",
            probe_started,
            observed_state=str(probe.get("state", "unknown")),
        )
        priority = {"pdf": 0, "article": 1}.get(str(probe.get("state", "unknown")), 2)
        retained_work.append((priority, record_id, target_id, page, row, probe))

    limited_publishers = {
        str(row.get("publisher", "generic")).strip().lower() or "generic"
        for _, _, _, _, row, probe in retained_work
        if str(probe.get("state", "")) == "daily_limit"
    }
    # Signed PDF viewer URLs are short-lived. Drain already-loaded viewers
    # before article clicks that may spend time in publisher redirects.
    retained_work.sort(key=lambda item: item[0])
    for _priority, record_id, target_id, page, row, probe in retained_work:
        publisher = str(row.get("publisher", "generic")).strip().lower() or "generic"
        if probe.get("state") in ("article", "pdf"):
            if publisher in limited_publishers:
                result = workspace.update_row(
                    row["record_key"],
                    status="daily_limit",
                    state_detail="publisher_daily_limit_batch_pause",
                    last_error="",
                )
            else:
                result = _automate_page_safely(workspace, row, page)
            replacement_target_id = str(result.pop(_RETAINED_TARGET_FIELD, ""))
            results.append(result)
            if str(result.get("status", "")) == "daily_limit":
                limited_publishers.add(publisher)
            if _result_requires_retained_page(result):
                live_target_id = replacement_target_id or target_id
                live_pages = list(context.pages)
                retained_pages = [
                    candidate
                    for candidate in live_pages
                    if not _page_is_closed(candidate)
                    and _page_target_id(context, candidate) == live_target_id
                ]
                if len(retained_pages) != 1:
                    raise PlaywrightBatchError(
                        "A retained popup target could not replace its closed opener safely"
                    )
                retained_page = retained_pages[0]
                remaining.append(
                    {
                        "record_id": record_id,
                        "target_id": live_target_id,
                        "page_index": live_pages.index(retained_page),
                    }
                )
                retained_entry = {
                    "record_id": record_id,
                    "state": str(result.get("status", "page_confirmation_needed")),
                }
                if retained_entry["state"] == "daily_limit":
                    retained_entry["publisher"] = publisher
                entries.append(retained_entry)
            continue
        state = _persistent_probe_status(probe.get("state"))
        workspace.update_row(
            row["record_key"],
            status=state,
            state_detail=":".join(str(value) for value in probe.get("signals", []))[:500],
            last_error="",
        )
        remaining.append(
            {
                "record_id": record_id,
                "target_id": target_id,
                "page_index": list(context.pages).index(page),
            }
        )
        retained_entry = {"record_id": record_id, "state": state}
        if state == "daily_limit":
            retained_entry["publisher"] = publisher
        entries.append(retained_entry)
    remaining, entries = _compact_daily_limit_retained_targets(
        workspace,
        context,
        remaining,
        entries,
    )
    return remaining, entries, results


def _fetch_url_pdf_in_page(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    target_url: str,
    method: str,
    timeout_ms: Optional[int] = None,
) -> Any:
    """Use Nature's authenticated in-page fetch and transfer bytes in chunks.

    Redirects are deliberately rejected here because browser Fetch does not
    expose a manual redirect location safely.  The caller then falls back to
    a scoped-cookie streaming HTTP route, which validates every redirect hop
    before it follows it.
    """
    if not target_url:
        return None
    try:
        validate_candidate_url(
            target_url,
            str(page.url),
            str(row.get("publisher", "generic")),
        )
    except Exception:
        return None
    max_bytes = int(workspace.config.get("download", {}).get("max_browser_memory_pdf_bytes", 67108864))
    configured_timeout_ms = int(workspace.config.get("browser", {}).get("navigation_timeout_ms", 90000))
    timeout_ms = configured_timeout_ms if timeout_ms is None else max(1000, min(configured_timeout_ms, int(timeout_ms)))
    chunk_size = min(262144, max(32768, max_bytes))
    variable = "__paperDownloadAuthenticatedPdfBytes"
    initialize = """
        async ({url, maxBytes, timeoutMs, variable}) => {
          try { delete window[variable]; } catch (_) {}
          const controller = new AbortController();
          const timer = setTimeout(() => controller.abort(), timeoutMs);
          try {
            const response = await fetch(url, {
              credentials: "include",
              redirect: "error",
              headers: {"Accept": "application/pdf,*/*;q=0.8"},
              signal: controller.signal
            });
            const declared = Number(response.headers.get("content-length") || 0);
            if (!response.ok || (declared && declared > maxBytes) || !response.body) {
              try { if (response.body) await response.body.cancel(); } catch (_) {}
              return {
                ok: false,
                status: response.status,
                failure: declared > maxBytes ? "too_large" : (!response.ok ? "http_status" : "empty_body")
              };
            }
            const reader = response.body.getReader();
            const chunks = [];
            let size = 0;
            while (true) {
              const result = await reader.read();
              if (result.done) break;
              size += result.value.length;
              if (size > maxBytes) {
                try { await reader.cancel(); } catch (_) {}
                return {ok: false, status: response.status, failure: "too_large"};
              }
              chunks.push(result.value);
            }
            const bytes = new Uint8Array(size);
            let offset = 0;
            for (const chunk of chunks) {
              bytes.set(chunk, offset);
              offset += chunk.length;
            }
            window[variable] = bytes;
            return {
              ok: true,
              status: response.status,
              size,
              contentType: response.headers.get("content-type") || "",
              head: Array.from(bytes.slice(0, 8))
            };
          } catch (error) {
            return {
              ok: false,
              failure: error && error.name === "TypeError" ? "page_fetch_unavailable" : "page_fetch_failed"
            };
          } finally {
            clearTimeout(timer);
          }
        }
    """
    target = workspace.root / "_private_runtime" / (
        "browser_page_%s_%s_%s.pdf"
        % (safe_filename(method, 24), row.get("record_id", "record"), timestamp_slug())
    )
    try:
        meta = page.evaluate(
            initialize,
            {
                "url": target_url,
                "maxBytes": max_bytes,
                "timeoutMs": timeout_ms,
                "variable": variable,
            },
        )
        if not isinstance(meta, Mapping):
            return None
        if meta.get("ok") is not True:
            return _IN_PAGE_FETCH_FALLBACK if meta.get("failure") == "page_fetch_unavailable" else None
        size = int(meta.get("size", 0))
        head = bytes(int(value) & 0xFF for value in list(meta.get("head", []))[:8])
        if size <= 0 or size > max_bytes or not head.startswith(b"%PDF"):
            return None
        resolve_within(workspace.root, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with target.open("wb") as handle:
            for start in range(0, size, chunk_size):
                encoded = page.evaluate(
                    """
                    ({start, end, variable}) => {
                      const source = window[variable];
                      if (!(source instanceof Uint8Array) || end > source.length) return null;
                      const bytes = source.slice(start, end);
                      let binary = "";
                      for (let index = 0; index < bytes.length; index += 0x8000) {
                        binary += String.fromCharCode.apply(null, bytes.subarray(index, index + 0x8000));
                      }
                      return btoa(binary);
                    }
                    """,
                    {"start": start, "end": min(start + chunk_size, size), "variable": variable},
                )
                if not isinstance(encoded, str):
                    return None
                chunk = base64.b64decode(encoded, validate=True)
                handle.write(chunk)
                written += len(chunk)
        if written != size:
            return None
        try:
            return import_visible_pdf(workspace, row["record_id"], target)
        except (OSError, RuntimeError, ValueError):
            return None
    except AttributeError:
        return _IN_PAGE_FETCH_FALLBACK
    except Exception:
        return None
    finally:
        try:
            page.evaluate("variable => { try { delete window[variable]; } catch (_) {} }", variable)
        except Exception:
            pass
        try:
            target.unlink()
        except FileNotFoundError:
            pass


def _fetch_url_pdf(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    target_url: str,
    method: str,
    timeout_ms: Optional[int] = None,
) -> Optional[Dict[str, str]]:
    """Fetch one PDF route through the authenticated page/context.

    It never retries a challenge or logs the URL.  The final bytes still pass
    paper-download's PDF validator and registry import.
    """
    if not target_url:
        return None
    in_page = _fetch_url_pdf_in_page(
        workspace,
        row,
        page,
        target_url,
        method,
        timeout_ms=timeout_ms,
    )
    if in_page is not _IN_PAGE_FETCH_FALLBACK:
        return in_page
    max_bytes = int(workspace.config.get("download", {}).get("max_browser_memory_pdf_bytes", 67108864))
    configured_timeout_ms = int(workspace.config.get("browser", {}).get("navigation_timeout_ms", 90000))
    timeout_ms = configured_timeout_ms if timeout_ms is None else max(1000, min(configured_timeout_ms, int(timeout_ms)))
    target = workspace.root / "_private_runtime" / (
        "browser_stream_%s_%s_%s.pdf"
        % (safe_filename(method, 24), row.get("record_id", "record"), timestamp_slug())
    )
    response = None
    session = None
    request_deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
    try:
        import requests

        resolve_within(workspace.root, target)
        target.parent.mkdir(parents=True, exist_ok=True)
        session = requests.Session()
        session.headers.update(
            {
                "Accept": "application/pdf,*/*;q=0.8",
                "Referer": redact_url(str(page.url)),
            }
        )
        current_url = target_url
        for _ in range(6):
            remaining_seconds = request_deadline - time.monotonic()
            if remaining_seconds <= 0:
                return None
            validate_candidate_url(
                current_url,
                str(page.url),
                str(row.get("publisher", "generic")),
            )
            scoped_cookies = page.context.cookies([current_url])
            try:
                for cookie in scoped_cookies:
                    name = str(cookie.get("name", ""))
                    value = str(cookie.get("value", ""))
                    domain = str(cookie.get("domain", ""))
                    if not name or not domain:
                        continue
                    session.cookies.set(
                        name,
                        value,
                        domain=domain,
                        path=str(cookie.get("path", "/") or "/"),
                        secure=bool(cookie.get("secure", False)),
                    )
            finally:
                scoped_cookies.clear()
                del scoped_cookies
            response = session.get(
                current_url,
                timeout=(
                    min(5.0, max(1.0, remaining_seconds)),
                    max(1.0, remaining_seconds),
                ),
                allow_redirects=False,
                stream=True,
            )
            if int(response.status_code) not in (301, 302, 303, 307, 308):
                break
            location = str(response.headers.get("location", ""))
            response.close()
            response = None
            if not location:
                return None
            current_url = urljoin(current_url, location)
        else:
            return None
        if response is None or not 200 <= int(response.status_code) < 300:
            return None
        content_length = int(response.headers.get("content-length", "0") or 0)
        if content_length and content_length > max_bytes:
            return None
        written = 0
        with target.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=262144):
                if not chunk:
                    continue
                written += len(chunk)
                if written > max_bytes:
                    return None
                handle.write(chunk)
        if not written:
            return None
        try:
            return import_visible_pdf(workspace, row["record_id"], target)
        except (OSError, RuntimeError, ValueError):
            return None
    except Exception:
        return None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
        if session is not None:
            try:
                session.cookies.clear()
                session.close()
            except Exception:
                pass
        try:
            target.unlink()
        except FileNotFoundError:
            pass


def _fetch_current_pdf(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    timeout_ms: Optional[int] = None,
) -> Optional[Dict[str, str]]:
    probe = _probe(page)
    if probe.get("state") != "pdf":
        return None
    return _fetch_url_pdf(
        workspace,
        row,
        page,
        str(page.url),
        "current_pdf",
        timeout_ms=timeout_ms,
    )


def _fetch_ranked_pdf_candidate(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    timeout_ms: Optional[int] = None,
) -> Optional[Dict[str, str]]:
    fresh_probe = _probe(page)
    if fresh_probe.get("state") not in ("article", "pdf"):
        return None
    _, decision, _ = _select_pdf_control(
        page,
        fresh_probe,
        FETCH_URL,
        str(row.get("publisher", "generic")),
    )
    selected = decision.get("selected")
    if not isinstance(selected, Mapping):
        return None
    return _fetch_url_pdf(
        workspace,
        row,
        page,
        str(selected.get("url", "")),
        "ranked_pdf_candidate",
        timeout_ms=timeout_ms,
    )


def _publisher_route_policy_path(workspace: Workspace) -> Path:
    return resolve_within(
        workspace.root,
        "_private_runtime/publisher_route_policy.json",
    )


def _publisher_route_policy(workspace: Workspace, publisher: str) -> Dict[str, Any]:
    payload = read_json(_publisher_route_policy_path(workspace), {})
    publishers = payload.get("publishers", {})
    if not isinstance(publishers, Mapping):
        return {}
    value = publishers.get(str(publisher).strip().lower(), {})
    return dict(value) if isinstance(value, Mapping) else {}


def _direct_fetch_disabled(workspace: Workspace, publisher: str) -> bool:
    return bool(_publisher_route_policy(workspace, publisher).get("direct_fetch_disabled"))


def _remember_direct_fetch_failure(
    workspace: Workspace,
    publisher: str,
    skip_auto_verification_on_real_challenge: bool = False,
) -> None:
    normalized = str(publisher).strip().lower()
    if not normalized or normalized in {"generic", "unknown"}:
        return
    path = _publisher_route_policy_path(workspace)
    payload = read_json(path, {})
    publishers = payload.get("publishers", {})
    if not isinstance(publishers, Mapping):
        publishers = {}
    updated_publishers = dict(publishers)
    updated_publishers[normalized] = {
        "direct_fetch_disabled": True,
        "skip_auto_verification_on_real_challenge": bool(
            skip_auto_verification_on_real_challenge
        ),
        "reason": "authenticated_pdf_fetch_failed",
        "updated_at": utc_now(),
    }
    atomic_write_json(
        path,
        {
            "schema_version": 1,
            "updated_at": utc_now(),
            "publishers": updated_publishers,
        },
    )


def _is_direct_pdf_viewer_url(value: str) -> bool:
    """Recognize a direct PDF URL even when Chromium wraps it in its extension viewer."""

    try:
        return str(urlparse(str(value or "")).path or "").lower().endswith(".pdf")
    except (TypeError, ValueError):
        return False


def _sciencedirect_current_pii(value: object) -> str:
    """Return the last PII in a ScienceDirect path, never from its query."""

    raw = str(value or "")
    try:
        parsed = urlparse(raw)
        path = parsed.path if parsed.scheme or parsed.netloc else raw.split("?", 1)[0]
    except (TypeError, ValueError):
        return ""
    matches = _SCIENCEDIRECT_ANY_PII_RE.findall(path)
    return matches[-1].casefold() if matches else ""


def _trusted_sciencedirect_pii(row: Mapping[str, str]) -> str:
    """Return one consistent PII from allowlisted manifest article routes."""

    allowed_suffixes = ("sciencedirect.com", "sciencedirectassets.com", "elsevier.com")
    values = set()
    for key in ("article_url", "source_url"):
        raw = str(row.get(key, "") or "")
        try:
            host = (urlparse(raw).hostname or "").lower().rstrip(".")
        except (TypeError, ValueError):
            continue
        if not any(
            host == suffix or host.endswith("." + suffix)
            for suffix in allowed_suffixes
        ):
            continue
        pii = _sciencedirect_current_pii(raw)
        if pii:
            values.add(pii)
    return next(iter(values)) if len(values) == 1 else ""


def _chromium_viewer_state_is_unedited(value: object) -> bool:
    """Require an explicit known-good Chromium viewer edit-state contract."""

    if not isinstance(value, Mapping):
        return False
    if value.get("controllerReady") is not True:
        return False
    if value.get("canSerializeDocument") is not True:
        return False
    for key in (
        "hasEdits",
        "hasCommittedInk2Edits",
        "hasSearchifyText",
        "hadPassword",
    ):
        if value.get(key) is not False:
            return False
    saved_state_keys = tuple(
        key for key in ("hasSavedEdits", "hasUnsavedEdits") if key in value
    )
    if not saved_state_keys:
        return False
    if any(value.get(key) is not False for key in saved_state_keys):
        return False
    if not isinstance(value.get("pdfInk2Enabled"), bool):
        return False
    textbox_state = value.get("textboxState")
    inactive_state = value.get("inactiveTextboxState")
    if isinstance(textbox_state, bool) or isinstance(inactive_state, bool):
        return False
    return (
        isinstance(textbox_state, int)
        and isinstance(inactive_state, int)
        and textbox_state == inactive_state
    )


def _browser_memory_pdf_limit(workspace: Workspace) -> int:
    """Return the tighter configured PDF/file and browser-memory byte ceiling."""

    download = workspace.config.get("download", {})
    memory_limit = int(download.get("max_browser_memory_pdf_bytes", 33554432))
    file_limit = int(download.get("max_pdf_bytes", 0))
    return min(memory_limit, file_limit) if file_limit else memory_limit


def _save_chromium_pdf_viewer_memory(
    workspace: Workspace,
    row: Mapping[str, str],
    browser,
    page,
) -> Optional[Dict[str, str]]:
    """Import an unedited PDF from Chromium's already-loaded PDF plugin bytes."""

    trusted_pii = _trusted_sciencedirect_pii(row)
    page_url = str(getattr(page, "url", ""))
    try:
        page_host = (urlparse(page_url).hostname or "").lower().rstrip(".")
    except (TypeError, ValueError):
        return None
    allowed_page_host = any(
        page_host == suffix or page_host.endswith("." + suffix)
        for suffix in ("sciencedirect.com", "sciencedirectassets.com", "elsevier.com")
    )
    if (
        not trusted_pii
        or not allowed_page_host
        or _sciencedirect_current_pii(page_url) != trusted_pii
    ):
        return None
    matching_pages = [
        candidate
        for candidate in list(getattr(page.context, "pages", []))
        if not _page_is_closed(candidate)
        and _is_direct_pdf_viewer_url(str(getattr(candidate, "url", "")))
        and _sciencedirect_current_pii(getattr(candidate, "url", ""))
        == trusted_pii
    ]
    if len(matching_pages) != 1 or matching_pages[0] is not page:
        return None
    try:
        viewport = page.evaluate(
            "() => ({width: window.innerWidth, height: window.innerHeight})"
        )
        page_width = float(viewport.get("width", 0))
        page_height = float(viewport.get("height", 0))
    except Exception:
        return None
    if page_width < 100 or page_height < 100:
        return None

    root_cdp = None
    attachments: List[Tuple[str, Any, List[Mapping[str, Any]]]] = []
    temporary_dir: Optional[Path] = None
    buffer_expression = "delete window.__paperDlLoadedPdfBytes"
    try:
        root_cdp = browser.new_browser_cdp_session()
        page_target_id = _page_target_id(page.context, page)
        targets = list(root_cdp.send("Target.getTargets").get("targetInfos", []))
        page_info = next(
            (
                item
                for item in targets
                if str(item.get("targetId", "")) == page_target_id
            ),
            None,
        )
        if page_info is None:
            return None
        browser_context_id = str(page_info.get("browserContextId", ""))
        viewer_targets = [
            item
            for item in targets
            if str(item.get("type", "")) == "iframe"
            and str(item.get("url", "")).startswith(_CHROMIUM_PDF_VIEWER_PREFIX)
            and str(item.get("browserContextId", "")) == browser_context_id
        ]

        def _send_nested(
            session_id: str,
            messages: List[Mapping[str, Any]],
            command_id: int,
            expression: str,
            await_promise: bool = False,
            timeout_seconds: int = 15,
        ) -> Any:
            messages.clear()
            root_cdp.send(
                "Target.sendMessageToTarget",
                {
                    "sessionId": session_id,
                    "message": json.dumps(
                        {
                            "id": command_id,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expression,
                                "returnByValue": True,
                                "awaitPromise": await_promise,
                            },
                        }
                    ),
                },
            )
            deadline = time.monotonic() + timeout_seconds
            while time.monotonic() < deadline:
                page.wait_for_timeout(50)
                reply = next(
                    (
                        item
                        for item in messages
                        if int(item.get("id", -1)) == command_id
                    ),
                    None,
                )
                if reply is not None:
                    return (
                        reply.get("result", {})
                        .get("result", {})
                        .get("value")
                    )
            raise PlaywrightBatchError("viewer_memory_eval_timeout")

        matches: List[
            Tuple[str, List[Mapping[str, Any]], Mapping[str, Any]]
        ] = []
        identity_expression = r"""
        (async (expectedPii) => {
          let sourceMatches = false;
          const scan = (value) => {
            if (typeof value === 'string' &&
                value.toLowerCase().includes(expectedPii)) {
              sourceMatches = true;
            }
          };
          const walk = (root) => {
            for (const element of root.querySelectorAll('*')) {
              for (const attribute of element.getAttributeNames()) {
                scan(element.getAttribute(attribute));
              }
              for (const key of Object.keys(element)) {
                try { scan(element[key]); } catch (_) {}
              }
              if (element.shadowRoot) walk(element.shadowRoot);
            }
          };
          walk(document);
          const viewer = document.querySelector('pdf-viewer');
          let inactiveTextboxState = null;
          try {
            const module = await import(
              'chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/' +
              'pdf_viewer_wrapper.js'
            );
            inactiveTextboxState = module.TextBoxState?.INACTIVE;
          } catch (_) {}
          return {
            sourceMatches,
            viewport: {width: window.innerWidth, height: window.innerHeight},
            controllerReady: !!viewer?.pluginController_?.isActive,
            canSerializeDocument: viewer?.canSerializeDocument_,
            hasEdits: viewer?.hasEdits_,
            hasSavedEdits: viewer?.hasSavedEdits_,
            hasUnsavedEdits: viewer?.hasUnsavedEdits_,
            hasCommittedInk2Edits: viewer?.hasCommittedInk2Edits_,
            hasSearchifyText: viewer?.hasSearchifyText_,
            hadPassword: viewer?.hadPassword_,
            pdfInk2Enabled: viewer?.pdfInk2Enabled_,
            textboxState: viewer?.textboxState_,
            inactiveTextboxState
          };
        })(%s)
        """ % json.dumps(trusted_pii)
        for index, target in enumerate(viewer_targets):
            session_id = str(
                root_cdp.send(
                    "Target.attachToTarget",
                    {
                        "targetId": str(target.get("targetId", "")),
                        "flatten": False,
                    },
                ).get("sessionId", "")
            )
            if not session_id:
                continue
            messages: List[Mapping[str, Any]] = []

            def _handle(
                event,
                owned_session_id=session_id,
                owned_messages=messages,
            ):
                if str(event.get("sessionId", "")) != owned_session_id:
                    return
                try:
                    owned_messages.append(json.loads(str(event.get("message", "{}"))))
                except (TypeError, ValueError):
                    return

            root_cdp.on("Target.receivedMessageFromTarget", _handle)
            attachments.append((session_id, _handle, messages))
            value = _send_nested(
                session_id,
                messages,
                18000 + index,
                identity_expression,
                await_promise=True,
                timeout_seconds=5,
            )
            if (
                isinstance(value, Mapping)
                and bool(value.get("sourceMatches"))
                and _chromium_viewer_state_is_unedited(value)
                and isinstance(value.get("viewport"), Mapping)
            ):
                matches.append((session_id, messages, value["viewport"]))
        if len(matches) != 1:
            return None
        session_id, messages, viewer_viewport = matches[0]
        if (
            abs(float(viewer_viewport.get("width", 0)) - page_width) > 1
            or abs(float(viewer_viewport.get("height", 0)) - page_height) > 1
        ):
            return None

        prepare_expression = r"""
        (async () => {
          const viewer = document.querySelector('pdf-viewer');
          let inactiveTextboxState = null;
          try {
            const module = await import(
              'chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/' +
              'pdf_viewer_wrapper.js'
            );
            inactiveTextboxState = module.TextBoxState?.INACTIVE;
          } catch (_) {}
          const explicitFalse = (value) =>
            typeof value === 'boolean' && value === false;
          const savedStateValues = [
            viewer?.hasSavedEdits_, viewer?.hasUnsavedEdits_];
          const savedStateKnown = savedStateValues.some(
            value => typeof value === 'boolean');
          const savedStatesClear = savedStateValues.every(
            value => typeof value === 'undefined' || explicitFalse(value));
          const knownGood = !!viewer?.pluginController_?.isActive &&
            viewer.canSerializeDocument_ === true &&
            explicitFalse(viewer.hasEdits_) &&
            savedStateKnown && savedStatesClear &&
            explicitFalse(viewer.hasCommittedInk2Edits_) &&
            explicitFalse(viewer.hasSearchifyText_) &&
            explicitFalse(viewer.hadPassword_) &&
            typeof viewer.pdfInk2Enabled_ === 'boolean' &&
            Number.isInteger(viewer.textboxState_) &&
            Number.isInteger(inactiveTextboxState) &&
            viewer.textboxState_ === inactiveTextboxState;
          if (!knownGood) {
            return {ok: false};
          }
          const result = await viewer.pluginController_.save('ANNOTATION');
          if (!result?.dataToSave) return {ok: false};
          const data = result.dataToSave instanceof Uint8Array ?
            result.dataToSave : new Uint8Array(result.dataToSave);
          window.__paperDlLoadedPdfBytes = data;
          const tail = data.slice(Math.max(0, data.length - 4096));
          return {
            ok: true,
            size: data.byteLength,
            magic: String.fromCharCode(...data.slice(0, 5)),
            eof: String.fromCharCode(...tail).includes('%%EOF')
          };
        })()
        """
        metadata = _send_nested(
            session_id,
            messages,
            18500,
            prepare_expression,
            await_promise=True,
            timeout_seconds=45,
        )
        size = int((metadata or {}).get("size", 0))
        max_bytes = int(workspace.config.get("download", {}).get("max_pdf_bytes", 0))
        memory_limit = _browser_memory_pdf_limit(workspace)
        min_bytes = int(
            workspace.config.get("download", {}).get("min_pdf_bytes", 1024)
        )
        if (
            not isinstance(metadata, Mapping)
            or not metadata.get("ok")
            or metadata.get("magic") != "%PDF-"
            or not metadata.get("eof")
            or size < min_bytes
            or size > memory_limit
        ):
            raise PlaywrightBatchError("viewer_memory_pdf_metadata_invalid")

        temporary_dir = resolve_within(
            workspace.root,
            "_private_runtime/viewer_memory_%s_%s"
            % (safe_filename(row.get("record_id", "record"), 28), timestamp_slug()),
        )
        temporary_dir.mkdir(parents=True, exist_ok=False)
        output = temporary_dir / "document.pdf"
        chunk_size = 256 * 1024
        chunk_expression = r"""
        (() => {
          const data = window.__paperDlLoadedPdfBytes.slice(%d, %d);
          let binary = '';
          for (let index = 0; index < data.length; index += 32768) {
            binary += String.fromCharCode(
              ...data.subarray(index, Math.min(index + 32768, data.length))
            );
          }
          return btoa(binary);
        })()
        """
        with output.open("wb") as handle:
            offset = 0
            command_id = 18600
            while offset < size:
                end = min(size, offset + chunk_size)
                encoded = _send_nested(
                    session_id,
                    messages,
                    command_id,
                    chunk_expression % (offset, end),
                    timeout_seconds=15,
                )
                data = base64.b64decode(str(encoded or ""), validate=True)
                if len(data) != end - offset:
                    raise PlaywrightBatchError("viewer_memory_chunk_size_mismatch")
                handle.write(data)
                offset = end
                command_id += 1
        _send_nested(
            session_id,
            messages,
            command_id,
            "(() => { %s; return true; })()" % buffer_expression,
            timeout_seconds=5,
        )
        if not is_pdf_file(output, min_bytes=min_bytes, max_bytes=max_bytes):
            raise PlaywrightBatchError("viewer_memory_transferred_pdf_invalid")
        imported = import_visible_pdf(workspace, row["record_id"], output)
        workspace.log_event(
            "playwright_pdf_viewer_memory_imported",
            row,
            bytes_transferred=size,
            chunks=(size + chunk_size - 1) // chunk_size,
        )
        return imported
    except Exception as exc:
        reason = (
            str(exc)
            if isinstance(exc, PlaywrightBatchError)
            else type(exc).__name__
        )
        workspace.log_event(
            "playwright_pdf_viewer_memory_unusable",
            row,
            reason=reason[:120],
        )
        return None
    finally:
        if root_cdp is not None:
            for session_id, handler, messages in attachments:
                try:
                    _send_nested(
                        session_id,
                        messages,
                        19999,
                        "(() => { %s; return true; })()" % buffer_expression,
                        timeout_seconds=2,
                    )
                except Exception:
                    pass
                try:
                    root_cdp.remove_listener(
                        "Target.receivedMessageFromTarget",
                        handler,
                    )
                except Exception:
                    pass
                try:
                    root_cdp.send(
                        "Target.detachFromTarget",
                        {"sessionId": session_id},
                    )
                except Exception:
                    pass
            try:
                root_cdp.detach()
            except Exception:
                pass
        if temporary_dir is not None:
            try:
                shutil.rmtree(temporary_dir)
            except OSError as exc:
                workspace.log_event(
                    "playwright_viewer_memory_cleanup_failed",
                    row,
                    error_type=type(exc).__name__,
                )


def _click_chromium_pdf_viewer_download(
    browser,
    page,
    row: Mapping[str, str],
) -> str:
    """Click one uniquely paired, full-viewport Chromium PDF viewer control."""

    root_cdp = None
    attachments: List[Tuple[str, Any]] = []
    try:
        trusted_pii = _trusted_sciencedirect_pii(row)
        page_url = str(getattr(page, "url", ""))
        try:
            page_host = (urlparse(page_url).hostname or "").lower().rstrip(".")
        except (TypeError, ValueError):
            return ""
        allowed_page_host = any(
            page_host == suffix or page_host.endswith("." + suffix)
            for suffix in ("sciencedirect.com", "sciencedirectassets.com", "elsevier.com")
        )
        page_pii = _sciencedirect_current_pii(page_url)
        if not trusted_pii or not allowed_page_host or page_pii != trusted_pii:
            return ""
        context_pages = [
            candidate
            for candidate in list(getattr(page.context, "pages", []))
            if not _page_is_closed(candidate)
            and _is_direct_pdf_viewer_url(str(getattr(candidate, "url", "")))
            and _sciencedirect_current_pii(getattr(candidate, "url", ""))
            == trusted_pii
        ]
        if len(context_pages) != 1 or context_pages[0] is not page:
            return ""
        viewport = page.evaluate(
            "() => ({width: window.innerWidth, height: window.innerHeight})"
        )
        if not isinstance(viewport, Mapping):
            return ""
        page_width = float(viewport.get("width", 0))
        page_height = float(viewport.get("height", 0))
        if page_width < 100 or page_height < 100:
            return ""

        root_cdp = browser.new_browser_cdp_session()
        page_target_id = _page_target_id(page.context, page)
        if not page_target_id:
            return ""
        targets = list(root_cdp.send("Target.getTargets").get("targetInfos", []))
        page_info = next(
            (item for item in targets if str(item.get("targetId", "")) == page_target_id),
            None,
        )
        if page_info is None:
            return ""
        browser_context_id = str(page_info.get("browserContextId", ""))
        viewer_targets = [
            item
            for item in targets
            if str(item.get("type", "")) == "iframe"
            and str(item.get("url", "")).startswith(_CHROMIUM_PDF_VIEWER_PREFIX)
            and str(item.get("browserContextId", "")) == browser_context_id
        ]
        if not viewer_targets:
            return ""
        matches: List[
            Tuple[str, Mapping[str, Any], Mapping[str, Any]]
        ] = []

        def _send_nested(
            session_id: str,
            messages: List[Mapping[str, Any]],
            command_id: int,
            method: str,
            params: Mapping[str, Any],
        ) -> Optional[Mapping[str, Any]]:
            root_cdp.send(
                "Target.sendMessageToTarget",
                {
                    "sessionId": session_id,
                    "message": json.dumps(
                        {
                            "id": command_id,
                            "method": method,
                            "params": dict(params),
                        }
                    ),
                },
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                page.wait_for_timeout(50)
                reply = next(
                    (item for item in messages if int(item.get("id", -1)) == command_id),
                    None,
                )
                if reply is not None:
                    return reply
            return None

        for index, target in enumerate(viewer_targets):
            session_id = str(
                root_cdp.send(
                    "Target.attachToTarget",
                    {
                        "targetId": str(target.get("targetId", "")),
                        "flatten": False,
                    },
                ).get("sessionId", "")
            )
            if not session_id:
                continue
            messages: List[Mapping[str, Any]] = []

            def _handle(event, owned_session_id=session_id, owned_messages=messages):
                if str(event.get("sessionId", "")) != owned_session_id:
                    return
                try:
                    owned_messages.append(
                        json.loads(str(event.get("message", "{}")))
                    )
                except (TypeError, ValueError):
                    return

            root_cdp.on("Target.receivedMessageFromTarget", _handle)
            attachments.append((session_id, _handle))
            expression = r"""
        ((expectedPii) => {
          let sourceMatches = false;
          const scan = (value) => {
            if (typeof value === 'string' &&
                value.toLowerCase().includes(expectedPii)) {
              sourceMatches = true;
            }
          };
          const saveRects = [];
          const findSaves = (root) => {
            for (const element of root.querySelectorAll('*')) {
              for (const attribute of element.getAttributeNames()) {
                scan(element.getAttribute(attribute));
              }
              for (const key of Object.keys(element)) {
                try { scan(element[key]); } catch (_) {}
              }
              const rect = element.getBoundingClientRect();
              const id = (element.id || '').toLowerCase();
              const label = [
                element.getAttribute?.('aria-label') || '',
                element.getAttribute?.('title') || ''
              ].join(' ').toLowerCase();
              const style = getComputedStyle(element);
              const centerX = rect.x + rect.width / 2;
              const centerY = rect.y + rect.height / 2;
              const ownerRoot = element.getRootNode();
              const hit = ownerRoot.elementFromPoint?.(centerX, centerY) ||
                          document.elementFromPoint(centerX, centerY);
              const enabled = !element.disabled &&
                              element.getAttribute('aria-disabled') !== 'true';
              const visible = rect.width >= 4 && rect.height >= 4 &&
                              element.getClientRects().length > 0 &&
                              style.display !== 'none' &&
                              style.visibility !== 'hidden' &&
                              Number(style.opacity || 1) > 0 &&
                              style.pointerEvents !== 'none';
              const hitMatches = hit === element || element.contains(hit);
              if (id === 'save' && enabled && visible && hitMatches &&
                  /(download|save|下载|保存)/i.test(label)) {
                saveRects.push({x: rect.x, y: rect.y, w: rect.width, h: rect.height});
              }
              if (element.shadowRoot) {
                findSaves(element.shadowRoot);
              }
            }
          };
          scan(document.documentElement.innerHTML);
          findSaves(document);
          return {
            sourceMatches,
            saveRects,
            viewport: {width: window.innerWidth, height: window.innerHeight}
          };
        })(%s)
        """
            expression = expression % json.dumps(trusted_pii)
            reply = _send_nested(
                session_id,
                messages,
                7731 + index,
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True},
            )
            value = (
                (reply or {})
                .get("result", {})
                .get("result", {})
                .get("value", {})
            )
            save_rects = value.get("saveRects", [])
            if (
                bool(value.get("sourceMatches"))
                and isinstance(save_rects, list)
                and len(save_rects) == 1
                and isinstance(save_rects[0], Mapping)
                and isinstance(value.get("viewport"), Mapping)
            ):
                matches.append(
                    (
                        str(target.get("targetId", "")),
                        save_rects[0],
                        value["viewport"],
                    )
                )
        if len(matches) != 1:
            return ""
        viewer_frame_id, rect, viewer_viewport = matches[0]
        viewer_width = float(viewer_viewport.get("width", 0))
        viewer_height = float(viewer_viewport.get("height", 0))
        if abs(viewer_width - page_width) > 1 or abs(viewer_height - page_height) > 1:
            return ""
        rect_x = float(rect.get("x", 0))
        rect_y = float(rect.get("y", 0))
        rect_w = float(rect.get("w", 0))
        rect_h = float(rect.get("h", 0))
        if (
            rect_w < 4
            or rect_h < 4
            or rect_x < 0
            or rect_y < 0
            or rect_x + rect_w > page_width
            or rect_y + rect_h > page_height
        ):
            return ""
        x = rect_x + rect_w * 0.43
        y = rect_y + rect_h * 0.57
        page.bring_to_front()
        page.mouse.move(x, y, steps=5)
        page.mouse.down(button="left")
        page.wait_for_timeout(90)
        page.mouse.up(button="left")
        return viewer_frame_id
    except Exception:
        return ""
    finally:
        if root_cdp is not None:
            for session_id, handler in attachments:
                try:
                    root_cdp.remove_listener(
                        "Target.receivedMessageFromTarget",
                        handler,
                    )
                except Exception:
                    pass
                try:
                    root_cdp.send(
                        "Target.detachFromTarget",
                        {"sessionId": session_id},
                    )
                except Exception:
                    pass
        if root_cdp is not None:
            try:
                root_cdp.detach()
            except Exception:
                pass


def _browser_context_id_for_page(root_cdp, page) -> str:
    """Return the CDP browser context that owns one verified Playwright page."""

    page_target_id = _page_target_id(page.context, page)
    if not page_target_id:
        return ""
    try:
        targets = list(root_cdp.send("Target.getTargets").get("targetInfos", []))
    except Exception:
        return ""
    page_info = next(
        (item for item in targets if str(item.get("targetId", "")) == page_target_id),
        None,
    )
    return str((page_info or {}).get("browserContextId", ""))


def _page_main_frame_id(page) -> str:
    """Return the main frame ID for one exact Playwright page."""

    session = None
    try:
        session = page.context.new_cdp_session(page)
        tree = session.send("Page.getFrameTree").get("frameTree", {})
        return str(tree.get("frame", {}).get("id", ""))
    except Exception:
        return ""
    finally:
        if session is not None:
            try:
                session.detach()
            except Exception:
                pass


def _owned_download_start_guid(
    events: Iterable[Mapping[str, Any]],
    allowed_frame_ids: Iterable[str],
    trusted_pii: str = "",
) -> str:
    """Select one safe GUID whose start event belongs to the target PDF frame."""

    allowed = {str(value) for value in allowed_frame_ids if str(value)}
    if not allowed:
        return ""
    matches = []
    for event in events:
        if str(event.get("frameId", "")) not in allowed:
            continue
        if trusted_pii and _sciencedirect_current_pii(event.get("url", "")) != trusted_pii:
            continue
        matches.append(event)
    if len(matches) != 1:
        return ""
    guid = str(matches[0].get("guid", "")).strip()
    return guid if guid and Path(guid).name == guid else ""


def _download_completed_without_cancel(
    events: Iterable[Mapping[str, Any]],
    download_guid: str,
) -> bool:
    """Require one GUID to complete and never report cancellation."""

    states = {
        str(event.get("state", ""))
        for event in events
        if str(event.get("guid", "")) == download_guid
    }
    return "completed" in states and "canceled" not in states


def _set_browser_download_behavior(
    root_cdp,
    behavior: Mapping[str, Any],
    browser_context_id: str = "",
    allow_default_context_fallback: bool = False,
) -> str:
    """Apply download behavior, narrowly handling Chromium's default-context quirk."""

    payload = dict(behavior)
    if browser_context_id:
        try:
            root_cdp.send(
                "Browser.setDownloadBehavior",
                {**payload, "browserContextId": browser_context_id},
            )
            return browser_context_id
        except Exception as exc:
            # Persistent default profiles may expose a target context ID that
            # Browser.setDownloadBehavior does not accept.  Retrying without
            # that optional ID applies the behavior to the default context.
            if (
                not allow_default_context_fallback
                or "Failed to find browser context" not in str(exc)
            ):
                raise
    root_cdp.send("Browser.setDownloadBehavior", payload)
    return ""


def _wait_for_stable_guid_download(
    download_dir: Path,
    download_guid: str,
    page,
    timeout_seconds: float = 10,
    required_stable_rounds: int = 3,
) -> Optional[Path]:
    """Return only one exact GUID-named file after repeated stable observations."""

    expected = download_dir / download_guid
    previous_size: Optional[int] = None
    stable_rounds = 0
    deadline = time.monotonic() + max(0.01, float(timeout_seconds))
    while time.monotonic() < deadline:
        files = [path for path in download_dir.iterdir() if path.is_file()]
        if len(files) == 1 and files[0] == expected:
            size = int(expected.stat().st_size)
            if size > 0 and size == previous_size:
                stable_rounds += 1
            else:
                stable_rounds = 0
            previous_size = size
            if stable_rounds >= max(1, int(required_stable_rounds)):
                return expected
        else:
            previous_size = None
            stable_rounds = 0
        page.wait_for_timeout(250)
    return None


def _save_pdf_viewer(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    viewer_ready_timeout_seconds: int = 60,
) -> Optional[Dict[str, str]]:
    """Save one fully loaded browser PDF without opening an OS save dialog."""

    browser = getattr(page.context, "browser", None)
    if browser is None:
        return None
    ready_deadline = time.monotonic() + max(1, int(viewer_ready_timeout_seconds))
    ready = False
    while time.monotonic() < ready_deadline:
        try:
            ready = bool(
                _is_direct_pdf_viewer_url(str(page.url))
                or
                page.evaluate(
                    """
                    () => document.contentType === "application/pdf" ||
                      !!Array.from(document.querySelectorAll("embed"))
                        .find(element => {
                          const rect = element.getBoundingClientRect();
                          const type = (element.getAttribute("type") || "").toLowerCase();
                          const src = (element.getAttribute("src") || "").toLowerCase();
                          return rect.width >= 4 && rect.height >= 4 &&
                            (type.includes("pdf") || src.includes(".pdf"));
                        })
                    """
                )
            )
        except Exception:
            ready = False
        if ready:
            break
        page.wait_for_timeout(500)
    if not ready:
        return None

    memory_saved = _save_chromium_pdf_viewer_memory(
        workspace,
        row,
        browser,
        page,
    )
    if memory_saved is not None:
        return memory_saved

    download_dir = resolve_within(
        workspace.root,
        "_private_runtime/browser_ctrl_s_%s_%s"
        % (safe_filename(row.get("record_id", "record"), 28), timestamp_slug()),
    )
    download_dir.mkdir(parents=True, exist_ok=False)
    root_cdp = None
    applied_browser_context_id = ""
    download_behavior_active = False
    preserve_download_dir = False
    download_starts: List[Mapping[str, Any]] = []
    progress: List[Mapping[str, Any]] = []
    start_handler = lambda event: download_starts.append(event)
    progress_handler = lambda event: progress.append(event)
    try:
        root_cdp = browser.new_browser_cdp_session()
        root_cdp.on("Browser.downloadWillBegin", start_handler)
        root_cdp.on("Browser.downloadProgress", progress_handler)
        page_frame_id = _page_main_frame_id(page)
        if not page_frame_id:
            return None
        browser_context_id = _browser_context_id_for_page(root_cdp, page)
        download_behavior: Dict[str, Any] = {
            "behavior": "allowAndName",
            "downloadPath": str(download_dir),
            "eventsEnabled": True,
        }
        applied_browser_context_id = _set_browser_download_behavior(
            root_cdp,
            download_behavior,
            browser_context_id,
            allow_default_context_fallback=True,
        )
        download_behavior_active = True
        page.bring_to_front()
        viewer_frame_id = _click_chromium_pdf_viewer_download(browser, page, row)
        if not viewer_frame_id:
            workspace.log_event(
                "playwright_pdf_viewer_save_unusable",
                row,
                reason="unique_viewer_download_control_unavailable",
            )
            return None
        workspace.log_event(
            "playwright_click",
            row,
            kind="chromium_pdf_viewer_save",
            label="download",
        )
        allowed_frame_ids = {page_frame_id}
        if viewer_frame_id:
            allowed_frame_ids.add(viewer_frame_id)
        trusted_pii = _trusted_sciencedirect_pii(row)
        start_deadline = time.monotonic() + 15
        download_guid = ""
        while time.monotonic() < start_deadline and not download_guid:
            page.wait_for_timeout(100)
            download_guid = _owned_download_start_guid(
                download_starts,
                allowed_frame_ids,
                trusted_pii,
            )
        if download_guid:
            page.wait_for_timeout(250)
            download_guid = _owned_download_start_guid(
                download_starts,
                allowed_frame_ids,
                trusted_pii,
            )
        if not download_guid:
            workspace.log_event(
                "playwright_pdf_viewer_save_unusable",
                row,
                reason="owned_download_start_not_unique",
                download_start_events=len(download_starts),
            )
            return None
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            page.wait_for_timeout(250)
            owned_progress = [
                item for item in progress if str(item.get("guid", "")) == download_guid
            ]
            if any(str(item.get("state", "")) == "canceled" for item in owned_progress):
                break
            if any(str(item.get("state", "")) == "completed" for item in owned_progress):
                break
        owned_progress = [
            item for item in progress if str(item.get("guid", "")) == download_guid
        ]
        if not _download_completed_without_cancel(owned_progress, download_guid):
            workspace.log_event(
                "playwright_pdf_viewer_save_unusable",
                row,
                reason="download_not_completed",
                progress_events=len(owned_progress),
            )
            return None
        # Chromium may emit completed just before the GUID-named file reaches
        # the filesystem.  Require that exact file to be the only stable entry.
        downloaded_file = _wait_for_stable_guid_download(
            download_dir,
            download_guid,
            page,
        )
        files = [path for path in download_dir.iterdir() if path.is_file()]
        if downloaded_file is None:
            workspace.log_event(
                "playwright_pdf_viewer_save_unusable",
                row,
                reason="download_file_not_stable",
                file_count=len(files),
            )
            return None
        valid = [
            path
            for path in (downloaded_file,)
            if is_pdf_file(
                path,
                min_bytes=int(workspace.config.get("download", {}).get("min_pdf_bytes", 1024)),
                max_bytes=int(workspace.config.get("download", {}).get("max_pdf_bytes", 0)),
            )
        ]
        if len(files) != 1 or len(valid) != 1:
            preserve_download_dir = True
            candidate_size = 0
            has_pdf_magic = False
            has_pdf_eof = False
            try:
                candidate_size = int(downloaded_file.stat().st_size)
                with downloaded_file.open("rb") as handle:
                    head = handle.read(32)
                    handle.seek(max(0, candidate_size - 4096))
                    tail = handle.read()
                has_pdf_magic = head.lstrip().startswith(b"%PDF")
                has_pdf_eof = b"%%EOF" in tail
            except OSError:
                pass
            workspace.log_event(
                "playwright_pdf_viewer_save_unusable",
                row,
                reason="invalid_file_inventory",
                file_count=len(files),
                valid_pdf_count=len(valid),
                candidate_size=candidate_size,
                has_pdf_magic=has_pdf_magic,
                has_pdf_eof=has_pdf_eof,
                temporary_directory_retained=True,
            )
            return None
        _set_browser_download_behavior(
            root_cdp,
            {"behavior": "default"},
            applied_browser_context_id,
        )
        download_behavior_active = False
        return import_visible_pdf(workspace, row["record_id"], valid[0])
    except Exception:
        return None
    finally:
        if root_cdp is not None:
            if download_behavior_active:
                try:
                    _set_browser_download_behavior(
                        root_cdp,
                        {"behavior": "default"},
                        applied_browser_context_id,
                    )
                    download_behavior_active = False
                except Exception as exc:
                    preserve_download_dir = True
                    workspace.log_event(
                        "playwright_download_behavior_reset_failed",
                        row,
                        error_type=type(exc).__name__,
                        temporary_directory_retained=True,
                    )
            try:
                root_cdp.remove_listener("Browser.downloadWillBegin", start_handler)
            except Exception:
                pass
            try:
                root_cdp.remove_listener("Browser.downloadProgress", progress_handler)
            except Exception:
                pass
            try:
                root_cdp.detach()
            except Exception:
                pass
        if not preserve_download_dir:
            try:
                shutil.rmtree(download_dir)
            except FileNotFoundError:
                pass
            except OSError as exc:
                workspace.log_event(
                    "playwright_download_directory_cleanup_failed",
                    row,
                    error_type=type(exc).__name__,
                    temporary_directory_retained=True,
                )


def _retain_popup_result(result: Mapping[str, str], popup) -> Dict[str, str]:
    """Keep an unresolved owned popup available when its opener has closed."""
    try:
        target_id = _page_target_id(popup.context, popup)
    except Exception:
        target_id = ""
    if not target_id:
        return dict(result)
    return {**result, _RETAINED_TARGET_FIELD: target_id}


def _handle_popup_page(
    workspace: Workspace,
    row: Mapping[str, str],
    tracked_page,
    popup,
    popup_depth: int,
) -> Dict[str, str]:
    """Handle one publisher popup and copy unresolved state to the tracked tab."""
    try:
        popup.wait_for_load_state("domcontentloaded", timeout=5000)
    except Exception:
        pass
    try:
        tracked_url = str(tracked_page.url)
    except Exception:
        tracked_url = str(row.get("article_url") or row.get("source_url") or ("https://doi.org/%s" % row.get("doi", "")))
    try:
        validate_candidate_url(
            str(popup.url),
            tracked_url,
            str(row.get("publisher", "generic")),
        )
    except Exception:
        try:
            popup.close()
        except Exception:
            pass
        return workspace.update_row(
            row["record_key"],
            status="page_confirmation_needed",
            state_detail="playwright_popup_url_rejected",
            last_error="",
        )
    popup_probe = _probe(popup)
    if (
        popup_probe["state"] == "unknown"
        and str(row.get("publisher", "")).lower() == "elsevier"
        and "/pdfft" in str(popup.url).lower()
    ):
        settle_deadline = time.monotonic() + 20
        while time.monotonic() < settle_deadline and popup_probe["state"] == "unknown":
            popup.wait_for_timeout(500)
            popup_probe = _probe(popup)
    _save_page_probe(workspace, row, "popup", popup, popup_probe)
    if popup_probe["state"] in ("article", "pdf") and popup_depth < 2:
        result = _automate_ordinary_page(workspace, row, popup, popup_depth=popup_depth + 1)
        if result.get("status") == "downloaded":
            try:
                popup.close()
            except Exception:
                pass
            return result
        if result.get(_RETAINED_TARGET_FIELD):
            try:
                popup.close()
            except Exception:
                pass
            return result
    elif popup_probe["state"] in _RETAINED_BLOCKED_STATES:
        result = workspace.update_row(
            row["record_key"],
            status=popup_probe["state"],
            state_detail=":".join(popup_probe["signals"])[:500],
            last_error="",
        )
    else:
        result = workspace.update_row(
            row["record_key"],
            status="page_confirmation_needed",
            state_detail="playwright_popup_%s" % popup_probe["state"],
            last_error="",
        )

    retained_result = _retain_popup_result(result, popup)
    if retained_result.get(_RETAINED_TARGET_FIELD):
        try:
            tracked_page.close()
        except Exception:
            pass
        if _page_is_closed(tracked_page):
            if _page_is_closed(popup):
                raise PlaywrightBatchError(
                    "The retained popup closed with its opener before ownership could transfer"
                )
            return retained_result

    # Prefer the original owned tab.  Some publisher popups close their opener;
    # in that case keep the popup live and return its CDP target to the batch.
    if _page_is_closed(tracked_page):
        return _retain_popup_result(result, popup)
    try:
        popup_url = str(popup.url)
        validate_public_http_url(popup_url)
        try:
            tracked_page.goto(popup_url, wait_until="commit", timeout=15000)
        except Exception:
            pass
        if _page_is_closed(tracked_page):
            return _retain_popup_result(result, popup)
        adopted = _probe(tracked_page)
        if adopted["state"] in _RETAINED_BLOCKED_STATES:
            result = workspace.update_row(
                row["record_key"],
                status=adopted["state"],
                state_detail=":".join(adopted["signals"])[:500],
                last_error="",
            )
    except Exception:
        if _page_is_closed(tracked_page):
            return _retain_popup_result(result, popup)
        result = workspace.update_row(
            row["record_key"],
            status="page_confirmation_needed",
            state_detail="playwright_popup_could_not_be_adopted",
            last_error="",
        )
    if _page_is_closed(tracked_page):
        return _retain_popup_result(result, popup)
    try:
        popup.close()
    except Exception:
        pass
    return result


def _sciencedirect_article_pii(value: object) -> str:
    match = _SCIENCEDIRECT_ARTICLE_PII_RE.search(str(value or ""))
    return match.group(1).casefold() if match else ""


def _find_sciencedirect_manual_pdf_page(
    context,
    row: Mapping[str, str],
    article_page,
):
    """Find one user-opened current-article PDF target without guessing."""

    if str(row.get("publisher", "")).strip().lower() != "elsevier":
        return None
    pii = ""
    for value in (
        getattr(article_page, "url", ""),
        row.get("article_url", ""),
        row.get("source_url", ""),
    ):
        pii = _sciencedirect_article_pii(value)
        if pii:
            break
    if not pii:
        return None
    matches = []
    for candidate in list(context.pages):
        if candidate is article_page or _page_is_closed(candidate):
            continue
        raw_url = str(getattr(candidate, "url", ""))
        parsed = urlparse(raw_url)
        host = (parsed.hostname or "").lower().rstrip(".")
        allowed_host = any(
            host == suffix or host.endswith("." + suffix)
            for suffix in ("sciencedirect.com", "sciencedirectassets.com", "elsevier.com")
        )
        url = raw_url.casefold()
        pdf_route = (
            "/pdfft" in url
            or parsed.path.casefold().endswith(".pdf")
            or host == "pdf.sciencedirectassets.com"
        )
        if allowed_host and pdf_route and pii in url:
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def _dismiss_sciencedirect_recommendation_modal(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
) -> bool:
    """Close only the known recommendation overlay that lists other articles."""

    if str(row.get("publisher", "")).lower() != "elsevier":
        return False
    try:
        overlays = page.locator(".ReactModal__Overlay[aria-modal='true']")
        visible = [overlays.nth(index) for index in range(overlays.count()) if overlays.nth(index).is_visible()]
        if len(visible) != 1:
            return False
        overlay = visible[0]
        text = " ".join(overlay.inner_text(timeout=3000).split()).casefold()
        if "other users also viewed these articles" not in text:
            return False
        close = overlay.locator("button[aria-label='close window']")
        if close.count() != 1 or not close.is_visible():
            return False
        close.click(timeout=10000)
        page.wait_for_timeout(400)
        workspace.log_event(
            "playwright_click",
            row,
            kind="dismiss_article_recommendations",
            label="close window",
        )
        return True
    except Exception:
        return False


def _automate_ordinary_page(
    workspace: Workspace,
    row: Mapping[str, str],
    page,
    popup_depth: int = 0,
) -> Dict[str, str]:
    probe = _probe(page)
    if probe["state"] in ("challenge", "login", "cookie_auth_missing"):
        return workspace.update_row(row["record_key"], status=probe["state"], state_detail=":".join(probe["signals"])[:500], last_error="")
    if probe["state"] not in ("article", "pdf"):
        status = _persistent_probe_status(probe["state"])
        return workspace.update_row(
            row["record_key"],
            status=status,
            state_detail=("playwright_%s_before_ordinary_action" % probe["state"])[:500],
            last_error="",
        )
    consent, consent_label = _find_cookie_control(page)
    if consent is not None:
        probe = _probe(page)
        if probe["state"] not in ("article", "pdf"):
            status = _persistent_probe_status(probe["state"])
            return workspace.update_row(row["record_key"], status=status, state_detail="playwright_state_changed_before_cookie", last_error="")
        consent, consent_label = _find_cookie_control(page)
    if consent is not None:
        try:
            consent.click(timeout=10000)
        except Exception:
            return workspace.update_row(
                row["record_key"],
                status="page_confirmation_needed",
                state_detail="playwright_cookie_click_not_completed",
                last_error="",
            )
        workspace.log_event("playwright_click", row, kind="cookie_consent", label=consent_label[:80])
        page.wait_for_timeout(800)
        probe = _probe(page)
        if probe["state"] not in ("article", "pdf"):
            return workspace.update_row(
                row["record_key"],
                status=_persistent_probe_status(probe["state"]),
                state_detail=":".join(probe["signals"])[:500],
                last_error="",
            )
    if probe["state"] == "article" and _dismiss_sciencedirect_recommendation_modal(
        workspace,
        row,
        page,
    ):
        probe = _probe(page)
        if probe["state"] != "article":
            status = _persistent_probe_status(probe["state"])
            return workspace.update_row(
                row["record_key"],
                status=status,
                state_detail="playwright_state_changed_after_recommendation_close",
                last_error="",
            )
    if probe["state"] == "article":
        publisher = str(row.get("publisher", "generic")).strip().lower()
        direct_fetch_allowed = not _direct_fetch_disabled(workspace, publisher)
        if direct_fetch_allowed:
            pdf, decision, _ = _select_pdf_control(
                page,
                probe,
                ARTICLE_PDF,
                str(row.get("publisher", "generic")),
            )
            if pdf is None:
                fetched = _fetch_ranked_pdf_candidate(
                    workspace,
                    row,
                    page,
                    timeout_ms=15000,
                )
                if fetched is not None:
                    workspace.log_event("playwright_browser_context_fetch", row, kind="ranked_article_pdf")
                    return fetched
                _remember_direct_fetch_failure(
                    workspace,
                    publisher,
                    skip_auto_verification_on_real_challenge=publisher == "elsevier",
                )
                return workspace.update_row(
                    row["record_key"],
                    status="page_confirmation_needed",
                    state_detail=("playwright_article_pdf_%s:%s" % (decision.get("status", "none"), decision.get("reason", "")))[:500],
                )
        # Reclassify and resolve the locator from fresh evidence immediately
        # before the click.  A challenge transition therefore cancels it.
        probe = _probe(page)
        if probe["state"] != "article":
            return workspace.update_row(
                row["record_key"],
                status=_persistent_probe_status(probe["state"]),
                state_detail=(":".join(probe["signals"]) or "playwright_article_state_changed")[:500],
                last_error="",
            )
        pdf, decision, _ = _select_pdf_control(page, probe, ARTICLE_PDF, str(row.get("publisher", "generic")))
        if pdf is None:
            return workspace.update_row(row["record_key"], status="page_confirmation_needed", state_detail=("playwright_article_recheck_%s" % decision.get("status", "none"))[:500])
        if direct_fetch_allowed:
            fetched = _fetch_ranked_pdf_candidate(
                workspace,
                row,
                page,
                timeout_ms=15000,
            )
            if fetched is not None:
                workspace.log_event(
                    "playwright_browser_context_fetch",
                    row,
                    kind="ranked_article_pdf_before_click",
                )
                return fetched
            _remember_direct_fetch_failure(
                workspace,
                publisher,
                skip_auto_verification_on_real_challenge=publisher == "elsevier",
            )
            direct_fetch_allowed = False
        selected = decision.get("selected") or {}
        label = str(selected.get("label", "pdf"))
        click_started = time.monotonic()
        download, popup = _click_for_download(page, pdf)
        _record_stage_timing(
            workspace,
            row,
            "article_pdf_click",
            click_started,
            transition="download" if download is not None else ("popup" if popup is not None else "navigation"),
        )
        workspace.log_event("playwright_click", row, kind="pdf", label=label[:80])
        if download is not None:
            return _import_download(workspace, row["record_id"], download)
        if popup is not None:
            return _handle_popup_page(workspace, row, page, popup, popup_depth)
        probe = _probe(page)
        if probe["state"] in _PERSISTABLE_NONORDINARY_STATES:
            return workspace.update_row(
                row["record_key"],
                status=_persistent_probe_status(probe["state"]),
                state_detail=":".join(probe["signals"])[:500],
                last_error="",
            )
        # Some publisher ePDF controls navigate to an in-page reader without
        # emitting a browser download event.  Reuse the same ranked PDF route
        # through authenticated fetch before declaring the click unresolved.
        if direct_fetch_allowed:
            fetched = _fetch_ranked_pdf_candidate(
                workspace,
                row,
                page,
                timeout_ms=15000,
            )
            if fetched is not None:
                workspace.log_event("playwright_browser_context_fetch", row, kind="ranked_article_pdf_after_click")
                return fetched
            _remember_direct_fetch_failure(workspace, publisher)
            direct_fetch_allowed = False
    if probe["state"] == "pdf":
        publisher = str(row.get("publisher", "generic")).strip().lower()
        direct_fetch_allowed = not _direct_fetch_disabled(workspace, publisher)
        download_button, decision, _ = _select_pdf_control(
            page,
            probe,
            VIEWER_DOWNLOAD,
            str(row.get("publisher", "generic")),
        )
        if download_button is None:
            if direct_fetch_allowed:
                fetched = _fetch_ranked_pdf_candidate(
                    workspace,
                    row,
                    page,
                    timeout_ms=15000,
                )
                if fetched is not None:
                    workspace.log_event("playwright_browser_context_fetch", row, kind="ranked_viewer_pdf")
                    return fetched
                fetched = _fetch_current_pdf(
                    workspace,
                    row,
                    page,
                    timeout_ms=15000,
                )
                if fetched is not None:
                    workspace.log_event("playwright_browser_context_fetch", row, kind="pdf")
                    return fetched
                _remember_direct_fetch_failure(
                    workspace,
                    publisher,
                    skip_auto_verification_on_real_challenge=publisher == "elsevier",
                )
            viewer_started = time.monotonic()
            saved = _save_pdf_viewer(workspace, row, page)
            _record_stage_timing(
                workspace,
                row,
                "viewer_save",
                viewer_started,
                result_status=str((saved or {}).get("status", "unusable")),
            )
            if saved is not None:
                return saved
            return workspace.update_row(
                row["record_key"],
                status="page_confirmation_needed",
                state_detail=("playwright_viewer_download_%s:%s" % (decision.get("status", "none"), decision.get("reason", "")))[:500],
            )
        probe = _probe(page)
        if probe["state"] != "pdf":
            return workspace.update_row(
                row["record_key"],
                status=_persistent_probe_status(probe["state"]),
                state_detail=(":".join(probe["signals"]) or "playwright_viewer_state_changed")[:500],
                last_error="",
            )
        download_button, decision, _ = _select_pdf_control(page, probe, VIEWER_DOWNLOAD, str(row.get("publisher", "generic")))
        if download_button is None:
            return workspace.update_row(row["record_key"], status="page_confirmation_needed", state_detail=("playwright_viewer_recheck_%s" % decision.get("status", "none"))[:500])
        selected = decision.get("selected") or {}
        label = str(selected.get("label", "download"))
        click_started = time.monotonic()
        download, popup = _click_for_download(page, download_button)
        _record_stage_timing(
            workspace,
            row,
            "viewer_download_click",
            click_started,
            transition="download" if download is not None else ("popup" if popup is not None else "unobserved"),
        )
        workspace.log_event("playwright_click", row, kind="viewer_download", label=label[:80])
        if download is not None:
            return _import_download(workspace, row["record_id"], download)
        if popup is not None:
            return _handle_popup_page(workspace, row, page, popup, popup_depth)
        probe = _probe(page)
        if probe["state"] in _PERSISTABLE_NONORDINARY_STATES:
            return workspace.update_row(
                row["record_key"],
                status=_persistent_probe_status(probe["state"]),
                state_detail=":".join(probe["signals"])[:500],
                last_error="",
            )
        if direct_fetch_allowed:
            fetched = _fetch_current_pdf(
                workspace,
                row,
                page,
                timeout_ms=15000,
            )
            if fetched is not None:
                workspace.log_event("playwright_browser_context_fetch", row, kind="pdf")
                return fetched
            _remember_direct_fetch_failure(
                workspace,
                publisher,
                skip_auto_verification_on_real_challenge=publisher == "elsevier",
            )
        viewer_started = time.monotonic()
        saved = _save_pdf_viewer(workspace, row, page)
        _record_stage_timing(
            workspace,
            row,
            "viewer_save",
            viewer_started,
            result_status=str((saved or {}).get("status", "unusable")),
        )
        if saved is not None:
            return saved
        probe = _probe(page)
        if probe["state"] in _PERSISTABLE_NONORDINARY_STATES:
            return workspace.update_row(
                row["record_key"],
                status=_persistent_probe_status(probe["state"]),
                state_detail=":".join(probe["signals"])[:500],
                last_error="",
            )
    return workspace.update_row(row["record_key"], status="page_confirmation_needed", state_detail="playwright_download_not_observed")


def _automate_page_safely(workspace: Workspace, row: Mapping[str, str], page) -> Dict[str, str]:
    """Isolate one publisher-page failure so the other four channels continue."""
    started = time.monotonic()
    try:
        result = _automate_ordinary_page(workspace, row, page)
    except Exception as exc:
        workspace.log_event(
            "playwright_page_automation_failed",
            row,
            error_type=type(exc).__name__,
        )
        result = workspace.update_row(
            row["record_key"],
            status="page_confirmation_needed",
            state_detail="playwright_page_automation_failed:%s" % type(exc).__name__,
            last_error="",
        )
    result = _apply_elsevier_permission_recovery(workspace, row, result)
    if not _result_requires_retained_page(result):
        _close_resolved_page(page)
    _record_stage_timing(
        workspace,
        row,
        "ordinary_automation",
        started,
        result_status=str(result.get("status", "unknown")),
    )
    return result


def _run_playwright_batch_impl(
    workspace: Workspace,
    source_user_data: Optional[Path] = None,
    source_profile: str = "Default",
    batch_size: int = 5,
    ids: Optional[Iterable[str]] = None,
    publishers: Optional[Iterable[str]] = None,
    include_elsevier: bool = False,
    checkpoints_seconds: Sequence[int] = DEFAULT_CHALLENGE_CHECKPOINTS,
    authorize_session_transfer: bool = False,
    source_browser_closed: bool = False,
    reuse_live_edge_session: bool = False,
    reuse_private_chromium_session: bool = False,
    human_challenge_review: bool = False,
    recover_missing_retained_targets: bool = False,
) -> Dict[str, Any]:
    if human_challenge_review and not reuse_private_chromium_session:
        raise PlaywrightBatchError("Human challenge review requires the retained private Chromium session")
    if recover_missing_retained_targets and not reuse_private_chromium_session:
        raise PlaywrightBatchError("Missing retained targets can be recovered only in the retained private Chromium session")
    if reuse_private_chromium_session and (reuse_live_edge_session or source_user_data is not None or source_browser_closed):
        raise PlaywrightBatchError("Private Chromium reuse cannot be combined with Edge session transfer inputs")
    if not reuse_private_chromium_session and authorize_session_transfer is not True:
        raise PlaywrightBatchError("Same-user Edge session transfer requires --authorize-session-transfer")
    live_edge_session: Optional[Dict[str, Any]] = None
    if reuse_private_chromium_session:
        source_root: Optional[Path] = None
    elif reuse_live_edge_session:
        if source_user_data is not None:
            raise PlaywrightBatchError("Live Edge reuse does not accept a separate source user-data path")
        if source_browser_closed:
            raise PlaywrightBatchError("Live Edge reuse cannot also require a closed source browser")
        live_edge_session = validate_live_edge_session(workspace, require_confirmed=True)
        source_root: Optional[Path] = None
    else:
        if source_user_data is None:
            raise PlaywrightBatchError("Legacy Edge session transfer requires --source-user-data")
        source_root, _ = assert_source_browser_closed(
            source_user_data,
            source_profile,
            confirmed=source_browser_closed,
        )
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PlaywrightBatchError("Playwright is missing; rerun through paper_download_launcher.py") from exc
    session_path = workspace.root / "playwright_batch_session.json"
    retained_session = read_json(session_path, {}) if reuse_private_chromium_session else {}
    explicit_ids = any(str(value).strip() for value in (ids or ()))
    selection_limited_publishers = (
        set()
        if explicit_ids
        else {
            str(value).strip().lower()
            for value in retained_session.get("limited_publishers", [])
            if str(value).strip()
        }
    )
    existing_page_map: List[Mapping[str, Any]] = []
    recovered_deferred_pages: List[Dict[str, Any]] = []
    profile_restarted_at = ""
    if reuse_private_chromium_session:
        retained_endpoint = _validated_warm_private_session(retained_session)
        existing_page_map = list(retained_session.get("pages", []))
        (
            retained_count,
            selection_excluded_record_ids,
            stopped_profile_recovery,
        ) = _selection_retained_ownership(retained_session, ids)
    else:
        retained_endpoint = ""
        retained_count = 0
        selection_excluded_record_ids = set()
        stopped_profile_recovery = False
    prior_retained_blocked, prior_retained_manual = _normalize_prior_retained_metadata(
        retained_session
    )
    available_slots = _available_batch_slots(batch_size, retained_count)
    if available_slots:
        try:
            rows = _select_representatives(
                workspace,
                available_slots,
                ids,
                publishers,
                include_elsevier,
                excluded_record_ids=selection_excluded_record_ids,
                excluded_publishers=selection_limited_publishers,
            )
        except NoRunnableRecordsError:
            if not existing_page_map:
                raise
            rows = []
    else:
        rows = []
    if not reuse_private_chromium_session:
        validate_login_confirmation(
            workspace,
            (str(item.get("publisher", "generic")) for item in rows),
            source_profile,
            source_user_data=source_root,
            live_session=live_edge_session,
        )
    record_rows: List[Tuple[Dict[str, Any], Dict[str, str]]] = []
    for item in rows:
        matched = workspace.selected_rows(
            statuses=("pending", "failed", "browser_needed", "login", "challenge", "cookie_auth_missing", "daily_limit", "page_confirmation_needed", "retry_exhausted"),
            ids=(str(item["record_id"]),),
        )
        if matched:
            record_rows.append((item, matched[0]))
    if not record_rows and not existing_page_map:
        raise PlaywrightBatchError("Selected records are no longer runnable")
    stopped_profile_sentinel_ids = {
        str(row.get("record_id", ""))
        for _, row in record_rows
        if stopped_profile_recovery and str(row.get("status", "")) == "daily_limit"
    }
    defer_selection_ids = _selection_phase_defer_ids(
        [row for _, row in record_rows],
        ids,
        continuation=bool(reuse_private_chromium_session),
    )

    checkpoints = sorted({max(1, int(value)) for value in checkpoints_seconds})
    if not checkpoints:
        raise ValueError("At least one challenge checkpoint is required")
    if reuse_private_chromium_session:
        profile, profile_relative = _validated_retained_profile(workspace, retained_session)
    else:
        profile = _managed_profile(workspace)
        profile_relative = _profile_relative_path(workspace, profile)
    if not reuse_private_chromium_session:
        _assert_no_live_retained_session(session_path)
    with sync_playwright() as playwright:
        edge_process = None
        edge_browser = None
        source_cookies = []
        if not reuse_private_chromium_session:
            try:
                if live_edge_session is not None:
                    edge_browser, source_context = _connect_live_edge_cookie_context(
                        playwright,
                        live_edge_session,
                    )
                else:
                    edge_executable = _edge_executable()
                    edge_port = _free_port()
                    edge_process = launch_cdp_browser(
                        edge_executable,
                        source_root,
                        edge_port,
                        profile=source_profile,
                    )
                    edge_endpoint = _wait_cdp(edge_port)
                    edge_browser = playwright.chromium.connect_over_cdp(edge_endpoint)
                    source_context = edge_browser.contexts[0]

                # Values remain in browser memory.  Legacy mode stops only its
                # temporary Edge; live mode leaves the user's Edge running.
                publisher_names = [item["publisher"] for item, _ in record_rows]
                record_urls = [
                    row.get("article_url") or row.get("source_url") or ""
                    for _, row in record_rows
                ]
                authorized_record_urls = _authorized_record_cookie_urls(
                    publisher_names,
                    record_urls,
                )
                source_cookies = [
                    cookie
                    for cookie in source_context.cookies(
                        _cookie_scope_urls(publisher_names, authorized_record_urls)
                    )
                    if _allowed_cookie(
                        cookie,
                        publisher_names,
                        authorized_record_urls,
                    )
                ]
            finally:
                _release_source_edge(
                    edge_browser,
                    edge_process,
                    keep_source_open=live_edge_session is not None,
                )

        chromium_process = None
        if reuse_private_chromium_session:
            expected_pid = int(retained_session["chromium_pid"])
            if _pid_is_running(expected_pid):
                chromium_endpoint = retained_endpoint
                browser = playwright.chromium.connect_over_cdp(chromium_endpoint, timeout=10000)
                chromium_cdp_pid = _cdp_browser_pid(browser)
                if chromium_cdp_pid != expected_pid:
                    raise PlaywrightBatchError("Retained private Chromium PID does not match the recorded session")
            else:
                # The old targets cannot survive a browser exit.  Preserve
                # their manifest states for the final human queue, restart the
                # same browser-owned profile, and continue only ordinary rows.
                chromium_port = _free_port()
                chromium_process = launch_cdp_browser(playwright.chromium.executable_path, profile, chromium_port)
                _ACTIVE_PRIVATE_PROCESSES.add(chromium_process)
                chromium_endpoint = _wait_cdp(chromium_port)
                browser = playwright.chromium.connect_over_cdp(chromium_endpoint)
                chromium_cdp_pid = _cdp_browser_pid(browser)
                if not chromium_cdp_pid or chromium_cdp_pid != int(chromium_process.pid):
                    raise PlaywrightBatchError("Restarted private Chromium CDP PID did not match the launched process")
                recovered_deferred_pages = [
                    {"record_id": str(item.get("record_id", ""))}
                    for item in existing_page_map
                    if str(item.get("record_id", ""))
                ]
                existing_page_map = []
                prior_retained_blocked = []
                prior_retained_manual = []
                profile_restarted_at = utc_now()
                retained_session = {
                    **retained_session,
                    "requires_user": False,
                    "session_retained": True,
                    "warm_session": True,
                    "chromium_cdp_endpoint": chromium_endpoint,
                    "chromium_pid": chromium_cdp_pid,
                    "chromium_profile_root": profile_relative,
                    "pages": [],
                    "still_challenge": [],
                    "still_blocked": [],
                    "manual_review": [],
                    "deferred_after_profile_restart": recovered_deferred_pages,
                    "private_profile_restart_count": int(
                        retained_session.get("private_profile_restart_count", 0) or 0
                    )
                    + 1,
                    "private_profile_restarted_at": profile_restarted_at,
                    "next_step": "Stopped private Chromium restarted with its retained profile; ordinary browser queue continues.",
                }
                atomic_write_json(session_path, retained_session)
        else:
            chromium_port = _free_port()
            chromium_process = launch_cdp_browser(playwright.chromium.executable_path, profile, chromium_port)
            _ACTIVE_PRIVATE_PROCESSES.add(chromium_process)
            chromium_endpoint = _wait_cdp(chromium_port)
            browser = playwright.chromium.connect_over_cdp(chromium_endpoint)
            chromium_cdp_pid = _cdp_browser_pid(browser)
            if not chromium_cdp_pid or chromium_cdp_pid != int(chromium_process.pid):
                raise PlaywrightBatchError("Private Chromium CDP PID did not match the launched process")
        context = browser.contexts[0]
        limited_publishers = set(selection_limited_publishers)
        if profile_restarted_at:
            _close_restarted_profile_tabs(context)
        if existing_page_map:
            live_target_ids = {
                _page_target_id(context, page)
                for page in context.pages
                if not _page_is_closed(page)
            }
            missing_page_map = [
                dict(item)
                for item in existing_page_map
                if str(item.get("target_id", "")) not in live_target_ids
            ]
            if missing_page_map and not recover_missing_retained_targets:
                raise PlaywrightBatchError(
                    "A retained target is no longer owned by the recorded private Chromium"
                )
            if missing_page_map:
                missing_record_ids = {
                    str(item.get("record_id", ""))
                    for item in missing_page_map
                    if str(item.get("record_id", ""))
                }
                existing_page_map = [
                    item
                    for item in existing_page_map
                    if str(item.get("target_id", "")) in live_target_ids
                ]
                retained_record_ids = {
                    str(item.get("record_id", ""))
                    for item in existing_page_map
                }
                prior_retained_blocked = [
                    item
                    for item in prior_retained_blocked
                    if str(item.get("record_id", "")) in retained_record_ids
                ]
                prior_retained_manual = [
                    item
                    for item in prior_retained_manual
                    if str(item.get("record_id", "")) in retained_record_ids
                ]
                retained_session = {
                    **retained_session,
                    "pages": existing_page_map,
                    "still_blocked": prior_retained_blocked,
                    "still_challenge": [
                        item
                        for item in prior_retained_blocked
                        if str(item.get("state", "")) == "challenge"
                    ],
                    "manual_review": prior_retained_manual,
                    "deferred_after_controller_interrupt": [
                        {"record_id": record_id}
                        for record_id in sorted(missing_record_ids)
                    ],
                    "recovered_missing_targets_at": utc_now(),
                }
                atomic_write_json(session_path, retained_session)
                for record_id in sorted(missing_record_ids):
                    matched = workspace.selected_rows(
                        statuses=(
                            "pending",
                            "failed",
                            "browser_needed",
                            "login",
                            "challenge",
                            "cookie_auth_missing",
                            "daily_limit",
                            "page_confirmation_needed",
                            "retry_exhausted",
                        ),
                        ids=(record_id,),
                    )
                    if matched:
                        workspace.log_event(
                            "playwright_missing_retained_target_deferred",
                            matched[0],
                        )
            # Retained challenge/login/manual targets own their live slots.
            # Never close them merely to launch an ordinary continuation row.
            (
                existing_page_map,
                retained_entries,
                retained_results,
            ) = _resume_retained_pages_in_context(
                workspace,
                context,
                existing_page_map,
                human_challenge_review,
            )
            prior_retained_blocked, prior_retained_manual = _partition_retained_metadata(
                retained_entries
            )
            limited_publishers.update(
                _daily_limit_publishers(retained_entries, workspace.load_manifest())
            )
            retained_count = len(existing_page_map)
            available_after_reprobe = _available_batch_slots(batch_size, retained_count)
            if limited_publishers:
                record_rows = [
                    (item, row)
                    for item, row in record_rows
                    if str(item.get("publisher", "generic")).strip().lower()
                    not in limited_publishers
                ]
            if available_after_reprobe > len(record_rows):
                selected_ids = {str(row.get("record_id", "")) for _, row in record_rows}
                try:
                    additional = _select_representatives(
                        workspace,
                        available_after_reprobe,
                        ids,
                        publishers,
                        include_elsevier,
                        excluded_record_ids=_retained_record_ids(
                            {"pages": existing_page_map}
                        )
                        | selected_ids,
                        excluded_publishers=limited_publishers,
                    )
                except PlaywrightBatchError:
                    additional = []
                for item in additional:
                    if (
                        str(item.get("publisher", "generic")).strip().lower()
                        in limited_publishers
                    ):
                        continue
                    matched = workspace.selected_rows(
                        statuses=(
                            "pending",
                            "failed",
                            "browser_needed",
                            "login",
                            "challenge",
                            "cookie_auth_missing",
                            "daily_limit",
                            "page_confirmation_needed",
                            "retry_exhausted",
                        ),
                        ids=(str(item["record_id"]),),
                    )
                    if matched and matched[0]["record_id"] not in selected_ids:
                        record_rows.append((item, matched[0]))
                        selected_ids.add(matched[0]["record_id"])
                    if len(record_rows) >= available_after_reprobe:
                        break
        else:
            retained_results = []
        retry_rows = [
            pair for pair in record_rows if _is_elsevier_permission_retry(pair[1])
        ]
        ordinary_rows = [
            pair for pair in record_rows if not _is_elsevier_permission_retry(pair[1])
        ]
        if retry_rows and ordinary_rows:
            # Explicit mixed selections still honor the entitlement-retry
            # barrier.  The retry records remain runnable for the next round.
            record_rows = ordinary_rows
            retry_rows = []
        if retry_rows and existing_page_map:
            # A full close/reopen round must never destroy retained
            # challenge/login/manual ownership.  Finish those targets first.
            record_rows = []
            retry_rows = []
        # Keep Chromium's initial blank page alive.  With a CDP-attached
        # persistent context, closing the only target can invalidate the
        # context and make Target.createTarget fail on the next new_page().
        if source_cookies:
            context.add_cookies(source_cookies)
        cookie_count = len(source_cookies)
        source_cookies.clear()
        del source_cookies

        pages = []
        if retry_rows:
            closed_for_retry = _reset_elsevier_permission_retry_pages(context)
            for _, row in retry_rows:
                workspace.log_event(
                    "elsevier_permission_retry_page_reset",
                    row,
                    retry_round=_permission_retry_round(row),
                    closed_task_pages=closed_for_retry,
                )
        launch_started = time.monotonic()
        for item, row in record_rows:
            if pages:
                _sleep_open_stagger()
            page = context.new_page()
            navigation_started = _start_trusted_doi_navigation(
                context,
                page,
                row["doi"],
            )
            pages.append((item, row, page))
            workspace.log_event(
                "playwright_batch_launch",
                row,
                publisher=item["publisher"],
                navigation_started=navigation_started,
            )
            _record_stage_timing(
                workspace,
                row,
                "launch",
                launch_started,
                slot=len(pages),
            )

        started = time.monotonic()
        checks = []
        latest: Dict[str, Dict[str, Any]] = {}
        processed = set()
        imported = list(retained_results)
        replacement_target_ids: Dict[str, str] = {}

        initial_rows = []
        initial_pending = []
        for item, row, page in pages:
            probe_started = time.monotonic()
            probe = _probe(page)
            _save_page_probe(workspace, row, "initial", page, probe)
            if not human_challenge_review:
                probe = _maybe_auto_verify_challenge(workspace, row, page, probe, "initial")
            _record_stage_timing(
                workspace,
                row,
                "first_classification",
                probe_started,
                observed_state=str(probe.get("state", "unknown")),
            )
            latest[row["record_key"]] = probe
            if probe["state"] in ("challenge", "login", "cookie_auth_missing"):
                workspace.update_row(
                    row["record_key"],
                    status=probe["state"],
                    state_detail=":".join(probe["signals"])[:500],
                    last_error="",
                )
            elif probe["state"] == "daily_limit":
                workspace.update_row(
                    row["record_key"],
                    status="daily_limit",
                    state_detail=":".join(probe["signals"])[:500],
                    last_error="",
                )
                limited_publishers.add(
                    str(item.get("publisher", "generic")).strip().lower()
                    or "generic"
                )
            elif probe["state"] == "access_denied":
                denied = workspace.update_row(
                    row["record_key"],
                    status="access_denied",
                    state_detail=":".join(probe["signals"])[:500],
                    last_error="",
                )
                result = _apply_elsevier_permission_recovery(
                    workspace,
                    row,
                    denied,
                )
                imported.append(result)
                processed.add(row["record_key"])
                latest[row["record_key"]] = {
                    "state": str(result.get("status", "access_denied")),
                    "signals": [str(result.get("state_detail", ""))[:250]],
                }
                _close_resolved_page(page)
            elif probe["state"] in ("article", "pdf"):
                initial_pending.append((item, row, page, probe))
            effective_probe = latest.get(row["record_key"], probe)
            initial_rows.append(
                {
                    "record_id": row["record_id"],
                    "publisher": item["publisher"],
                    "state": effective_probe["state"],
                    "signals": effective_probe["signals"],
                }
            )

        recovery_new_map = _build_retained_page_map(
            context,
            [(row, page) for _, row, page in pages],
            {
                str(row["record_id"])
                for _, row, _ in pages
                if row["record_key"] not in processed
            },
        )
        recovery_page_map = _merge_retained_page_maps(
            existing_page_map,
            recovery_new_map,
        )
        recovery_entries = list(prior_retained_blocked) + list(prior_retained_manual)
        for item, row, _ in pages:
            if row["record_key"] in processed:
                continue
            state = str(latest.get(row["record_key"], {}).get("state", "page_confirmation_needed"))
            recovery_entries.append(
                {
                    "record_id": row["record_id"],
                    "publisher": item["publisher"],
                    "state": state,
                }
            )
        recovery_blocked, recovery_manual = _partition_retained_metadata(recovery_entries)
        recovery_requires_user = bool(
            [item for item in recovery_blocked if item.get("state") != "daily_limit"]
            or recovery_manual
        )
        _validate_retained_metadata_coverage(
            recovery_page_map,
            recovery_blocked,
            recovery_manual,
        )
        atomic_write_json(
            session_path,
            {
                "schema_version": 1,
                "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
                "source_browser": "microsoft_edge",
                "source_profile_alias": str(retained_session.get("source_profile_alias", source_profile)),
                "source_edge_session_id": str(
                    (live_edge_session or {}).get("session_id", retained_session.get("source_edge_session_id", ""))
                ),
                "source_edge_pid": (live_edge_session or {}).get(
                    "browser_pid", retained_session.get("source_edge_pid")
                ),
                "source_edge_kept_open": bool(
                    live_edge_session is not None or retained_session.get("source_edge_kept_open")
                ),
                "cdp_loopback_only": True,
                "automation_banner_switch_present": False,
                "batch_size": len(pages),
                "checkpoints_seconds": checkpoints,
                "checks": [{"seconds_after_launch": 0, "pages": initial_rows}],
                "edge_cookies_imported": cookie_count,
                "still_challenge": [
                    item for item in recovery_blocked if item.get("state") == "challenge"
                ],
                "still_blocked": recovery_blocked,
                "manual_review": recovery_manual,
                "requires_user": recovery_requires_user,
                "publisher_limit_reached": bool(limited_publishers),
                "limited_publishers": sorted(limited_publishers),
                "pause_required": bool(limited_publishers),
                "session_retained": True,
                "warm_session": False,
                "chromium_cdp_endpoint": chromium_endpoint,
                "chromium_pid": chromium_cdp_pid,
                "chromium_profile_root": profile_relative,
                "pages": recovery_page_map,
                "next_step": (
                    "Publisher daily limit reached; automatic launches are paused."
                    if limited_publishers
                    else "Recovery ownership persisted before ordinary PDF automation."
                ),
                "recovery_checkpoint_at": utc_now(),
            },
        )

        # Probe every launched page before entering any slow click/viewer path.
        for item, row, page, probe in initial_pending:
            if page not in list(context.pages) or _page_is_closed(page):
                continue
            publisher = (
                str(item.get("publisher", "generic")).strip().lower()
                or "generic"
            )
            if publisher in limited_publishers:
                result = workspace.update_row(
                    row["record_key"],
                    status="daily_limit",
                    state_detail="publisher_daily_limit_batch_pause",
                    last_error="",
                )
                imported.append(result)
                latest[row["record_key"]] = {
                    "state": "daily_limit",
                    "signals": ["publisher_daily_limit_batch_pause"],
                }
                continue
            current = latest.get(row["record_key"], probe)
            if current.get("state") in ("article", "pdf"):
                result = _automate_page_safely(workspace, row, page)
                replacement_target_id = str(result.pop(_RETAINED_TARGET_FIELD, ""))
                if replacement_target_id:
                    replacement_target_ids[row["record_id"]] = replacement_target_id
                imported.append(result)
                _release_daily_limit_rows_after_sentinel(
                    workspace,
                    stopped_profile_sentinel_ids,
                    row,
                    result,
                )
                if str(result.get("status", "")) == "daily_limit":
                    limited_publishers.add(publisher)
                if _result_requires_retained_page(result):
                    latest[row["record_key"]] = {
                        "state": str(result.get("status", "page_confirmation_needed")),
                        "signals": [str(result.get("state_detail", ""))[:250]],
                    }
                else:
                    processed.add(row["record_key"])
                    latest[row["record_key"]] = {
                        "state": str(result.get("status", "unknown")),
                        "signals": [str(result.get("state_detail", ""))[:250]],
                    }
        for state_row in initial_rows:
            matching = next(
                (
                    row
                    for _, row, _ in pages
                    if row["record_id"] == state_row["record_id"]
                ),
                None,
            )
            if matching is not None:
                effective_probe = latest.get(matching["record_key"], {})
                state_row["state"] = effective_probe.get("state", state_row["state"])
                state_row["signals"] = effective_probe.get("signals", state_row["signals"])
        checks.append({"seconds_after_launch": 0, "pages": initial_rows})

        # Persist ownership before any human-verification wait.  An outer
        # command timeout must leave a resumable CDP handle, not an orphaned
        # private browser with no target map.
        checkpoint_rows = {row["record_key"]: row for row in workspace.load_manifest()}
        checkpoint_retained = _checkpoint_retained_record_ids(
            (row for _, row, _ in pages),
            processed,
            checkpoint_rows,
        )
        if checkpoint_retained:
            checkpoint_page_map = _merge_retained_page_maps(
                existing_page_map,
                _build_retained_page_map(
                    context,
                    [(row, page) for _, row, page in pages],
                    checkpoint_retained,
                    replacement_target_ids,
                ),
            )
            checkpoint_blocked = [
                {
                    "record_id": row["record_id"],
                    "publisher": item["publisher"],
                    "state": checkpoint_rows.get(row["record_key"], {}).get("status", "unknown"),
                }
                for item, row, _ in pages
                if row["record_id"] in checkpoint_retained
            ]
            checkpoint_still_blocked, checkpoint_manual_review = _partition_retained_metadata(
                checkpoint_blocked
            )
            checkpoint_requires_user = bool(
                [
                    item
                    for item in prior_retained_blocked + checkpoint_still_blocked
                    if item.get("state") != "daily_limit"
                ]
                or prior_retained_manual
                or checkpoint_manual_review
            )
            _validate_retained_metadata_coverage(
                checkpoint_page_map,
                prior_retained_blocked + checkpoint_still_blocked,
                prior_retained_manual + checkpoint_manual_review,
            )
            atomic_write_json(
                session_path,
                {
                    "schema_version": 1,
                    "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
                    "source_browser": "microsoft_edge",
                    "source_profile_alias": str(retained_session.get("source_profile_alias", source_profile)),
                    "source_edge_session_id": str(
                        (live_edge_session or {}).get("session_id", retained_session.get("source_edge_session_id", ""))
                    ),
                    "source_edge_pid": (live_edge_session or {}).get(
                        "browser_pid", retained_session.get("source_edge_pid")
                    ),
                    "source_edge_kept_open": bool(
                        live_edge_session is not None or retained_session.get("source_edge_kept_open")
                    ),
                    "cdp_loopback_only": True,
                    "automation_banner_switch_present": False,
                    "batch_size": len(pages),
                    "checkpoints_seconds": checkpoints,
                    "checks": checks,
                    "edge_cookies_imported": cookie_count,
                    "still_challenge": list(item for item in prior_retained_blocked if item["state"] == "challenge")
                    + [item for item in checkpoint_still_blocked if item["state"] == "challenge"],
                    "still_blocked": prior_retained_blocked + checkpoint_still_blocked,
                    "manual_review": prior_retained_manual + checkpoint_manual_review,
                    "deferred_after_profile_restart": list(
                        recovered_deferred_pages
                        or retained_session.get("deferred_after_profile_restart", [])
                    ),
                    "private_profile_restart_count": int(
                        retained_session.get("private_profile_restart_count", 0) or 0
                    ),
                    "private_profile_restarted_at": str(
                        retained_session.get("private_profile_restarted_at", profile_restarted_at)
                    ),
                    "selection_phase": {
                        "mode": "continuation_ordinary_auto"
                        if defer_selection_ids
                        else "explicit_or_human_only",
                        "defer_record_ids": sorted(defer_selection_ids),
                    },
                    "requires_user": checkpoint_requires_user,
                    "publisher_limit_reached": bool(limited_publishers),
                    "limited_publishers": sorted(limited_publishers),
                    "pause_required": bool(limited_publishers),
                    "session_retained": True,
                    "chromium_cdp_endpoint": chromium_endpoint,
                    "chromium_pid": chromium_cdp_pid,
                    "chromium_profile_root": profile_relative,
                    "pages": checkpoint_page_map,
                    "next_step": (
                        "Publisher daily limit reached; stop automatic launches for the affected publisher and review retained pages only after reset."
                        if limited_publishers
                        else "Complete visible challenge/login or flagged manual page steps and reply 已验证."
                    ),
                    "checkpoint_at": utc_now(),
                },
            )

        for checkpoint in checkpoints:
            if len(processed) == len(pages):
                break
            checkpoint_publishers = {
                str(item.get("publisher", "generic")).strip().lower() or "generic"
                for item, row, _ in pages
                if row["record_key"] not in processed
                and str(latest.get(row["record_key"], {}).get("state", ""))
                != "daily_limit"
            }
            if not checkpoint_publishers - limited_publishers:
                break
            while time.monotonic() < started + checkpoint:
                time.sleep(min(1.0, started + checkpoint - time.monotonic()))
            state_rows = []
            for page_position, (item, row, page) in enumerate(list(pages)):
                if row["record_key"] in processed:
                    continue
                publisher = (
                    str(item.get("publisher", "generic")).strip().lower()
                    or "generic"
                )
                if publisher in limited_publishers:
                    continue
                original_page = page
                adopted_page = _find_sciencedirect_manual_pdf_page(
                    context,
                    row,
                    page,
                )
                if adopted_page is not None:
                    adopted_target_id = _page_target_id(context, adopted_page)
                    if adopted_target_id:
                        page = adopted_page
                        pages[page_position] = (item, row, page)
                        replacement_target_ids[row["record_id"]] = adopted_target_id
                        _close_resolved_page(original_page)
                        workspace.log_event(
                            "playwright_manual_pdf_target_adopted",
                            row,
                            kind="sciencedirect_current_article_pdf",
                        )
                probe = _probe(page)
                _save_page_probe(workspace, row, "challenge_%ss" % checkpoint, page, probe)
                if not human_challenge_review:
                    probe = _maybe_auto_verify_challenge(
                        workspace,
                        row,
                        page,
                        probe,
                        "challenge_%ss" % checkpoint,
                    )
                latest[row["record_key"]] = probe
                if probe["state"] in ("challenge", "login", "cookie_auth_missing"):
                    workspace.update_row(row["record_key"], status=probe["state"], state_detail=":".join(probe["signals"])[:500], last_error="")
                elif probe["state"] == "daily_limit":
                    workspace.update_row(
                        row["record_key"],
                        status="daily_limit",
                        state_detail=":".join(probe["signals"])[:500],
                        last_error="",
                    )
                    limited_publishers.add(
                        str(item.get("publisher", "generic")).strip().lower()
                        or "generic"
                    )
                elif probe["state"] == "access_denied":
                    denied = workspace.update_row(
                        row["record_key"],
                        status="access_denied",
                        state_detail=":".join(probe["signals"])[:500],
                        last_error="",
                    )
                    result = _apply_elsevier_permission_recovery(
                        workspace,
                        row,
                        denied,
                    )
                    imported.append(result)
                    processed.add(row["record_key"])
                    latest[row["record_key"]] = {
                        "state": str(result.get("status", "access_denied")),
                        "signals": [str(result.get("state_detail", ""))[:250]],
                    }
                    _close_resolved_page(page)
                elif probe["state"] in ("article", "pdf"):
                    publisher = (
                        str(item.get("publisher", "generic")).strip().lower()
                        or "generic"
                    )
                    if publisher in limited_publishers:
                        result = workspace.update_row(
                            row["record_key"],
                            status="daily_limit",
                            state_detail="publisher_daily_limit_batch_pause",
                            last_error="",
                        )
                        latest[row["record_key"]] = {
                            "state": "daily_limit",
                            "signals": ["publisher_daily_limit_batch_pause"],
                        }
                    else:
                        result = _automate_page_safely(workspace, row, page)
                        replacement_target_id = str(result.pop(_RETAINED_TARGET_FIELD, ""))
                        if replacement_target_id:
                            replacement_target_ids[row["record_id"]] = replacement_target_id
                        imported.append(result)
                        _release_daily_limit_rows_after_sentinel(
                            workspace,
                            stopped_profile_sentinel_ids,
                            row,
                            result,
                        )
                        if str(result.get("status", "")) == "daily_limit":
                            limited_publishers.add(publisher)
                        if _result_requires_retained_page(result):
                            latest[row["record_key"]] = {
                                "state": str(result.get("status", "page_confirmation_needed")),
                                "signals": [str(result.get("state_detail", ""))[:250]],
                            }
                        else:
                            processed.add(row["record_key"])
                            latest[row["record_key"]] = {
                                "state": str(result.get("status", "unknown")),
                                "signals": [str(result.get("state_detail", ""))[:250]],
                            }
                effective_probe = latest.get(row["record_key"], probe)
                state_rows.append(
                    {
                        "record_id": row["record_id"],
                        "publisher": item["publisher"],
                        "state": effective_probe["state"],
                        "signals": effective_probe["signals"],
                    }
                )
            checks.append({"seconds_after_launch": checkpoint, "pages": state_rows})

        for _, row, _ in pages:
            probe = latest.get(row["record_key"], {"state": "unknown", "signals": []})
            if row["record_key"] not in processed and probe.get("state") not in ("challenge", "login", "cookie_auth_missing"):
                workspace.update_row(
                    row["record_key"],
                    status=_persistent_probe_status(probe.get("state")),
                    state_detail="playwright_%s_after_checkpoints" % probe.get("state", "unknown"),
                    last_error="",
                )

        existing_record_ids = _retained_record_ids({"pages": existing_page_map})
        current_manifest_by_id = {
            str(row.get("record_id", "")): row for row in workspace.load_manifest()
        }
        prior_retained_blocked = []
        prior_retained_manual = []
        for item in existing_page_map:
            record_id = str(item.get("record_id", ""))
            state = str(current_manifest_by_id.get(record_id, {}).get("status", "page_confirmation_needed"))
            entry = {"record_id": record_id, "state": state}
            blocked, manual = _partition_retained_metadata([entry])
            prior_retained_blocked.extend(blocked)
            prior_retained_manual.extend(manual)

        current_rows = {row["record_key"]: row for row in workspace.load_manifest()}
        still_blocked = [
            {
                "record_id": row["record_id"],
                "publisher": item["publisher"],
                "state": current_rows.get(row["record_key"], {}).get("status", "unknown"),
            }
            for item, row, _ in pages
            if current_rows.get(row["record_key"], {}).get("status")
            in _RETAINED_BLOCKED_STATES
        ]
        manual_review = [
            {
                "record_id": row["record_id"],
                "publisher": item["publisher"],
                "state": latest.get(row["record_key"], {}).get("state", "unknown"),
            }
            for item, row, _ in pages
            if current_rows.get(row["record_key"], {}).get("status") == "page_confirmation_needed"
        ]
        requires_retained_targets = bool(still_blocked or manual_review)
        requires_user = bool(
            [item for item in still_blocked if item.get("state") != "daily_limit"]
            or manual_review
        )
        retain_private = requires_retained_targets or _retain_private_chromium_enabled(workspace) or reuse_private_chromium_session
        retained_record_ids = {
            str(item["record_id"]) for item in still_blocked + manual_review
        }
        new_page_indexes = (
            _build_retained_page_map(
                context,
                [(row, page) for _, row, page in pages],
                retained_record_ids,
                replacement_target_ids,
            )
            if requires_retained_targets
            else []
        )
        new_page_indexes, compacted_new_entries = _compact_daily_limit_retained_targets(
            workspace,
            context,
            new_page_indexes,
            still_blocked + manual_review,
        )
        still_blocked, manual_review = _partition_retained_metadata(
            compacted_new_entries
        )
        retained_challenge_record_ids = _retained_challenge_record_ids(
            current_rows.get(row["record_key"], {})
            for _, row, _ in pages
        )
        retained_daily_limit_record_ids = {
            str(item.get("record_id", ""))
            for item in still_blocked
            if str(item.get("state", "")) == "daily_limit"
        }
        final_defer_ids = (
            set(defer_selection_ids)
            - retained_challenge_record_ids
            - retained_daily_limit_record_ids
        )
        defer_new_blocked = bool(final_defer_ids)
        deferred_page_indexes = [
            item
            for item in new_page_indexes
            if str(item.get("record_id", "")) in final_defer_ids
        ]
        preserved_new_page_indexes = [
            item
            for item in new_page_indexes
            if str(item.get("record_id", "")) not in final_defer_ids
        ]
        retained_new_page_indexes = (
            preserved_new_page_indexes
            + _close_new_retained_targets(context, deferred_page_indexes)
            if defer_new_blocked
            else new_page_indexes
        )
        retained_new_record_ids = {
            str(item.get("record_id", "")) for item in retained_new_page_indexes
        }
        new_session_entries = [
            item
            for item in still_blocked + manual_review
            if str(item.get("record_id", "")) in retained_new_record_ids
        ]
        session_still_blocked, session_manual_review = _partition_retained_metadata(
            new_session_entries
        )
        page_indexes = _merge_retained_page_maps(existing_page_map, retained_new_page_indexes)
        _validate_retained_metadata_coverage(
            page_indexes,
            prior_retained_blocked + session_still_blocked,
            prior_retained_manual + session_manual_review,
        )
        all_session_blocked = prior_retained_blocked + session_still_blocked
        all_session_manual = prior_retained_manual + session_manual_review
        limited_publishers.update(
            _daily_limit_publishers(all_session_blocked, workspace.load_manifest())
        )
        publisher_limit_reached = bool(limited_publishers)
        requires_user = bool(
            [item for item in all_session_blocked if item.get("state") != "daily_limit"]
            or all_session_manual
        )
        retain_private = bool(page_indexes) or _retain_private_chromium_enabled(workspace) or reuse_private_chromium_session
        payload = {
            "schema_version": 1,
            "mode": "paper_fast_first_nature_dom_fused_playwright_batch",
            "source_browser": "microsoft_edge",
            "source_profile_alias": str(retained_session.get("source_profile_alias", source_profile)),
            "source_edge_session_id": str(
                (live_edge_session or {}).get("session_id", retained_session.get("source_edge_session_id", ""))
            ),
            "source_edge_pid": (live_edge_session or {}).get(
                "browser_pid", retained_session.get("source_edge_pid")
            ),
            "source_edge_kept_open": bool(
                live_edge_session is not None or retained_session.get("source_edge_kept_open")
            ),
            "cdp_loopback_only": True,
            "automation_banner_switch_present": False,
            "batch_size": len(pages),
            "checkpoints_seconds": checkpoints,
            "checks": checks,
            "edge_cookies_imported": cookie_count,
            "still_challenge": [item for item in prior_retained_blocked if item["state"] == "challenge"]
            + [item for item in session_still_blocked if item["state"] == "challenge"],
            "still_blocked": all_session_blocked,
            "manual_review": all_session_manual,
            "publisher_limit_reached": publisher_limit_reached,
            "limited_publishers": sorted(limited_publishers),
            "pause_required": publisher_limit_reached,
            "deferred_after_profile_restart": list(
                recovered_deferred_pages
                or retained_session.get("deferred_after_profile_restart", [])
            ),
            "private_profile_restart_count": int(
                retained_session.get("private_profile_restart_count", 0) or 0
            ),
            "private_profile_restarted_at": str(
                retained_session.get("private_profile_restarted_at", profile_restarted_at)
            ),
            "selection_phase": {
                "mode": "continuation_ordinary_auto"
                if defer_selection_ids
                else "explicit_or_human_only",
                "defer_record_ids": sorted(final_defer_ids),
                "retained_challenge_record_ids": sorted(retained_challenge_record_ids),
            },
            "requires_user": requires_user,
            "session_retained": retain_private,
            "warm_session": bool(
                retain_private and not requires_user and not publisher_limit_reached
            ),
            "reuse_private_chromium_session": bool(reuse_private_chromium_session),
            "human_challenge_review": bool(human_challenge_review),
            "chromium_cdp_endpoint": chromium_endpoint if retain_private else "",
            "chromium_pid": chromium_cdp_pid,
            "chromium_profile_root": profile_relative,
            "pages": page_indexes,
            "next_step": (
                "Publisher daily limit reached; stop automatic launches for the affected publisher and use --review-retained-session only after the limit resets."
                if publisher_limit_reached
                else "Complete visible challenge/login or flagged manual page steps and reply 已验证."
                if requires_user
                else (
                    "Ordinary Playwright PDF/download actions completed; private Chromium is retained for the next batch."
                    if retain_private
                    else "Ordinary Playwright PDF/download actions completed."
                )
            ),
            "completed_at": utc_now(),
        }
        if retain_private:
            atomic_write_json(session_path, payload)
        else:
            # Write a recovery handle before attempting process shutdown.  It
            # is replaced by the cleared payload only after Browser.close and
            # exact PID exit are confirmed.
            atomic_write_json(
                session_path,
                {
                    **payload,
                    "session_retained": True,
                    "chromium_cdp_endpoint": chromium_endpoint,
                    "pages": page_indexes,
                    "next_step": "Private Chromium shutdown is being finalized.",
                },
            )
            _persist_resumed_session(session_path, payload, browser, chromium_cdp_pid)
        workspace.write_summary()
        workspace.write_action_required()
        if chromium_process is not None:
            _ACTIVE_PRIVATE_PROCESSES.discard(chromium_process)
        return {**payload, "results": imported}


def run_playwright_batch(*args, **kwargs) -> Dict[str, Any]:
    """Run one batch and stop any newly launched private browser on failure."""
    before = set(_ACTIVE_PRIVATE_PROCESSES)
    try:
        return _run_playwright_batch_impl(*args, **kwargs)
    except BaseException:
        for process in set(_ACTIVE_PRIVATE_PROCESSES) - before:
            _stop_spawned_process(process)
            _ACTIVE_PRIVATE_PROCESSES.discard(process)
        raise


def refresh_retained_playwright_session(
    workspace: Workspace,
    source_profile: str = "Default",
    authorize_session_transfer: bool = False,
) -> Dict[str, Any]:
    """Refresh one retained Chromium from a newly confirmed live Edge login."""
    if authorize_session_transfer is not True:
        raise PlaywrightBatchError("Retained-session refresh requires --authorize-session-transfer")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PlaywrightBatchError("Playwright is missing; rerun through paper_download_launcher.py") from exc

    live_edge_session = validate_live_edge_session(workspace, require_confirmed=True)
    session_path = workspace.root / "playwright_batch_session.json"
    session = read_json(session_path, {})
    endpoint, page_map = _validated_resume_session(session)
    record_ids = [str(item.get("record_id", "")) for item in page_map]
    if not record_ids or len(set(record_ids)) != len(record_ids):
        raise PlaywrightBatchError("The retained session record ownership map is invalid")
    manifest_rows = {row.get("record_id", ""): row for row in workspace.load_manifest()}
    if any(record_id not in manifest_rows for record_id in record_ids):
        raise PlaywrightBatchError("The retained session references a missing manifest record")
    rows = [manifest_rows[record_id] for record_id in record_ids]
    publishers = [str(row.get("publisher") or "generic") for row in rows]
    record_urls = [row.get("article_url") or row.get("source_url") or "" for row in rows]
    validate_login_confirmation(
        workspace,
        publishers,
        source_profile,
        live_session=live_edge_session,
    )

    with sync_playwright() as playwright:
        edge_browser = None
        try:
            edge_browser, source_context = _connect_live_edge_cookie_context(
                playwright,
                live_edge_session,
            )
            try:
                browser = playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
            except Exception as exc:
                raise PlaywrightBatchError(
                    "The retained private Chromium is no longer available; start a new batch"
                ) from exc
            expected_pid = int(session["chromium_pid"])
            if _cdp_browser_pid(browser) != expected_pid:
                raise PlaywrightBatchError(
                    "Retained CDP endpoint PID does not match the recorded private Chromium"
                )
            if len(browser.contexts) != 1:
                raise PlaywrightBatchError("Retained private Chromium has an unexpected context layout")
            context = browser.contexts[0]
            live_target_ids = {
                target_id: page
                for page in context.pages
                for target_id in (_page_target_id(context, page),)
                if target_id
            }
            if any(str(item.get("target_id", "")) not in live_target_ids for item in page_map):
                raise PlaywrightBatchError(
                    "A retained target is no longer owned by the recorded private Chromium"
                )

            authorized_record_urls = _authorized_record_cookie_urls(publishers, record_urls)
            source_cookies = [
                cookie
                for cookie in source_context.cookies(
                    _cookie_scope_urls(publishers, authorized_record_urls)
                )
                if _allowed_cookie(cookie, publishers, authorized_record_urls)
            ]
            cookie_count = len(source_cookies)
            if source_cookies:
                context.add_cookies(source_cookies)
            source_cookies.clear()
            del source_cookies

            refresh_states = []
            row_pages = []
            replacement_target_ids: Dict[str, str] = {}
            imported = []
            pending_ordinary = []
            limited_publishers = set()
            for item, row in zip(page_map, rows):
                target_id = str(item["target_id"])
                page = live_target_ids[target_id]
                previous_status = str(row.get("status", ""))
                if previous_status in ("login", "cookie_auth_missing"):
                    try:
                        page.reload(wait_until="commit", timeout=30000)
                    except Exception:
                        pass
                probe = _probe(page)
                _save_page_probe(workspace, row, "edge_cookie_refresh", page, probe)
                probe = _maybe_auto_verify_challenge(
                    workspace,
                    row,
                    page,
                    probe,
                    "edge_cookie_refresh",
                )
                state = str(probe.get("state", "unknown"))
                if state in _RETAINED_BLOCKED_STATES:
                    workspace.update_row(
                        row["record_key"],
                        status=state,
                        state_detail=":".join(probe.get("signals", []))[:500],
                        last_error="",
                    )
                    if state == "daily_limit":
                        limited_publishers.add(
                            str(row.get("publisher", "generic")).strip().lower()
                            or "generic"
                        )
                elif state in ("article", "pdf"):
                    pending_ordinary.append((row, page))
                else:
                    workspace.update_row(
                        row["record_key"],
                        status=_persistent_probe_status(state),
                        state_detail="retained_edge_cookie_refresh_%s" % state,
                        last_error="",
                    )
                refresh_states.append(
                    {
                        "record_id": row["record_id"],
                        "publisher": str(row.get("publisher", "generic")),
                        "state": state,
                    }
                )
                row_pages.append((row, page))

            # Classify every retained target before any PDF action so a limit
            # discovered on one page blocks later actions for that publisher.
            for row, page in pending_ordinary:
                publisher = (
                    str(row.get("publisher", "generic")).strip().lower()
                    or "generic"
                )
                if publisher in limited_publishers:
                    result = workspace.update_row(
                        row["record_key"],
                        status="daily_limit",
                        state_detail="publisher_daily_limit_batch_pause",
                        last_error="",
                    )
                else:
                    result = _automate_page_safely(workspace, row, page)
                    replacement_target_id = str(
                        result.pop(_RETAINED_TARGET_FIELD, "")
                    )
                    if replacement_target_id:
                        replacement_target_ids[row["record_id"]] = replacement_target_id
                    if str(result.get("status", "")) == "daily_limit":
                        limited_publishers.add(publisher)
                imported.append(result)
                for refresh_state in refresh_states:
                    if refresh_state["record_id"] == row["record_id"]:
                        refresh_state["state"] = str(
                            result.get("status", refresh_state["state"])
                        )
                        break

            current_rows = {row["record_id"]: row for row in workspace.load_manifest()}
            still_blocked = [
                {
                    "record_id": row["record_id"],
                    "publisher": str(row.get("publisher", "generic")),
                    "state": current_rows.get(row["record_id"], {}).get("status", "unknown"),
                }
                for row in rows
                if current_rows.get(row["record_id"], {}).get("status")
                in _RETAINED_BLOCKED_STATES
            ]
            manual_review = [
                {
                    "record_id": row["record_id"],
                    "publisher": str(row.get("publisher", "generic")),
                    "state": current_rows.get(row["record_id"], {}).get("status", "unknown"),
                }
                for row in rows
                if current_rows.get(row["record_id"], {}).get("status") == "page_confirmation_needed"
            ]
            retained_record_ids = {
                str(item["record_id"]) for item in still_blocked + manual_review
            }
            refreshed_page_map = (
                _build_retained_page_map(
                    context,
                    row_pages,
                    retained_record_ids,
                    replacement_target_ids,
                )
                if retained_record_ids
                else []
            )
            refreshed_page_map, compacted_entries = _compact_daily_limit_retained_targets(
                workspace,
                context,
                refreshed_page_map,
                still_blocked + manual_review,
            )
            still_blocked, manual_review = _partition_retained_metadata(
                compacted_entries
            )
            retained_record_ids = {
                str(item["record_id"]) for item in still_blocked + manual_review
            }
            limited_publishers.update(
                _daily_limit_publishers(
                    still_blocked,
                    current_rows.values(),
                )
            )
            publisher_limit_reached = bool(limited_publishers)
            requires_user = bool(
                [item for item in still_blocked if item.get("state") != "daily_limit"]
                or manual_review
            )
            retain_private = bool(retained_record_ids) or _retain_private_chromium_enabled(workspace)
            payload = {
                **session,
                "source_edge_session_id": str(live_edge_session.get("session_id", "")),
                "source_edge_pid": live_edge_session.get("browser_pid"),
                "source_edge_kept_open": True,
                "edge_cookies_refreshed": cookie_count,
                "cookie_refreshes": int(session.get("cookie_refreshes", 0) or 0) + 1,
                "cookie_refreshed_at": utc_now(),
                "refresh_states": refresh_states,
                "still_challenge": [item for item in still_blocked if item["state"] == "challenge"],
                "still_blocked": still_blocked,
                "manual_review": manual_review,
                "publisher_limit_reached": publisher_limit_reached,
                "limited_publishers": sorted(limited_publishers),
                "pause_required": publisher_limit_reached,
                "requires_user": requires_user,
                "session_retained": retain_private,
                "warm_session": bool(
                    retain_private and not requires_user and not publisher_limit_reached
                ),
                "chromium_cdp_endpoint": endpoint if retain_private else "",
                "chromium_pid": expected_pid,
                "pages": refreshed_page_map,
                "next_step": (
                    "Affected publishers remain paused; continue other publishers normally and use --review-retained-session after each limit resets."
                    if publisher_limit_reached
                    else "Complete visible challenge verification in retained Chromium and reply 已验证."
                    if requires_user
                    else (
                        "Retained pages are ready; private Chromium is kept warm for the next batch."
                        if retain_private
                        else "Retained pages are ready for playwright-batch resume."
                    )
                ),
            }
            if retain_private:
                atomic_write_json(session_path, payload)
            else:
                atomic_write_json(
                    session_path,
                    {
                        **payload,
                        "session_retained": True,
                        "chromium_cdp_endpoint": endpoint,
                        "next_step": "Private Chromium shutdown is being finalized.",
                    },
                )
                _persist_resumed_session(session_path, payload, browser, expected_pid)
            workspace.write_summary()
            workspace.write_action_required()
            return {**payload, "results": imported}
        finally:
            _release_source_edge(edge_browser, None, keep_source_open=True)


def resume_playwright_batch(
    workspace: Workspace,
    confirm_user_verified: bool = False,
    review_visible_state: bool = False,
) -> Dict[str, Any]:
    """Reconnect to the persistent managed Chromium after a human challenge click."""
    if confirm_user_verified is not True and review_visible_state is not True:
        raise PlaywrightBatchError("Resume requires the user's explicit verification confirmation")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise PlaywrightBatchError("Playwright is missing; rerun through paper_download_launcher.py") from exc
    session_path = workspace.root / "playwright_batch_session.json"
    session = read_json(session_path, {})
    endpoint, page_map = _validated_resume_session(session)
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.connect_over_cdp(endpoint, timeout=10000)
        except Exception as exc:
            raise PlaywrightBatchError("The persistent managed Chromium is no longer available; start a new playwright-batch") from exc
        if len(browser.contexts) != 1:
            raise PlaywrightBatchError("Retained private Chromium has an unexpected context layout")
        expected_pid = int(session["chromium_pid"])
        if _cdp_browser_pid(browser) != expected_pid:
            raise PlaywrightBatchError("Retained CDP endpoint PID does not match the recorded private Chromium")
        context = browser.contexts[0]
        pages = context.pages
        live_target_ids = {
            target_id: page
            for page in pages
            for target_id in (_page_target_id(context, page),)
            if target_id
        }
        pending = []
        replacement_target_ids: Dict[str, str] = {}
        limited_publishers = set()
        for item in page_map:
            record_id = str(item.get("record_id", ""))
            index = int(item.get("page_index", -1))
            target_id = str(item.get("target_id", ""))
            rows = workspace.selected_rows(
                statuses=("pending", "failed", "browser_needed", "login", "challenge", "cookie_auth_missing", "daily_limit", "page_confirmation_needed", "retry_exhausted"),
                ids=(record_id,),
            )
            if not rows:
                continue
            row = rows[0]
            page = _resume_page_for_row(
                pages,
                row,
                index,
                recorded_target_id=target_id,
                live_target_ids=live_target_ids,
            )
            resolved_target_id = target_id if page is live_target_ids.get(target_id) else ""
            if page is None:
                try:
                    page = context.new_page()
                    try:
                        page.goto("https://doi.org/%s" % row["doi"], wait_until="commit", timeout=30000)
                    except Exception:
                        # A commit may have happened before a slow publisher
                        # timed out; target ownership below is the gate.
                        pass
                    target_id = _page_target_id(context, page)
                    if not target_id:
                        raise PlaywrightBatchError("Replacement page has no CDP target ownership ID")
                    resolved_target_id = target_id
                except Exception as exc:
                    workspace.update_row(
                        row["record_key"],
                        status="page_confirmation_needed",
                        state_detail="playwright_resume_page_not_found",
                        last_error="",
                    )
                    raise PlaywrightBatchError(
                        "A recorded batch page was closed and could not be recreated; the retained session was preserved"
                    ) from exc
            if not resolved_target_id:
                resolved_target_id = _page_target_id(context, page)
            if not resolved_target_id:
                raise PlaywrightBatchError("A resumed page has no CDP target ownership ID")
            original_page = page
            adopted_page = _find_sciencedirect_manual_pdf_page(
                context,
                row,
                page,
            )
            if adopted_page is not None:
                adopted_target_id = _page_target_id(context, adopted_page)
                if adopted_target_id:
                    page = adopted_page
                    resolved_target_id = adopted_target_id
                    replacement_target_ids[row["record_id"]] = adopted_target_id
                    _close_resolved_page(original_page)
                    workspace.log_event(
                        "playwright_manual_pdf_target_adopted",
                        row,
                        kind="sciencedirect_current_article_pdf",
                    )
            probe = _probe(page)
            _save_page_probe(workspace, row, "resume", page, probe)
            if not review_visible_state:
                probe = _maybe_auto_verify_challenge(workspace, row, page, probe, "resume")
            if probe["state"] in _RETAINED_BLOCKED_STATES:
                workspace.update_row(row["record_key"], status=probe["state"], state_detail=":".join(probe["signals"])[:500], last_error="")
                if probe["state"] == "daily_limit":
                    limited_publishers.add(
                        str(row.get("publisher", "generic")).strip().lower()
                        or "generic"
                    )
            pending.append((row, page, probe))
        results = []
        # A blocked publisher must not prevent already ordinary article/PDF
        # pages in the same retained batch from being downloaded.
        for row, page, probe in pending:
            if probe["state"] in ("article", "pdf"):
                publisher = (
                    str(row.get("publisher", "generic")).strip().lower()
                    or "generic"
                )
                if publisher in limited_publishers:
                    result = workspace.update_row(
                        row["record_key"],
                        status="daily_limit",
                        state_detail="publisher_daily_limit_batch_pause",
                        last_error="",
                    )
                else:
                    result = _automate_page_safely(workspace, row, page)
                    replacement_target_id = str(result.pop(_RETAINED_TARGET_FIELD, ""))
                    if replacement_target_id:
                        replacement_target_ids[row["record_id"]] = replacement_target_id
                    if str(result.get("status", "")) == "daily_limit":
                        limited_publishers.add(publisher)
                results.append(result)
        current_rows = {row["record_key"]: row for row in workspace.load_manifest()}
        still_blocked = [
            {
                "record_id": row["record_id"],
                "state": current_rows.get(row["record_key"], {}).get("status", "unknown"),
            }
            for row, _, _ in pending
            if current_rows.get(row["record_key"], {}).get("status")
            in _RETAINED_BLOCKED_STATES
        ]
        manual_review = [
            {"record_id": row["record_id"], "state": probe["state"]}
            for row, _, probe in pending
            if current_rows.get(row["record_key"], {}).get("status") == "page_confirmation_needed"
        ]
        limited_publishers.update(
            _daily_limit_publishers(still_blocked, current_rows.values())
        )
        publisher_limit_reached = bool(limited_publishers)
        requires_user = bool(
            [item for item in still_blocked if item.get("state") != "daily_limit"]
            or manual_review
        )
        retain_private = bool(still_blocked or manual_review) or _retain_private_chromium_enabled(workspace)
        retained_record_ids = {
            str(item["record_id"]) for item in still_blocked + manual_review
        }
        page_indexes = (
            _build_retained_page_map(
                context,
                [(row, page) for row, page, _ in pending],
                retained_record_ids,
                replacement_target_ids,
            )
            if retained_record_ids
            else []
        )
        page_indexes, compacted_entries = _compact_daily_limit_retained_targets(
            workspace,
            context,
            page_indexes,
            still_blocked + manual_review,
        )
        still_blocked, manual_review = _partition_retained_metadata(
            compacted_entries
        )
        retained_record_ids = {
            str(item["record_id"]) for item in still_blocked + manual_review
        }
        retain_private = bool(retained_record_ids) or _retain_private_chromium_enabled(workspace)
        payload = {
            **session,
            "resumed_at": utc_now(),
            "visible_state_review": bool(review_visible_state),
            "resume_states": [{"record_id": row["record_id"], "state": probe["state"]} for row, _, probe in pending],
            "still_challenge": [item for item in still_blocked if item["state"] == "challenge"],
            "still_blocked": still_blocked,
            "manual_review": manual_review,
            "publisher_limit_reached": publisher_limit_reached,
            "limited_publishers": sorted(limited_publishers),
            "pause_required": publisher_limit_reached,
            "requires_user": requires_user,
            "session_retained": retain_private,
            "warm_session": bool(
                retain_private and not requires_user and not publisher_limit_reached
            ),
            "chromium_cdp_endpoint": endpoint if retain_private else "",
            "pages": page_indexes,
            "next_step": (
                "Affected publishers remain paused; continue other publishers normally and use --review-retained-session after each limit resets."
                if publisher_limit_reached
                else "Complete remaining visible challenge/login or flagged manual page steps and reply 已验证."
                if requires_user
                else (
                    "Ordinary Playwright PDF/download actions completed; private Chromium is retained for the next batch."
                    if retain_private
                    else "Ordinary Playwright PDF/download actions completed."
                )
            ),
        }
        # Preserve the original retained-session file until process exit is
        # confirmed.  If close fails, the endpoint remains recoverable.
        if retain_private:
            atomic_write_json(session_path, payload)
        else:
            _persist_resumed_session(session_path, payload, browser, expected_pid)
        workspace.write_summary()
        workspace.write_action_required()
        return {**payload, "results": results}
