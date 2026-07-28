from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from .browser_session import (
    confirm_live_edge_session,
    managed_edge_user_data,
    open_live_edge_session,
    validate_live_edge_session,
    validate_profile_name,
)
from .manual_browser import detect_browser_executable, detect_edge_executable, import_manual_pdf, manual_inbox
from .publishers import detect_publisher
from .util import atomic_write_json, is_pdf_file, normalize_doi, read_json, resolve_within, timestamp_slug, utc_now
from .workspace import Workspace


ELSEVIER_KEY = "elsevier"
VISIBLE_UI_STATUSES = (
    "pending",
    "failed",
    "browser_needed",
    "login",
    "challenge",
    "cookie_auth_missing",
    "daily_limit",
    "page_confirmation_needed",
    "retry_exhausted",
)
VISIBLE_PDF_IMPORT_STATUSES = VISIBLE_UI_STATUSES + ("access_denied",)


def _doi_url(row: Mapping[str, str]) -> str:
    doi = normalize_doi(row.get("doi", ""))
    if not doi:
        raise ValueError("Record has no valid DOI")
    return "https://doi.org/%s" % doi


def _publisher_order(value: str) -> tuple:
    preferred = {
        "oup": 10,
        "rsc": 20,
        "wiley": 30,
        "pnas": 40,
        "acs": 50,
        "mdpi": 60,
        "springer-like": 70,
        "taylor-francis": 80,
        "frontiers": 90,
        "iop": 100,
        "ieee": 110,
        "generic": 900,
        ELSEVIER_KEY: 1000,
    }
    return (preferred.get(value, 800), value)


def _resolved_publisher(row: Mapping[str, str]) -> str:
    detected = detect_publisher(row.get("doi", ""), row.get("article_url", ""), row.get("journal", ""))
    return detected or row.get("publisher") or "generic"


def representative_rows(
    workspace: Workspace,
    include_elsevier: bool = False,
    ids: Optional[Iterable[str]] = None,
    publishers: Optional[Iterable[str]] = None,
) -> List[Dict[str, str]]:
    representatives: Dict[str, Dict[str, str]] = {}
    requested_ids = tuple(str(value).strip() for value in (ids or ()) if str(value).strip())
    requested_publishers = {
        str(value).strip().lower() for value in (publishers or ()) if str(value).strip()
    }
    for row in workspace.selected_rows(
        statuses=VISIBLE_UI_STATUSES,
        ids=requested_ids or None,
    ):
        if not normalize_doi(row.get("doi", "")):
            continue
        publisher = _resolved_publisher(row)
        if requested_publishers and publisher.lower() not in requested_publishers:
            continue
        if publisher == ELSEVIER_KEY and not include_elsevier:
            continue
        representatives.setdefault(publisher, row)
    return [representatives[key] for key in sorted(representatives, key=_publisher_order)]


