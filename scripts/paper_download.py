from __future__ import annotations

import argparse
import importlib.util
import json
import math
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.config import default_config_path
from paperdl.http_downloader import run_fast
from paperdl.input_table import read_input_rows
from paperdl.intake import resolve_intake_rows
from paperdl.lock import WorkspaceLock
from paperdl.manual_browser import detect_browser_executable, detect_edge_executable, run_manual_browser
from paperdl.privacy import cleanup_private_data
from paperdl.reconcile import reconcile_files
from paperdl.session import clone_local_profile
from paperdl.throughput import build_throughput_report
from paperdl.util import configure_utf8_console, is_unc_or_remote_path, normalize_doi, read_json, redact_text, sha256_file
from paperdl.visible_ui import (
    confirm_login,
    import_new_download,
    import_visible_pdf,
    open_managed_browser,
    open_login_pages,
    record_page_state,
    snapshot_downloads,
    visible_plan,
)
from paperdl.visible_click_worker import run_parallel_challenge_preflight, run_visible_clicks
from paperdl.playwright_batch import (
    NoRunnableRecordsError,
    bind_stopped_retained_profile,
    refresh_retained_playwright_session,
    resume_playwright_batch,
    run_playwright_batch,
)
from paperdl.workspace import Workspace


def _csv_values(raw: str) -> Iterable[str]:
    return [value.strip() for value in (raw or "").split(",") if value.strip()]


def _bounded_int(minimum: int, maximum: int):
    def parse(value: str) -> int:
        parsed = int(value)
        if not math.isfinite(parsed) or parsed < minimum or parsed > maximum:
            raise argparse.ArgumentTypeError("must be between %s and %s" % (minimum, maximum))
        return parsed

    return parse


def _bounded_float(minimum: float, maximum: float):
    def parse(value: str) -> float:
        parsed = float(value)
        if not math.isfinite(parsed) or parsed < minimum or parsed > maximum:
            raise argparse.ArgumentTypeError("must be between %s and %s" % (minimum, maximum))
        return parsed

    return parse


def _workspace_path(args: argparse.Namespace) -> Path:
    value = getattr(args, "workspace", None)
    if value:
        result = Path(value).expanduser().resolve()
        if is_unc_or_remote_path(result):
            raise ValueError("Workspace must be on a local drive")
        return result
    input_value = getattr(args, "input", None)
    if input_value:
        source = Path(input_value).expanduser().resolve()
        result = source.parent / (source.stem + "_paper_download")
        if is_unc_or_remote_path(result):
            raise ValueError("Workspace must be on a local drive; pass a local --workspace")
        return result
    raise ValueError("--workspace is required when --input is not supplied")


def _inline_values(args: argparse.Namespace, name: str, split_commas: bool = False) -> Iterable[str]:
    values = getattr(args, name, None) or []
    for value in values:
        if split_commas:
            for item in str(value).split(","):
                if item.strip():
                    yield item.strip()
        elif str(value).strip():
            yield str(value).strip()


def _has_inline_intake(args: argparse.Namespace) -> bool:
    return any(
        list(_inline_values(args, name, split_commas=(name == "dois")))
        for name in ("doi", "dois", "title", "topic", "pdf_url")
    )


def _open_workspace_locked(args: argparse.Namespace, operation: str):
    root = _workspace_path(args)
    root.mkdir(parents=True, exist_ok=True)
    lock = WorkspaceLock(root, operation, force_stale=bool(getattr(args, "force_stale_lock", False)))
    lock.acquire()
    try:
        config_path = Path(args.config).expanduser().resolve() if getattr(args, "config", None) else None
        if config_path is not None and is_unc_or_remote_path(config_path):
            raise ValueError("Config must be read from a local drive")
        workspace = Workspace(
            root,
            config_path,
            allow_external_registry_roots=bool(getattr(args, "authorize_external_registry_roots", False)),
        )
    except Exception:
        lock.release()
        raise
    return workspace, lock


def _initialize_if_requested(workspace: Workspace, args: argparse.Namespace) -> Optional[Dict[str, Any]]:
    input_value = getattr(args, "input", None)
    inline = _has_inline_intake(args)
    if input_value or inline:
        rows = []
        provenance: Dict[str, Any] = {"input_modes": []}
        if input_value:
            input_path = Path(input_value).expanduser().resolve()
            if is_unc_or_remote_path(input_path):
                raise ValueError("Input table must be read from a local drive")
            rows.extend(read_input_rows(input_path))
            provenance.update({"input_name": redact_text(input_path.name), "input_sha256": sha256_file(input_path)})
            provenance["input_modes"].append("table")
        intake = {"rows": [], "rejected": [], "request_links": [], "summary": {}}
        if inline:
            inline_row_offset = len(rows)
            intake = resolve_intake_rows(
                dois=tuple(_inline_values(args, "doi")) + tuple(_inline_values(args, "dois", split_commas=True)),
                titles=tuple(_inline_values(args, "title")),
                topics=tuple(_inline_values(args, "topic")),
                pdf_urls=tuple(_inline_values(args, "pdf_url")),
                topic_count=int(getattr(args, "topic_count", 10)),
            )
            intake["request_links"] = [
                {
                    **link,
                    "source_row": str(inline_row_offset + int(link.get("row_index", 0)) + 2),
                }
                for link in intake["request_links"]
            ]
            rows.extend(intake["rows"])
            provenance["input_modes"].append("inline")
            provenance["inline_summary"] = intake["summary"]
        return workspace.initialize_from_rows(
            rows,
            provenance=provenance,
            extra_rejected=intake["rejected"],
            request_links=intake["request_links"],
        )
    if not workspace.manifest_path.exists():
        raise FileNotFoundError("No manifest exists; provide --input or inline --doi/--title/--topic/--pdf-url")
    return None


