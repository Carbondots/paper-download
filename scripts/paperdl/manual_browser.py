from __future__ import annotations

import os
import shutil
import sys
import webbrowser
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote

from .util import ensure_directory, is_pdf_file, normalize_doi, sha256_file, timestamp_slug, utc_now
from .workspace import Workspace


MANUAL_RUNNABLE_STATUSES = (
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


def detect_browser_executable() -> str:
    candidates: List[str] = []
    if os.name == "nt":
        candidates.extend(
            [
                os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
                os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
            ]
        )
    else:
        for name in ("microsoft-edge", "microsoft-edge-stable", "google-chrome", "firefox", "chromium"):
            resolved = shutil.which(name)
            if resolved:
                candidates.append(resolved)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    return ""


def detect_edge_executable() -> str:
    candidates: List[str] = []
    if os.name == "nt":
        candidates.extend(
            [
                os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
                os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
            ]
        )
    else:
        for name in ("microsoft-edge", "microsoft-edge-stable"):
            resolved = shutil.which(name)
            if resolved:
                candidates.append(resolved)
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    return ""


def doi_landing_url(row: Mapping[str, str]) -> str:
    doi = normalize_doi(row.get("doi"))
    if not doi or doi != row.get("doi"):
        raise ValueError("Manifest row has an invalid DOI")
    return "https://doi.org/%s" % quote(doi, safe="/()-.;:_")


def manual_inbox(workspace: Workspace, row: Mapping[str, str]) -> Path:
    record_id = str(row.get("record_id") or "")
    if not record_id or Path(record_id).name != record_id:
        raise ValueError("Manifest row has an unsafe record_id")
    return ensure_directory(workspace.root / "manual_inbox" / record_id)


def _quarantine_path(workspace: Workspace, source: Path, reason: str) -> Path:
    root = ensure_directory(workspace.root / "quarantine" / "manual_inbox")
    stem = source.stem[:80] or "manual_pdf"
    return root / ("%s_%s_%s.pdf" % (stem, reason, timestamp_slug()))


def import_manual_pdf(workspace: Workspace, row: Mapping[str, str]) -> Dict[str, str]:
    inbox = manual_inbox(workspace, row)
    candidates = sorted(path for path in inbox.iterdir() if path.is_file() and path.suffix.lower() == ".pdf")
    min_bytes = int(workspace.config["download"].get("min_pdf_bytes", 1024))
    max_bytes = int(workspace.config["download"].get("max_pdf_bytes", 157286400))
    valid = [path for path in candidates if is_pdf_file(path, min_bytes=min_bytes, max_bytes=max_bytes)]
    if len(candidates) != 1 or len(valid) != 1:
        detail = "manual_no_pdf" if not candidates else "manual_invalid_or_multiple_pdfs"
        return workspace.update_row(
            row["record_key"],
            status="page_confirmation_needed",
            state_detail=detail,
            last_error="Save exactly one complete PDF into %s, then retry this DOI" % inbox,
        )
    source = valid[0]
    incoming_hash = sha256_file(source)
    target = workspace.target_path(row)
    doi_url = doi_landing_url(row)
    if target.exists():
        existing_valid = is_pdf_file(target, min_bytes=min_bytes, max_bytes=max_bytes)
        if existing_valid and sha256_file(target) == incoming_hash:
            quarantine = _quarantine_path(workspace, source, "duplicate")
            os.replace(str(source), str(quarantine))
            updated = workspace.update_row(
                row["record_key"],
                status="downloaded",
                state_detail="manual_verified_existing_pdf_duplicate_quarantined",
                source_url=doi_url,
                article_url=doi_url,
                pdf_url="",
                resolved_pdf_path=str(target.resolve()),
                pdf_sha256=incoming_hash,
                pdf_size=str(target.stat().st_size),
                last_error="",
            )
            workspace.log_event("manual_pdf_verified", updated, method="manual_doi_browser", path=str(target.resolve()))
            return updated
        quarantine = _quarantine_path(workspace, source, "conflict")
        os.replace(str(source), str(quarantine))
        return workspace.update_row(
            row["record_key"],
            status="registry_ambiguous",
            state_detail="manual_pdf_conflicts_with_existing_target",
            last_error="Incoming PDF moved to quarantine; reconcile before replacing the target",
        )
    os.replace(str(source), str(target))
    if not is_pdf_file(target, min_bytes=min_bytes, max_bytes=max_bytes):
        raise ValueError("Imported manual PDF failed final validation")
    updated = workspace.update_row(
        row["record_key"],
        status="downloaded",
        state_detail="manual_doi_page_verified_pdf",
        source_url=doi_url,
        article_url=doi_url,
        pdf_url="",
        resolved_pdf_path=str(target.resolve()),
        pdf_sha256=sha256_file(target),
        pdf_size=str(target.stat().st_size),
        last_error="",
    )
    workspace.log_event("downloaded", updated, method="manual_doi_browser", path=str(target.resolve()))
    return updated


def manual_plan(workspace: Workspace, limit: int = 0, ids: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    rows = workspace.selected_rows(statuses=MANUAL_RUNNABLE_STATUSES, ids=ids)
    if limit:
        rows = rows[: int(limit)]
    return [
        {
            "record_id": row["record_id"],
            "doi": row["doi"],
            "doi_url": doi_landing_url(row),
            "save_pdf_to": str(manual_inbox(workspace, row)),
            "expected_target": str(workspace.target_path(row)),
        }
        for row in rows
    ]


def run_manual_browser(
    workspace: Workspace,
    limit: int = 0,
    ids: Optional[Iterable[str]] = None,
    confirm: bool = False,
    dry_run: bool = False,
    opener: Optional[Callable[[str], Any]] = None,
    input_fn: Optional[Callable[[str], str]] = None,
) -> Dict[str, Any]:
    plan = manual_plan(workspace, limit=limit, ids=ids)
    if dry_run:
        return {"mode": "manual_doi_only", "opened": 0, "items": plan}
    if not confirm:
        raise RuntimeError("Manual DOI browser mode requires --confirm-manual-browser")
    if not sys.stdin.isatty() and input_fn is None:
        raise RuntimeError("Manual DOI browser mode requires an interactive terminal/PTY")
    open_url = opener or webbrowser.open_new_tab
    prompt = input_fn or input
    results: List[Dict[str, str]] = []
    opened = 0
    for item in plan:
        row = workspace.selected_rows(statuses=MANUAL_RUNNABLE_STATUSES, ids=(item["record_id"],))[0]
        row = workspace.update_row(
            row["record_key"], attempts_browser=str(int(row.get("attempts_browser") or 0) + 1), last_error=""
        )
        workspace.write_progress("manual_doi_browser", current={"record_id": row["record_id"], "doi": row["doi"]})
        print("\nDOI: %s" % row["doi"])
        print("Opening DOI landing page only: %s" % item["doi_url"])
        print("Operate the browser yourself. Save exactly one PDF to: %s" % item["save_pdf_to"])
        print("The program will not inspect or control the browser and will not request a PDF URL.")
        if open_url(item["doi_url"]) is False:
            results.append(
                workspace.update_row(
                    row["record_key"],
                    status="failed",
                    state_detail="manual_browser_open_failed",
                    last_error="The default browser did not accept the DOI landing URL",
                )
            )
            continue
        opened += 1
        response = str(prompt("Press Enter after saving the PDF, type s to skip this DOI, or q to stop: ")).strip().lower()
        if response == "q":
            break
        if response == "s":
            results.append(
                workspace.update_row(
                    row["record_key"], status="skipped", state_detail="manual_user_skipped", last_error=""
                )
            )
            continue
        results.append(import_manual_pdf(workspace, row))
    workspace.write_progress("manual_doi_browser_complete", opened=opened, processed=len(results))
    return {"mode": "manual_doi_only", "opened": opened, "processed": len(results), "results": results}