def login_plan(
    workspace: Workspace,
    include_elsevier: bool = False,
    ids: Optional[Iterable[str]] = None,
    publishers: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    items = []
    for row in representative_rows(
        workspace,
        include_elsevier=include_elsevier,
        ids=ids,
        publishers=publishers,
    ):
        publisher = _resolved_publisher(row)
        items.append(
            {
                "publisher": publisher,
                "record_id": row.get("record_id", ""),
                "doi": row.get("doi", ""),
                "doi_url": _doi_url(row),
                "action": "User signs in or completes institution selection in the visible browser.",
            }
        )
    payload = {
        "schema_version": 1,
        "created_at": utc_now(),
        "entry_mode": "doi_landing_only",
        "include_elsevier": bool(include_elsevier),
        "publishers": items,
        "next_step": "Reply 已登录 after all opened publisher pages show the authorized article state.",
    }
    atomic_write_json(workspace.root / "login_plan.json", payload)
    return payload


def open_login_pages(
    workspace: Workspace,
    include_elsevier: bool,
    confirm: bool,
    dry_run: bool = False,
    source_profile: str = "Default",
    source_user_data: Optional[Path] = None,
    ids: Optional[Iterable[str]] = None,
    publishers: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    source_profile = validate_profile_name(source_profile)
    source_root = Path(source_user_data).expanduser() if source_user_data is not None else managed_edge_user_data(workspace)
    payload = login_plan(
        workspace,
        include_elsevier=include_elsevier,
        ids=ids,
        publishers=publishers,
    )
    if not payload["publishers"]:
        raise RuntimeError("No matching publisher login pages were selected")
    if dry_run:
        return {
            **payload,
            "opened": 0,
            "dry_run": True,
            "source_profile_alias": source_profile,
            "live_edge_cdp": True,
            "source_user_data": str(source_root),
        }
    if not confirm:
        raise RuntimeError("Opening representative DOI pages requires --confirm-open-login-pages")
    browser = detect_edge_executable()
    if not browser:
        raise FileNotFoundError("Microsoft Edge is required for publisher login")
    session = open_live_edge_session(
        workspace,
        browser,
        (item["doi_url"] for item in payload["publishers"]),
        user_data=source_root,
        profile=source_profile,
    )
    opened_items = list(payload["publishers"])
    payload = {
        **payload,
        "schema_version": 2,
        "planned_publishers": payload["publishers"],
        "publishers": opened_items,
        "opened": len(opened_items),
        "failed_publishers": [],
        "dry_run": False,
        "browser": browser,
        "live_edge_cdp": True,
        "edge_session_id": session["session_id"],
        "edge_browser_pid": session["browser_pid"],
        "edge_process_creation_marker": session["process_creation_marker"],
        "edge_cdp_endpoint": session["cdp_endpoint"],
        "edge_kept_open": True,
        "source_profile_alias": session["profile_alias"],
        "source_user_data_fingerprint": session["user_data_fingerprint"],
    }
    atomic_write_json(workspace.root / "login_opened.json", payload)
    return payload


def confirm_login(
    workspace: Workspace,
    publishers: Optional[Iterable[str]],
    confirmed: bool,
    source_profile: str = "Default",
) -> Dict[str, Any]:
    if not confirmed:
        raise RuntimeError("Login confirmation requires --confirm-user-logged-in")
    source_profile = validate_profile_name(source_profile)
    opened = read_json(workspace.root / "login_opened.json", {})
    if not opened.get("opened") or not opened.get("publishers"):
        raise RuntimeError("No opened publisher login plan was found; run login-open first")
    opened_profile = opened.get("source_profile_alias")
    if opened_profile is None:
        if source_profile.casefold() != "default":
            raise RuntimeError("Legacy login-open evidence without a profile alias is valid only for Default")
    elif validate_profile_name(str(opened_profile)).casefold() != source_profile.casefold():
        raise RuntimeError("login-confirm must use the same Edge profile as login-open")
    opened_fingerprint = str(opened.get("source_user_data_fingerprint", ""))
    if not opened_fingerprint:
        raise RuntimeError(
            "login-open evidence is not bound to a live Edge profile; rerun login-open"
        )
    requested = {value.strip().lower() for value in (publishers or []) if value.strip()}
    available = [str(item.get("publisher", "")) for item in opened["publishers"] if item.get("publisher")]
    selected = [value for value in available if not requested or value in requested]
    if requested - set(available):
        raise ValueError("Unknown/unplanned publishers: %s" % ",".join(sorted(requested - set(available))))
    session = validate_live_edge_session(workspace, require_confirmed=False)
    if str(opened.get("edge_session_id", "")) != str(session.get("session_id", "")):
        raise RuntimeError("login-confirm does not match the live Edge session opened for login")
    if opened.get("edge_browser_pid") != session.get("browser_pid"):
        raise RuntimeError("login-confirm does not match the live Edge process ID")
    if opened.get("edge_process_creation_marker") != session.get("process_creation_marker"):
        raise RuntimeError("login-confirm does not match the live Edge process creation marker")
    if str(opened.get("edge_cdp_endpoint", "")) != str(session.get("cdp_endpoint", "")):
        raise RuntimeError("login-confirm does not match the live Edge CDP endpoint")
    if str(session.get("profile_alias", "")).casefold() != source_profile.casefold():
        raise RuntimeError("login-confirm does not match the live Edge profile alias")
    if opened_fingerprint != str(session.get("user_data_fingerprint", "")):
        raise RuntimeError("login-confirm does not match the live Edge profile fingerprint")
    if not selected:
        raise RuntimeError("Login confirmation selected no opened publishers")
    session = confirm_live_edge_session(workspace, expected_session=session)
    payload = {
        "schema_version": 2,
        "confirmed_at": utc_now(),
        "publishers": selected,
        "source_profile_alias": source_profile,
        "source_user_data_fingerprint": opened_fingerprint,
        "edge_session_id": session["session_id"],
        "edge_browser_pid": session["browser_pid"],
        "edge_process_creation_marker": session["process_creation_marker"],
        "edge_cdp_endpoint": session["cdp_endpoint"],
        "user_confirmation": "logged_in",
        "secrets_recorded": False,
        "next_step": "Keep this Edge session open; fused-batch will read scoped cookies in memory and will not close Edge.",
    }
    atomic_write_json(workspace.root / "login_confirmation.json", payload)
    return payload


def visible_plan(
    workspace: Workspace,
    limit: int = 0,
    ids: Optional[Iterable[str]] = None,
    include_elsevier: bool = False,
    publishers: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    confirmation = read_json(workspace.root / "login_confirmation.json", {})
    confirmed_publishers = {str(value) for value in confirmation.get("publishers", [])}
    if not confirmed_publishers:
        raise RuntimeError("Run login-open, wait for the user's 已登录 reply, and run login-confirm before visible-plan")
    rows = workspace.selected_rows(statuses=VISIBLE_UI_STATUSES, ids=ids)
    rows = [row for row in rows if normalize_doi(row.get("doi", ""))]
    rows = sorted(rows, key=lambda row: (_publisher_order(_resolved_publisher(row)), row.get("record_id", "")))
    requested_publishers = {value.strip().lower() for value in (publishers or []) if value.strip()}
    if not include_elsevier:
        rows = [row for row in rows if _resolved_publisher(row) != ELSEVIER_KEY]
    rows = [row for row in rows if _resolved_publisher(row) in confirmed_publishers]
    if requested_publishers:
        rows = [row for row in rows if _resolved_publisher(row) in requested_publishers]
    if limit > 0:
        rows = rows[:limit]
    items = []
    for row in rows:
        items.append(
            {
                "record_id": row.get("record_id", ""),
                "doi": row.get("doi", ""),
                "publisher": _resolved_publisher(row),
                "doi_url": _doi_url(row),
                "status": row.get("status", ""),
                "state_detail": row.get("state_detail", ""),
                "manual_inbox": str(manual_inbox(workspace, row)),
                "browser_action": "Open the DOI in normal Edge; UIA/SendInput handles ordinary Cookie/PDF/download controls and pauses for human challenge/login only.",
                "requires_human_first": row.get("status") in ("login", "challenge", "cookie_auth_missing"),
            }
        )
    payload = {
        "schema_version": 1,
        "created_at": utc_now(),
        "mode": "normal_edge_uia_sendinput_queue",
        "include_elsevier": bool(include_elsevier),
        "publisher_filter": sorted(requested_publishers),
        "items": items,
    }
    atomic_write_json(workspace.root / "visible_ui_plan.json", payload)
    return payload


def record_page_state(
    workspace: Workspace,
    record_id: str,
    page_state: str,
    sub_state: str = "",
    decisive_signals: str = "",
) -> Dict[str, str]:
    matches = workspace.selected_rows(statuses=VISIBLE_UI_STATUSES, ids=(record_id,))
    if not matches:
        raise ValueError("Record was not found or is already complete: %s" % record_id)
    row = matches[0]
    normalized = page_state.strip().lower()
    status_map = {
        "article_page": "browser_needed",
        "article": "browser_needed",
        "pdf_page": "page_confirmation_needed",
        "pdf": "page_confirmation_needed",
        "login_page": "login",
        "login": "login",
        "challenge_page": "challenge",
        "challenge": "challenge",
        "daily_limit": "daily_limit",
    }
    if normalized not in status_map:
        raise ValueError("Unsupported page state: %s" % page_state)
    detail = ":".join(value for value in (normalized, sub_state.strip(), decisive_signals.strip()) if value)[:500]
    updated = workspace.update_row(row["record_key"], status=status_map[normalized], state_detail=detail, last_error="")
    if status_map[normalized] == "daily_limit":
        session_path = workspace.root / "playwright_batch_session.json"
        session = read_json(session_path, {})
        page_ids = {
            str(item.get("record_id", ""))
            for item in session.get("pages", [])
            if isinstance(item, Mapping) and str(item.get("record_id", ""))
        }
        publisher = str(updated.get("publisher", "generic")).strip().lower() or "generic"
        manifest_by_id = {
            str(item.get("record_id", "")): item
            for item in workspace.load_manifest()
        }
        affected_ids = {
            record
            for record in page_ids
            if str(manifest_by_id.get(record, {}).get("publisher", "generic")).strip().lower()
            == publisher
            and str(manifest_by_id.get(record, {}).get("status", ""))
            not in {"login", "challenge", "cookie_auth_missing", "downloaded"}
        }
        for affected_id in sorted(affected_ids):
            affected = manifest_by_id[affected_id]
            workspace.update_row(
                affected["record_key"],
                status="daily_limit",
                state_detail=(
                    detail
                    if affected_id == record_id
                    else "publisher_daily_limit_batch_pause"
                ),
                last_error="",
            )
        if affected_ids:
            still_blocked = [
                dict(item)
                for item in session.get("still_blocked", [])
                if isinstance(item, Mapping)
                and str(item.get("record_id", "")) not in affected_ids
            ]
            manual_review = [
                dict(item)
                for item in session.get("manual_review", [])
                if isinstance(item, Mapping)
                and str(item.get("record_id", "")) not in affected_ids
            ]
            still_blocked.extend(
                {
                    "record_id": affected_id,
                    "publisher": publisher,
                    "state": "daily_limit",
                }
                for affected_id in sorted(affected_ids)
            )
            limited_publishers = {
                str(value).strip().lower()
                for value in session.get("limited_publishers", [])
                if str(value).strip()
            }
            limited_publishers.add(publisher)
            requires_user = bool(
                [item for item in still_blocked if item.get("state") != "daily_limit"]
                or manual_review
            )
            atomic_write_json(
                session_path,
                {
                    **session,
                    "still_blocked": still_blocked,
                    "manual_review": manual_review,
                    "publisher_limit_reached": True,
                    "limited_publishers": sorted(limited_publishers),
                    "pause_required": True,
                    "requires_user": requires_user,
                    "warm_session": False,
                    "next_step": (
                        "The affected publisher remains paused; continue other publishers normally and use --review-retained-session after its limit resets."
                    ),
                    "publisher_limit_recorded_at": utc_now(),
                },
            )
        updated = next(
            item
            for item in workspace.load_manifest()
            if item.get("record_id") == record_id
        )
        workspace.write_summary()
    workspace.log_event("visible_ui_page_state", updated, page_state=normalized, sub_state=sub_state, signals=decisive_signals)
    workspace.write_action_required()
    return updated


def import_visible_pdf(workspace: Workspace, record_id: str, source_pdf: Path) -> Dict[str, str]:
    matches = workspace.selected_rows(statuses=VISIBLE_PDF_IMPORT_STATUSES, ids=(record_id,))
    if not matches:
        raise ValueError("Record was not found or is already complete: %s" % record_id)
    row = matches[0]
    source = source_pdf.expanduser().resolve()
    if not source.is_file() or not is_pdf_file(
        source,
        min_bytes=int(workspace.config.get("download", {}).get("min_pdf_bytes", 1024)),
        max_bytes=int(workspace.config.get("download", {}).get("max_pdf_bytes", 0)),
    ):
        raise FileNotFoundError("Completed PDF was not found: %s" % source)
    inbox = manual_inbox(workspace, row)
    for existing in inbox.glob("*.pdf"):
        raise RuntimeError("Visible PDF inbox is not empty: %s" % existing)
    incoming = inbox / ("visible_%s_%s.pdf" % (row["record_id"], timestamp_slug()))
    shutil.copy2(str(source), str(incoming))
    updated = import_manual_pdf(workspace, row)
    workspace.log_event("visible_ui_pdf_imported", updated, source_name=source.name)
    return updated


def snapshot_downloads(workspace: Workspace, downloads_dir: Path) -> Dict[str, Any]:
    root = downloads_dir.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError("Downloads directory was not found: %s" % root)
    files = {}
    for path in root.iterdir():
        if path.is_file():
            stat = path.stat()
            files[path.name] = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    payload = {
        "schema_version": 1,
        "created_at": utc_now(),
        "downloads_dir": str(root),
        "files": files,
    }
    token = workspace.root / ("download_snapshot_%s.json" % timestamp_slug())
    atomic_write_json(token, payload)
    return {"token": str(token), "downloads_dir": str(root), "file_count": len(files)}


def import_new_download(workspace: Workspace, record_id: str, snapshot: Path) -> Dict[str, str]:
    token = snapshot.expanduser().resolve()
    payload = read_json(token, {})
    if not payload.get("downloads_dir") or not isinstance(payload.get("files"), dict):
        raise ValueError("Invalid download snapshot token")
    root = Path(payload["downloads_dir"]).resolve()
    before = payload["files"]
    def changed(path: Path) -> bool:
        previous = before.get(path.name)
        if not isinstance(previous, dict):
            return True
        stat = path.stat()
        return int(previous.get("size", -1)) != stat.st_size or int(previous.get("mtime_ns", -1)) != stat.st_mtime_ns

    incomplete = [
        path
        for path in root.iterdir()
        if path.is_file() and path.suffix.lower() in (".crdownload", ".part", ".tmp") and changed(path)
    ]
    if incomplete:
        raise RuntimeError("Browser download is still incomplete: %s" % ",".join(path.name for path in incomplete))
    candidates = [
        path
        for path in root.iterdir()
        if path.is_file()
        and changed(path)
        and path.suffix.lower() not in (".crdownload", ".part", ".tmp")
        and is_pdf_file(
            path,
            min_bytes=int(workspace.config.get("download", {}).get("min_pdf_bytes", 1024)),
            max_bytes=int(workspace.config.get("download", {}).get("max_pdf_bytes", 0)),
        )
    ]
    if len(candidates) != 1:
        raise RuntimeError("Expected exactly one new PDF after the visible click, found %s" % len(candidates))
    source = candidates[0]
    first = source.stat()
    time.sleep(1.0)
    second = source.stat()
    if first.st_size != second.st_size or first.st_mtime_ns != second.st_mtime_ns:
        raise RuntimeError("New PDF is still changing; retry after the browser download completes")
    return import_visible_pdf(workspace, record_id, source)


def open_managed_browser(workspace: Workspace, doi: str, confirm: bool) -> Dict[str, Any]:
    if not confirm:
        raise RuntimeError("Opening the managed visible browser requires --confirm-open-managed-browser")
    profile_relative = str(workspace.config.get("browser", {}).get("profile_dir", "_private_runtime/browser_profile"))
    profile = resolve_within(workspace.root, profile_relative)
    if not (profile / ".paper-download-profile").is_file():
        raise RuntimeError("No managed session profile exists; run session-clone first or reuse the already logged-in browser")
    browser = detect_browser_executable()
    if not browser:
        raise FileNotFoundError("No supported visible Edge/Chrome browser executable was detected")
    normalized = normalize_doi(doi)
    url = "https://doi.org/%s" % normalized if normalized else "about:blank"
    process = subprocess.Popen(
        [browser, "--user-data-dir=%s" % profile, "--profile-directory=Default", "--new-window", url],
        close_fds=True,
    )
    payload = {
        "opened_at": utc_now(),
        "browser": browser,
        "profile": str(profile),
        "doi_url": url if normalized else "",
        "pid": process.pid,
        "control_mode": "managed_profile_preview",
    }
    atomic_write_json(workspace.root / "managed_browser_opened.json", payload)
    return payload