def cmd_doctor(args: argparse.Namespace) -> Dict[str, Any]:
    packages = {name: bool(importlib.util.find_spec(name)) for name in ("openpyxl", "requests", "pywinauto", "PIL", "playwright")}
    browser_path = detect_browser_executable()
    edge_path = detect_edge_executable()
    input_report = None
    if args.input:
        rows = read_input_rows(Path(args.input).expanduser().resolve())
        input_report = {"path": str(Path(args.input).expanduser().resolve()), "rows": len(rows)}
    workspace = _workspace_path(args)
    workspace.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix="paper_download_doctor_", dir=str(workspace), delete=True) as handle:
        handle.write(b"ok")
        handle.flush()
    return {
        "python": sys.version.split()[0],
        "python_supported": sys.version_info >= (3, 8),
        "packages": packages,
        "installed_system_browser": browser_path,
        "installed_edge": edge_path,
        "browser_mode": "edge_login_playwright_managed_chromium_batch",
        "browser_control": "Normal Edge is used for first-run or refreshed human login; batch download uses retained Playwright-managed Chromium with DOM locators, bounded visible verification attempts, and human handoff only for unresolved gates",
        "browser_probe_performed": bool(args.probe_browser),
        "codex_capabilities_required": [],
        "codex_capabilities_verified": True,
        "default_config": str(default_config_path()),
        "workspace": str(workspace),
        "workspace_writable": True,
        "input": input_report,
        "core_ready": sys.version_info >= (3, 8) and packages["requests"],
        "browser_ready": bool(browser_path) and packages["pywinauto"] and packages["PIL"],
        "fused_browser_ready": bool(edge_path) and packages["playwright"],
    }


def cmd_init(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "init")
    try:
        result = _initialize_if_requested(workspace, args)
        return {"workspace": str(workspace.root), "initialize": result, "summary": workspace.write_summary()}
    finally:
        lock.release()


def cmd_fast(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "fast")
    try:
        initialized = _initialize_if_requested(workspace, args)
        return {"workspace": str(workspace.root), "initialize": initialized, "fast": run_fast(workspace, limit=args.limit)}
    finally:
        lock.release()


def cmd_browser(args: argparse.Namespace, manual: bool = False) -> Dict[str, Any]:
    confirmed = bool(getattr(args, "confirm_visible_clicks", False) or getattr(args, "confirm_manual_assist", False))
    if not confirmed:
        raise RuntimeError("Visible ordinary clicks require --confirm-visible-clicks; challenges and login remain human-only")
    workspace, lock = _open_workspace_locked(args, "visible-click")
    try:
        initialized = _initialize_if_requested(workspace, args)
        result = run_visible_clicks(
            workspace,
            limit=args.limit,
            ids=_csv_values(args.ids),
            publishers=_csv_values(args.publishers),
            include_elsevier=args.include_elsevier,
            interactive=True,
            downloads_dir=getattr(args, "downloads_dir", None),
        )
        return {"workspace": str(workspace.root), "initialize": initialized, "visible_click": result}
    finally:
        lock.release()


def cmd_manual_browser(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "manual-doi-browser")
    try:
        initialized = _initialize_if_requested(workspace, args)
        result = run_manual_browser(
            workspace,
            limit=args.limit,
            ids=_csv_values(args.ids),
            confirm=args.confirm_manual_browser,
            dry_run=args.dry_run,
        )
        return {"workspace": str(workspace.root), "initialize": initialized, "manual_browser": result}
    finally:
        lock.release()


def cmd_run(args: argparse.Namespace) -> Dict[str, Any]:
    if not args.confirm_visible_clicks:
        raise RuntimeError("The full run requires --confirm-visible-clicks")
    workspace, lock = _open_workspace_locked(args, "run")
    try:
        initialized = _initialize_if_requested(workspace, args)
        fast = run_fast(workspace, limit=0)
        visible = run_visible_clicks(
            workspace,
            limit=args.limit,
            ids=_csv_values(args.ids),
            publishers=_csv_values(args.publishers),
            include_elsevier=args.include_elsevier,
            interactive=True,
            downloads_dir=args.downloads_dir,
        )
        return {"workspace": str(workspace.root), "initialize": initialized, "fast": fast, "visible_click": visible}
    finally:
        lock.release()


def cmd_preflight(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "login-open")
    try:
        initialized = _initialize_if_requested(workspace, args)
        result = open_login_pages(
            workspace,
            include_elsevier=args.include_elsevier,
            confirm=args.confirm_open_login_pages,
            dry_run=args.dry_run,
            source_profile=args.source_profile,
            source_user_data=args.source_user_data,
            ids=_csv_values(args.ids),
            publishers=_csv_values(args.publishers),
        )
        return {"workspace": str(workspace.root), "initialize": initialized, "login_open": result}
    finally:
        lock.release()


def cmd_login_confirm(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "login-confirm")
    try:
        return {
            "workspace": str(workspace.root),
            "login_confirmation": confirm_login(
                workspace,
                _csv_values(args.publishers),
                args.confirm_user_logged_in,
                source_profile=args.source_profile,
            ),
        }
    finally:
        lock.release()


def cmd_clone(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "session-clone")
    try:
        if not (workspace.root / "login_confirmation.json").is_file():
            raise RuntimeError("Run login-confirm after the user replies 已登录 before cloning local session state")
        result = clone_local_profile(
            workspace,
            args.source_user_data,
            args.source_profile,
            authorize=args.authorize_local_session_clone,
            source_browser_closed=args.source_browser_closed,
        )
        return {"workspace": str(workspace.root), "session_clone": result}
    finally:
        lock.release()


def cmd_visible_plan(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "visible-plan")
    try:
        initialized = _initialize_if_requested(workspace, args)
        result = visible_plan(
            workspace,
            limit=args.limit,
            ids=_csv_values(args.ids),
            include_elsevier=args.include_elsevier,
            publishers=_csv_values(args.publishers),
        )
        return {"workspace": str(workspace.root), "initialize": initialized, "visible_plan": result}
    finally:
        lock.release()


def cmd_parallel_challenge_preflight(args: argparse.Namespace) -> Dict[str, Any]:
    if not args.confirm_parallel_challenge_preflight:
        raise RuntimeError("Opening five normal Edge DOI pages requires --confirm-parallel-challenge-preflight")
    workspace, lock = _open_workspace_locked(args, "parallel-challenge-preflight")
    try:
        initialized = _initialize_if_requested(workspace, args)
        result = run_parallel_challenge_preflight(
            workspace,
            batch_size=args.batch_size,
            ids=_csv_values(args.ids),
            publishers=_csv_values(args.publishers),
            include_elsevier=args.include_elsevier,
            checkpoints_seconds=(args.first_check_seconds, args.final_check_seconds),
        )
        return {"workspace": str(workspace.root), "initialize": initialized, "parallel_challenge_preflight": result}
    finally:
        lock.release()


def cmd_playwright_batch(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "playwright-batch")
    try:
        initialized = _initialize_if_requested(workspace, args)
        profile_binding = None
        drain_rounds = []
        drain_stop_reason = ""
        if args.bind_stopped_private_profile:
            if not args.reuse_private_chromium_session:
                raise RuntimeError(
                    "--bind-stopped-private-profile requires --reuse-private-chromium-session"
                )
            if args.resume_playwright_session or args.review_retained_session or args.refresh_retained_session:
                raise RuntimeError(
                    "Legacy stopped-profile binding cannot be combined with resume/refresh actions"
                )
            profile_binding = bind_stopped_retained_profile(
                workspace,
                args.bind_stopped_private_profile,
            )
        if args.refresh_retained_session:
            if not args.reuse_live_edge_session:
                raise RuntimeError("Retained-session refresh requires --reuse-live-edge-session")
            if args.legacy_closed_profile_session or args.source_browser_closed or args.source_user_data is not None:
                raise RuntimeError("Retained-session refresh accepts only the confirmed live Edge session")
            result = refresh_retained_playwright_session(
                workspace,
                source_profile=args.source_profile,
                authorize_session_transfer=args.authorize_session_transfer,
            )
            fast = None
        elif args.resume_playwright_session:
            if not args.confirm_user_verified:
                raise RuntimeError("Resuming after a challenge requires --confirm-user-verified")
            result = resume_playwright_batch(workspace, confirm_user_verified=True)
            fast = None
        elif args.review_retained_session:
            result = resume_playwright_batch(workspace, review_visible_state=True)
            fast = None
        else:
            if not args.confirm_playwright_batch:
                raise RuntimeError("Playwright batch requires --confirm-playwright-batch")
            if args.human_challenge_review:
                if not args.reuse_private_chromium_session:
                    raise RuntimeError(
                        "Human challenge review requires --reuse-private-chromium-session"
                    )
                if not tuple(_csv_values(args.ids)):
                    raise RuntimeError(
                        "Human challenge review requires explicit --ids so ordinary rows are not opened accidentally"
                    )
            fast = run_fast(workspace, limit=0)
            requested_ids = tuple(_csv_values(args.ids))
            unresolved_statuses = (
                "pending",
                "failed",
                "browser_needed",
                "login",
                "challenge",
                "cookie_auth_missing",
                "page_confirmation_needed",
                "retry_exhausted",
            ) + (("daily_limit",) if requested_ids else ())
            unresolved = workspace.selected_rows(
                statuses=unresolved_statuses,
                ids=requested_ids or None,
            )
            unresolved = [row for row in unresolved if normalize_doi(row.get("doi", ""))]
            if not unresolved:
                result = {
                    "mode": "paper_fast_first_then_fused_browser",
                    "skipped": True,
                    "reason": "no_unresolved_doi_records_after_fast_pass",
                    "requires_user": False,
                }
            else:
                if args.reuse_live_edge_session:
                    if args.source_user_data is not None:
                        raise RuntimeError(
                            "Live Edge reuse reads its workspace-bound profile from edge_login_session.json; "
                            "do not pass --source-user-data"
                        )
                    if args.source_browser_closed:
                        raise RuntimeError(
                            "Live Edge reuse requires the login Edge to remain open; "
                            "do not pass --source-browser-closed"
                        )
                    source_user_data = None
                elif args.reuse_private_chromium_session:
                    if args.source_user_data is not None or args.source_browser_closed:
                        raise RuntimeError("Private Chromium reuse does not accept Edge transfer inputs")
                    source_user_data = None
                else:
                    if not args.legacy_closed_profile_session:
                        raise RuntimeError(
                            "Choose --reuse-private-chromium-session, --reuse-live-edge-session, or explicitly select "
                            "--legacy-closed-profile-session for the old closed-profile path"
                        )
                    if args.source_user_data is None:
                        raise RuntimeError(
                            "Legacy closed-profile transfer requires --source-user-data"
                        )
                    if not args.source_browser_closed:
                        raise RuntimeError(
                            "Legacy closed-profile transfer requires --source-browser-closed"
                        )
                    source_user_data = args.source_user_data
                try:
                    result = run_playwright_batch(
                        workspace,
                        source_user_data=source_user_data,
                        source_profile=args.source_profile,
                        batch_size=args.batch_size,
                        ids=requested_ids,
                        publishers=_csv_values(args.publishers),
                        include_elsevier=args.include_elsevier,
                        checkpoints_seconds=(
                            tuple(90 * value for value in range(1, args.human_review_rounds + 1))
                            if args.human_challenge_review
                            else (args.first_check_seconds, args.final_check_seconds)
                        ),
                        authorize_session_transfer=args.authorize_session_transfer,
                        source_browser_closed=args.source_browser_closed,
                        reuse_live_edge_session=args.reuse_live_edge_session,
                        reuse_private_chromium_session=args.reuse_private_chromium_session,
                        human_challenge_review=args.human_challenge_review,
                        recover_missing_retained_targets=args.recover_missing_retained_targets,
                    )
                except NoRunnableRecordsError:
                    if args.drain_batches <= 1 or requested_ids or args.human_challenge_review:
                        raise
                    drain_stop_reason = "no_runnable_doi_records"
                    result = {
                        "mode": "paper_fast_first_then_fused_browser",
                        "skipped": True,
                        "reason": drain_stop_reason,
                        "requires_user": False,
                    }
                if not result.get("skipped"):
                    drain_rounds = [
                        {
                            "round": 1,
                            "batch_size": int(result.get("batch_size", 0) or 0),
                            "retained_pages": len(result.get("pages", [])),
                            "requires_user": bool(result.get("requires_user")),
                        }
                    ]
                if (
                    args.drain_batches > 1
                    and not requested_ids
                    and not args.human_challenge_review
                    and not result.get("skipped")
                ):
                    previous_downloaded = workspace.write_summary().get("downloaded_rows", 0)
                    for round_number in range(2, args.drain_batches + 1):
                        retained_pages = len(result.get("pages", []))
                        if retained_pages >= args.batch_size:
                            break
                        try:
                            result = run_playwright_batch(
                                workspace,
                                source_user_data=None,
                                source_profile=args.source_profile,
                                batch_size=args.batch_size,
                                ids=(),
                                publishers=_csv_values(args.publishers),
                                include_elsevier=args.include_elsevier,
                                checkpoints_seconds=(args.first_check_seconds, args.final_check_seconds),
                                authorize_session_transfer=False,
                                source_browser_closed=False,
                                reuse_live_edge_session=False,
                                reuse_private_chromium_session=True,
                                human_challenge_review=False,
                                recover_missing_retained_targets=False,
                            )
                        except NoRunnableRecordsError:
                            drain_stop_reason = "no_runnable_doi_records"
                            break
                        summary = workspace.write_summary()
                        downloaded = int(summary.get("downloaded_rows", 0) or 0)
                        drain_rounds.append(
                            {
                                "round": round_number,
                                "batch_size": int(result.get("batch_size", 0) or 0),
                                "retained_pages": len(result.get("pages", [])),
                                "requires_user": bool(result.get("requires_user")),
                                "new_downloads": max(0, downloaded - int(previous_downloaded)),
                            }
                        )
                        if downloaded == previous_downloaded and len(result.get("pages", [])) >= args.batch_size:
                            break
                        previous_downloaded = downloaded
        return {
            "workspace": str(workspace.root),
            "initialize": initialized,
            "legacy_profile_binding": (
                {
                    "chromium_profile_root": profile_binding.get("chromium_profile_root", ""),
                    "legacy_profile_bound_at": profile_binding.get("legacy_profile_bound_at", ""),
                }
                if profile_binding
                else None
            ),
            "fast_first": fast,
            "playwright_batch": result,
            "drain_rounds": drain_rounds,
            "drain_stop_reason": drain_stop_reason,
        }
    finally:
        lock.release()


def cmd_page_state(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "record-page-state")
    try:
        result = record_page_state(workspace, args.id, args.page_state, args.sub_state, args.signals)
        return {"workspace": str(workspace.root), "record": result}
    finally:
        lock.release()


def cmd_import_visible(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "import-visible")
    try:
        result = import_visible_pdf(workspace, args.id, args.pdf)
        workspace.scan_registry()
        return {"workspace": str(workspace.root), "record": result}
    finally:
        lock.release()


def cmd_download_snapshot(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "download-snapshot")
    try:
        return {"workspace": str(workspace.root), "snapshot": snapshot_downloads(workspace, args.downloads_dir)}
    finally:
        lock.release()


def cmd_import_new(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "import-new-download")
    try:
        return {"workspace": str(workspace.root), "record": import_new_download(workspace, args.id, args.snapshot)}
    finally:
        lock.release()


def cmd_open_managed(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "managed-browser-open")
    try:
        return {
            "workspace": str(workspace.root),
            "managed_browser": open_managed_browser(workspace, args.doi, args.confirm_open_managed_browser),
        }
    finally:
        lock.release()


def cmd_reconcile(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "reconcile-apply" if args.apply else "reconcile-dry-run")
    try:
        return {"workspace": str(workspace.root), "reconcile": reconcile_files(workspace, apply=args.apply)}
    finally:
        lock.release()


def cmd_cleanup(args: argparse.Namespace) -> Dict[str, Any]:
    workspace, lock = _open_workspace_locked(args, "privacy-cleanup-apply" if args.apply else "privacy-cleanup-dry-run")
    try:
        result = cleanup_private_data(
            workspace,
            remove_artifacts=args.artifacts,
            remove_profile=args.profile,
            apply=args.apply,
            confirm=args.confirm_delete_private_data,
        )
        return {"workspace": str(workspace.root), "privacy_cleanup": result}
    finally:
        lock.release()


def cmd_monitor(args: argparse.Namespace) -> Dict[str, Any]:
    return cmd_browser(args, manual=False)


def cmd_status(args: argparse.Namespace) -> Dict[str, Any]:
    root = _workspace_path(args)
    return {
        "workspace": str(root),
        "summary": read_json(root / "download_summary.json", {}),
        "action_required": read_json(root / "browser_action_required.json", {}),
        "progress": read_json(root / "download_progress.json", {}),
        "monitor": read_json(root / "monitor_state.json", {}),
    }


def cmd_throughput_report(args: argparse.Namespace) -> Dict[str, Any]:
    root = _workspace_path(args)
    report = build_throughput_report(
        root / "download_events.jsonl",
        recent_hours=args.hours,
    )
    return {"workspace": str(root), "throughput": report}


def _add_workspace_options(parser: argparse.ArgumentParser, input_allowed: bool = True) -> None:
    if input_allowed:
        parser.add_argument("--input", type=Path, help="CSV, TSV, TXT, LIST, XLSX, or XLSM DOI/PDF table")
        parser.add_argument("--doi", action="append", default=[], help="One DOI; repeat for multiple values")
        parser.add_argument("--dois", action="append", default=[], help="Comma-separated DOI values; repeatable")
        parser.add_argument("--title", action="append", default=[], help="Exact title resolved through Crossref; repeatable")
        parser.add_argument("--topic", action="append", default=[], help="Bounded Crossref topic query; repeatable")
        parser.add_argument("--topic-count", type=_bounded_int(1, 100), default=10, help="Maximum Crossref results per topic")
        parser.add_argument("--pdf-url", action="append", default=[], help="Query-free public direct PDF URL; repeatable")
    parser.add_argument("--workspace", type=Path, help="Resumable output workspace; defaults next to --input")
    parser.add_argument("--config", type=Path, help="Optional config JSON override")
    parser.add_argument("--force-stale-lock", action="store_true", help="Recover a stale lock only after verifying its process is gone")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="paper-download", description="Portable, resumable DOI/title/topic/direct-PDF batch downloader")
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser("doctor", help="Check Python dependencies, a visible system browser, and required Codex capabilities")
    _add_workspace_options(doctor)
    doctor.add_argument("--probe-browser", action="store_true", help="Compatibility flag; detection only, never launches or controls the browser")
    doctor.set_defaults(handler=cmd_doctor)

    init = subparsers.add_parser("init", help="Create or refresh a workspace manifest from a DOI table")
    _add_workspace_options(init)
    init.set_defaults(handler=cmd_init)

    fast = subparsers.add_parser("fast", help="Initial public/OA HTTP pass before any browser work")
    _add_workspace_options(fast)
    fast.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    fast.set_defaults(handler=cmd_fast)

    browser = subparsers.add_parser(
        "browser",
        aliases=["visible-click"],
        help="Open normal Edge from each DOI and automate ordinary UIA-recognized PDF/download clicks",
    )
    _add_workspace_options(browser)
    browser.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    browser.add_argument("--ids", default="")
    browser.add_argument("--include-elsevier", action="store_true", help="Include Elsevier after other publishers")
    browser.add_argument("--publishers", default="", help="Optional comma-separated publisher filter")
    browser.add_argument("--downloads-dir", type=Path, help="Browser download directory; defaults to the user's Downloads folder")
    browser.add_argument("--confirm-visible-clicks", action="store_true", help="Authorize ordinary Cookie/PDF/download coordinate clicks; never challenge clicks")
    browser.set_defaults(handler=lambda args: cmd_browser(args, manual=False), confirm_manual_assist=False)

    run = subparsers.add_parser("run", help="Run the public/OA pass, then normal-Edge visible ordinary clicks and validated import")
    _add_workspace_options(run)
    run.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    run.add_argument("--ids", default="")
    run.add_argument("--include-elsevier", action="store_true", help="Include Elsevier only after other publishers are verified")
    run.add_argument("--publishers", default="", help="Optional comma-separated publisher filter")
    run.add_argument("--downloads-dir", type=Path, help="Browser download directory; defaults to the user's Downloads folder")
    run.add_argument("--confirm-visible-clicks", action="store_true", help="Authorize ordinary Cookie/PDF/download coordinate clicks; never challenge clicks")
    run.set_defaults(handler=cmd_run)

    manual_browser = subparsers.add_parser("manual-browser", help="Open DOI landing pages sequentially; user controls all browser actions")
    _add_workspace_options(manual_browser)
    manual_browser.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    manual_browser.add_argument("--ids", default="")
    manual_browser.add_argument("--dry-run", action="store_true", help="Print DOI-only plan without opening a browser")
    manual_browser.add_argument("--confirm-manual-browser", action="store_true", help="Confirm that the user will control the browser")
    manual_browser.set_defaults(handler=cmd_manual_browser)

    preflight = subparsers.add_parser(
        "login-open",
        aliases=["auth-preflight", "edge-login-open"],
        help="Open one DOI landing page per publisher in a workspace-bound live Edge CDP session",
    )
    _add_workspace_options(preflight)
    preflight.add_argument("--include-elsevier", action="store_true", help="Open Elsevier last; omit during non-Elsevier bring-up")
    preflight.add_argument("--ids", default="", help="Optional comma-separated record IDs for a targeted login window")
    preflight.add_argument("--publishers", default="", help="Optional comma-separated publisher filter")
    preflight.add_argument("--source-profile", default="Default", help="Normal Edge profile directory used for login")
    preflight.add_argument(
        "--source-user-data",
        type=Path,
        default=None,
        help="Optional workspace/_private_runtime Edge user-data root; defaults to the workspace-managed login profile",
    )
    preflight.add_argument("--dry-run", action="store_true")
    preflight.add_argument("--confirm-open-login-pages", action="store_true")
    preflight.set_defaults(handler=cmd_preflight)

    login_confirm = subparsers.add_parser("login-confirm", help="Record the user's explicit 已登录 confirmation without storing secrets")
    _add_workspace_options(login_confirm, input_allowed=False)
    login_confirm.add_argument("--publishers", default="")
    login_confirm.add_argument("--source-profile", default="Default", help="Edge profile directory used for this login")
    login_confirm.add_argument("--confirm-user-logged-in", action="store_true")
    login_confirm.set_defaults(handler=cmd_login_confirm)

    assist = subparsers.add_parser("manual-assist", help="Automate ordinary visible clicks while pausing for human login/challenge handling")
    _add_workspace_options(assist)
    assist.add_argument("--ids", default="", help="Optional comma-separated record IDs; omit to use publisher/limit filters")
    assist.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    assist.add_argument("--confirm-manual-assist", action="store_true")
    assist.add_argument("--include-elsevier", action="store_true", help="Include Elsevier after other publishers")
    assist.add_argument("--publishers", default="", help="Optional comma-separated publisher filter")
    assist.add_argument("--downloads-dir", type=Path, help="Browser download directory; defaults to the user's Downloads folder")
    assist.set_defaults(handler=lambda args: cmd_browser(args, manual=True), confirm_visible_clicks=False)

    clone = subparsers.add_parser("session-clone", help="Copy selected same-user Chromium session state after login confirmation and browser shutdown")
    _add_workspace_options(clone, input_allowed=False)
    clone.add_argument("--source-user-data", type=Path, required=True)
    clone.add_argument("--source-profile", default="Default")
    clone.add_argument("--authorize-local-session-clone", action="store_true")
    clone.add_argument("--source-browser-closed", action="store_true")
    clone.set_defaults(handler=cmd_clone)

    visible = subparsers.add_parser("visible-plan", help="Create an Elsevier-last queue for a normal user-controlled browser")
    _add_workspace_options(visible)
    visible.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    visible.add_argument("--ids", default="")
    visible.add_argument("--include-elsevier", action="store_true")
    visible.add_argument("--publishers", default="", help="Optional comma-separated publisher filter, for example elsevier")
    visible.set_defaults(handler=cmd_visible_plan)

    parallel_challenge = subparsers.add_parser(
        "parallel-challenge-preflight",
        aliases=["challenge-preflight"],
        help="Open up to five publisher DOI pages in normal Edge, then recheck challenge state after 90s without clicking page controls",
    )
    _add_workspace_options(parallel_challenge)
    parallel_challenge.add_argument("--ids", default="", help="Optional comma-separated record IDs")
    parallel_challenge.add_argument("--publishers", default="", help="Optional comma-separated publisher filter")
    parallel_challenge.add_argument("--include-elsevier", action="store_true", help="Include Elsevier only after other publishers")
    parallel_challenge.add_argument("--batch-size", type=_bounded_int(1, 5), default=5)
    parallel_challenge.add_argument("--first-check-seconds", type=_bounded_int(1, 3600), default=90)
    parallel_challenge.add_argument("--final-check-seconds", type=_bounded_int(1, 3600), default=90)
    parallel_challenge.add_argument(
        "--confirm-parallel-challenge-preflight",
        action="store_true",
        help="Authorize opening normal Edge DOI pages; the preflight never clicks page controls",
    )
    parallel_challenge.set_defaults(handler=cmd_parallel_challenge_preflight)

    playwright_batch = subparsers.add_parser(
        "playwright-batch",
        aliases=["parallel-playwright-batch", "fused-batch"],
        help="Run the HTTP/OA pass first, then use private Playwright Chromium with an authorized same-user Edge session for up to five unresolved DOI pages",
    )
    _add_workspace_options(playwright_batch)
    playwright_batch.add_argument(
        "--source-user-data",
        type=Path,
        default=None,
        help="Legacy closed Edge user-data root; omit when reusing the recorded live Edge session",
    )
    playwright_batch.add_argument("--source-profile", default="Default")
    playwright_batch.add_argument("--ids", default="")
    playwright_batch.add_argument("--publishers", default="")
    playwright_batch.add_argument("--include-elsevier", action="store_true")
    playwright_batch.add_argument("--batch-size", type=_bounded_int(1, 5), default=5)
    playwright_batch.add_argument(
        "--drain-batches",
        type=_bounded_int(1, 100),
        default=1,
        help="Keep reusing the same private Chromium for this many rolling batches, stopping when all live slots require user action",
    )
    playwright_batch.add_argument("--first-check-seconds", type=_bounded_int(1, 3600), default=90)
    playwright_batch.add_argument("--final-check-seconds", type=_bounded_int(1, 3600), default=90)
    playwright_batch.add_argument("--confirm-playwright-batch", action="store_true")
    playwright_batch.add_argument(
        "--recover-missing-retained-targets",
        action="store_true",
        help=(
            "After an interrupted controller run, defer only recorded retained targets "
            "that are absent from the still-owned private Chromium before continuing"
        ),
    )
    playwright_batch.add_argument(
        "--human-challenge-review",
        action="store_true",
        help="Open explicit retained-Chromium targets for user challenge clicks; never auto-click verification controls",
    )
    playwright_batch.add_argument(
        "--human-review-rounds",
        type=_bounded_int(1, 10),
        default=4,
        help="Human review mode only: recheck visible page state every 90 seconds for this many rounds",
    )
    playwright_batch.add_argument("--authorize-session-transfer", action="store_true", help="Authorize in-memory same-user Edge cookie transfer for this run")
    session_mode = playwright_batch.add_mutually_exclusive_group()
    session_mode.add_argument(
        "--reuse-live-edge-session",
        action="store_true",
        help="Reuse the confirmed running workspace Edge over loopback CDP and keep it open",
    )
    session_mode.add_argument(
        "--legacy-closed-profile-session",
        action="store_true",
        help="Explicitly use the legacy closed Edge profile transfer path",
    )
    session_mode.add_argument(
        "--reuse-private-chromium-session",
        action="store_true",
        help="Reconnect to the retained private Chromium session without reopening Edge",
    )
    playwright_batch.add_argument(
        "--bind-stopped-private-profile",
        default="",
        help=(
            "One-time legacy migration: bind a stopped retained session to an existing "
            "workspace-relative _private_runtime Chromium profile before reuse"
        ),
    )
    playwright_batch.add_argument(
        "--source-browser-closed",
        action="store_true",
        help="Legacy mode only: confirm the selected source profile is closed; the tool never kills Edge",
    )
    retained_action = playwright_batch.add_mutually_exclusive_group()
    retained_action.add_argument("--resume-playwright-session", action="store_true", help="Reconnect to the persistent managed Chromium after human challenge completion")
    retained_action.add_argument("--review-retained-session", action="store_true", help="Probe retained pages without claiming verification; download only pages already classified as article/PDF")
    retained_action.add_argument("--refresh-retained-session", action="store_true", help="Inject a newly confirmed live Edge login into the existing retained Chromium")
    playwright_batch.add_argument("--confirm-user-verified", action="store_true", help="Confirm the user completed visible challenge/login steps before resume")
    playwright_batch.set_defaults(handler=cmd_playwright_batch)

    page_state = subparsers.add_parser("record-page-state", help="Persist an html-web classification after visible inspection")
    _add_workspace_options(page_state, input_allowed=False)
    page_state.add_argument("--id", required=True)
    page_state.add_argument("--page-state", required=True, choices=("article_page", "pdf_page", "login_page", "challenge_page", "article", "pdf", "login", "challenge", "daily_limit"))
    page_state.add_argument("--sub-state", default="")
    page_state.add_argument("--signals", default="")
    page_state.set_defaults(handler=cmd_page_state)

    imported = subparsers.add_parser("import-visible", help="Validate and archive one PDF downloaded through the visible browser")
    _add_workspace_options(imported, input_allowed=False)
    imported.add_argument("--id", required=True)
    imported.add_argument("--pdf", type=Path, required=True)
    imported.set_defaults(handler=cmd_import_visible)

    download_snapshot = subparsers.add_parser("download-snapshot", help="Record a pre-click inventory of the browser download directory")
    _add_workspace_options(download_snapshot, input_allowed=False)
    download_snapshot.add_argument("--downloads-dir", type=Path, required=True)
    download_snapshot.set_defaults(handler=cmd_download_snapshot)

    import_new = subparsers.add_parser("import-new-download", help="Import the single stable PDF created after a download snapshot")
    _add_workspace_options(import_new, input_allowed=False)
    import_new.add_argument("--id", required=True)
    import_new.add_argument("--snapshot", type=Path, required=True)
    import_new.set_defaults(handler=cmd_import_new)

    managed_open = subparsers.add_parser("managed-browser-open", help="Launch a normal visible browser window with the cloned same-user profile")
    _add_workspace_options(managed_open, input_allowed=False)
    managed_open.add_argument("--doi", default="", help="Optional DOI landing page to open")
    managed_open.add_argument("--confirm-open-managed-browser", action="store_true")
    managed_open.set_defaults(handler=cmd_open_managed)

    reconcile = subparsers.add_parser("reconcile", help="Plan invalid/duplicate quarantine; --apply moves files but never deletes them")
    _add_workspace_options(reconcile, input_allowed=False)
    reconcile.add_argument("--apply", action="store_true")
    reconcile.add_argument(
        "--authorize-external-registry-roots",
        action="store_true",
        help="Allow this invocation to scan configured local external registry roots; UNC/network drives remain blocked",
    )
    reconcile.set_defaults(handler=cmd_reconcile)

    cleanup = subparsers.add_parser("privacy-cleanup", help="Plan or explicitly remove sensitive browser artifacts/profile data")
    _add_workspace_options(cleanup, input_allowed=False)
    cleanup.add_argument("--artifacts", action="store_true", help="Select saved HTML/screenshots/probes")
    cleanup.add_argument("--profile", action="store_true", help="Select the managed dedicated browser profile")
    cleanup.add_argument("--apply", action="store_true", help="Delete the selected private data after writing a plan")
    cleanup.add_argument("--confirm-delete-private-data", action="store_true", help="Required confirmation for --apply")
    cleanup.set_defaults(handler=cmd_cleanup)

    monitor_parser = subparsers.add_parser("monitor", help="Resume one visible-click queue pass; pauses safely for login/challenge")
    _add_workspace_options(monitor_parser)
    monitor_parser.add_argument("--browser", choices=("never", "auto"), default="auto")
    monitor_parser.add_argument("--limit", type=_bounded_int(0, 1000000), default=0)
    monitor_parser.add_argument("--max-cycles", type=_bounded_int(1, 1000), default=20)
    monitor_parser.add_argument("--max-idle-cycles", type=_bounded_int(1, 100), default=3)
    monitor_parser.add_argument("--max-errors", type=_bounded_int(1, 100), default=3)
    monitor_parser.add_argument("--cycle-delay-seconds", type=_bounded_float(0.0, 3600.0), default=15.0)
    monitor_parser.add_argument("--ids", default="")
    monitor_parser.add_argument("--publishers", default="")
    monitor_parser.add_argument("--include-elsevier", action="store_true")
    monitor_parser.add_argument("--downloads-dir", type=Path)
    monitor_parser.add_argument("--confirm-visible-clicks", action="store_true")
    monitor_parser.set_defaults(handler=cmd_monitor)

    status = subparsers.add_parser("status", help="Read current summary, progress, action-required, and monitor state")
    _add_workspace_options(status, input_allowed=False)
    status.set_defaults(handler=cmd_status)
    throughput = subparsers.add_parser(
        "throughput-report",
        help="Summarize recent deterministic batch stage timings and download rate",
    )
    _add_workspace_options(throughput, input_allowed=False)
    throughput.add_argument("--hours", type=_bounded_int(1, 720), default=24)
    throughput.set_defaults(handler=cmd_throughput_report)
    return parser


def main() -> int:
    configure_utf8_console()
    parser = build_parser()
    args = parser.parse_args()
    try:
        result = args.handler(args)
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    except KeyboardInterrupt:
        print(json.dumps({"error": "interrupted"}, ensure_ascii=False))
        return 130
    except Exception as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": redact_text(exc)}, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
