from __future__ import annotations

import csv
import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from .config import configured_path, ensure_workspace_config, load_config
from .input_table import build_manifest_records, direct_pdf_record_key, read_input_rows, safe_direct_pdf_url
from .util import (
    append_jsonl,
    atomic_write_csv,
    atomic_write_json,
    ensure_directory,
    filename_key,
    harden_private_path,
    is_unc_or_remote_path,
    is_pdf_file,
    normalize_doi,
    read_json,
    redact_text,
    resolve_within,
    sanitize_for_log,
    sha256_file,
    timestamp_slug,
    utc_now,
)


MANIFEST_FIELDS = (
    "record_key",
    "record_id",
    "source_id",
    "source_row",
    "input_kind",
    "query",
    "doi",
    "title",
    "journal",
    "publisher",
    "source_url",
    "article_url",
    "pdf_url",
    "direct_pdf_url",
    "target_pdf",
    "resolved_pdf_path",
    "pdf_sha256",
    "pdf_size",
    "status",
    "state_detail",
    "attempts_fast",
    "attempts_browser",
    "last_error",
    "updated_at",
)

LEGACY_MANIFEST_FIELDS = tuple(
    field for field in MANIFEST_FIELDS if field not in ("input_kind", "query", "direct_pdf_url")
)


VALID_STATUSES = {
    "pending", "downloaded", "browser_needed", "login", "challenge", "cookie_auth_missing",
    "daily_limit", "page_confirmation_needed", "access_denied", "not_found", "skipped", "failed",
    "registry_ambiguous", "quarantined", "retry_exhausted",
}
ACTION_STATUSES = {"login", "challenge", "cookie_auth_missing", "page_confirmation_needed", "access_denied", "registry_ambiguous", "quarantined", "retry_exhausted"}
PAUSE_STATUSES = {"daily_limit"}
TERMINAL_STATUSES = {"downloaded", "not_found", "skipped", "access_denied"}
RUNNABLE_STATUSES = {"pending", "failed", "browser_needed", "cookie_auth_missing", "page_confirmation_needed"}


def validate_manifest_rows(rows: Sequence[Mapping[str, str]]) -> None:
    seen_record_keys = set()
    seen_record_ids = set()
    seen_targets = set()
    for index, row in enumerate(rows, start=2):
        doi = normalize_doi(row.get("doi"))
        record_identity = row.get("record_key") or ""
        direct_pdf_url = row.get("direct_pdf_url") or ""
        if doi:
            if doi != row.get("doi") or record_identity != doi:
                raise ValueError("Manifest row %s has an invalid or non-normalized DOI/record_key" % index)
        else:
            expected_key = direct_pdf_record_key(direct_pdf_url)
            if not direct_pdf_url or record_identity != expected_key or not re.fullmatch(r"urlsha256:[0-9a-f]{64}", record_identity):
                raise ValueError("Manifest row %s has an invalid direct-PDF record_key" % index)
        expected_id = "pd_" + hashlib.sha1(record_identity.encode("utf-8")).hexdigest()[:12]
        if row.get("record_id") != expected_id:
            raise ValueError("Manifest row %s has an invalid record_id" % index)
        input_kind = row.get("input_kind") or ("doi" if doi else "pdf_url")
        if input_kind not in ("table", "doi", "title", "topic", "pdf_url"):
            raise ValueError("Manifest row %s has invalid input_kind" % index)
        if redact_text(row.get("query") or "") != (row.get("query") or ""):
            raise ValueError("Manifest row %s contains an unredacted query" % index)
        status = row.get("status") or ""
        if status not in VALID_STATUSES:
            raise ValueError("Manifest row %s has invalid status %s" % (index, status))
        target = row.get("target_pdf") or ""
        if not target or Path(target).name != target or Path(target).suffix.lower() != ".pdf":
            raise ValueError("Manifest row %s has unsafe target_pdf" % index)
        for field in ("attempts_fast", "attempts_browser"):
            try:
                attempts = int(row.get(field) or 0)
            except ValueError as exc:
                raise ValueError("Manifest row %s has invalid %s" % (index, field)) from exc
            if attempts < 0 or attempts > 100000:
                raise ValueError("Manifest row %s has out-of-range %s" % (index, field))
        digest = row.get("pdf_sha256") or ""
        if digest and not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("Manifest row %s has invalid pdf_sha256" % index)
        size = row.get("pdf_size") or ""
        if size:
            try:
                if int(size) < 0:
                    raise ValueError
            except ValueError as exc:
                raise ValueError("Manifest row %s has invalid pdf_size" % index) from exc
        for field in ("source_url", "article_url", "pdf_url", "direct_pdf_url"):
            value = row.get(field) or ""
            if value and redact_text(value) != value:
                raise ValueError("Manifest row %s contains an unredacted %s" % (index, field))
            if value:
                parts = urlsplit(value)
                if parts.scheme.lower() not in ("http", "https") or not parts.hostname or parts.username is not None or parts.password is not None or parts.query or parts.fragment:
                    raise ValueError("Manifest row %s contains an unsafe %s" % (index, field))
        record_key = row.get("record_id") or ""
        target_key = filename_key(target)
        if record_identity in seen_record_keys or record_key in seen_record_ids or target_key in seen_targets:
            raise ValueError("Manifest row %s duplicates a record_key, record_id, or target_pdf" % index)
        seen_record_keys.add(record_identity)
        seen_record_ids.add(record_key)
        seen_targets.add(target_key)


class Workspace:
    def __init__(self, root: Path, config_path: Optional[Path] = None, allow_external_registry_roots: bool = False) -> None:
        self.root = root.resolve()
        ensure_directory(self.root)
        ensure_workspace_config(self.root)
        self.config = load_config(self.root, config_path)
        self.allow_external_registry_roots = bool(allow_external_registry_roots)
        self.manifest_path = self.root / "download_manifest.csv"
        self.summary_path = self.root / "download_summary.json"
        self.action_path = self.root / "browser_action_required.json"
        self.progress_path = self.root / "download_progress.json"
        self.rejected_path = self.root / "rejected_rows.csv"
        self.registry_path = self.root / "downloaded_pdf_registry.csv"
        self.event_path = self.root / "download_events.jsonl"
        self.pdf_dir = configured_path(self.root, self.config, "pdf_dir")
        self.debug_dir = configured_path(self.root, self.config, "debug_dir")
        ensure_directory(self.pdf_dir)
        ensure_directory(self.debug_dir)
        harden_private_path(resolve_within(self.root, "_private_runtime"))
        harden_private_path(self.debug_dir)

    def load_manifest(self) -> List[Dict[str, str]]:
        if not self.manifest_path.exists():
            return []
        with self.manifest_path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames or not set(LEGACY_MANIFEST_FIELDS).issubset(set(reader.fieldnames)):
                raise ValueError("Manifest is missing required columns")
            rows = []
            for raw in reader:
                row = dict(raw)
                row.setdefault("input_kind", "doi" if normalize_doi(row.get("doi")) else "pdf_url")
                row.setdefault("query", "")
                row.setdefault("direct_pdf_url", "")
                rows.append(row)
        if any(None in row for row in rows):
            raise ValueError("Manifest contains extra unnamed columns")
        validate_manifest_rows(rows)
        return rows

    def save_manifest(self, rows: Sequence[Mapping[str, Any]]) -> None:
        records = [{field: str(row.get(field, "") if row.get(field, "") is not None else "") for field in MANIFEST_FIELDS} for row in rows]
        validate_manifest_rows(records)
        atomic_write_csv(self.manifest_path, records, MANIFEST_FIELDS)

    def _migrate_local_target_pdf(self, previous: Mapping[str, str], new_target_pdf: str) -> bool:
        old_target_pdf = str(previous.get("target_pdf") or "")
        if not old_target_pdf or old_target_pdf == new_target_pdf:
            return old_target_pdf == new_target_pdf
        try:
            old_path = self.target_path({"target_pdf": old_target_pdf})
            new_path = self.target_path({"target_pdf": new_target_pdf})
        except ValueError:
            return False
        if new_path.exists():
            return True
        candidates: List[Path] = []
        resolved_pdf_path = str(previous.get("resolved_pdf_path") or "")
        if resolved_pdf_path:
            try:
                resolved = Path(resolved_pdf_path).expanduser().resolve()
                if resolved.parent == self.pdf_dir.resolve() and filename_key(resolved.name) == filename_key(old_target_pdf):
                    candidates.append(resolved)
            except OSError:
                pass
        candidates.append(old_path)
        seen = set()
        for candidate in candidates:
            key = filename_key(candidate)
            if key in seen:
                continue
            seen.add(key)
            if not candidate.exists():
                continue
            ensure_directory(new_path.parent)
            candidate.replace(new_path)
            return True
        return False

    def initialize_from_table(self, input_path: Path) -> Dict[str, Any]:
        raw_rows = read_input_rows(input_path)
        return self.initialize_from_rows(
            raw_rows,
            provenance={
                "input_name": redact_text(input_path.name),
                "input_sha256": sha256_file(input_path),
            },
        )

    def initialize_from_rows(
        self,
        raw_rows: Sequence[Mapping[str, Any]],
        provenance: Optional[Mapping[str, Any]] = None,
        extra_rejected: Optional[Sequence[Mapping[str, Any]]] = None,
        request_links: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        fresh, rejected = build_manifest_records(raw_rows)
        for item in extra_rejected or []:
            rejected.append(
                {
                    "source_row": str(item.get("source_row", "")),
                    "raw_doi": redact_text(
                        item.get(
                            "raw_doi",
                            item.get("value", item.get("query", item.get("Query", ""))),
                        )
                    ),
                    "reason": redact_text(item.get("reason", "intake_rejected")),
                }
            )
        existing = {row.get("record_key", ""): row for row in self.load_manifest() if row.get("record_key")}
        carry_fields = (
            "article_url",
            "pdf_url",
            "resolved_pdf_path",
            "pdf_sha256",
            "pdf_size",
            "status",
            "state_detail",
            "attempts_fast",
            "attempts_browser",
            "last_error",
        )
        for row in fresh:
            previous = existing.get(row["record_key"])
            if previous:
                for field in carry_fields:
                    if previous.get(field):
                        row[field] = previous[field]
                if previous.get("target_pdf"):
                    desired_target_pdf = str(row.get("target_pdf") or "")
                    previous_target_pdf = previous["target_pdf"]
                    previous_has_downloaded_file = bool(previous.get("resolved_pdf_path")) or previous.get("status") == "downloaded" or self.target_path({"target_pdf": previous_target_pdf}).exists()
                    if previous_target_pdf == desired_target_pdf:
                        row["target_pdf"] = previous_target_pdf
                    elif previous_has_downloaded_file and not self._migrate_local_target_pdf(previous, desired_target_pdf):
                        row["target_pdf"] = previous_target_pdf
                row["updated_at"] = utc_now()
        self.save_manifest(fresh)
        atomic_write_csv(self.rejected_path, rejected, ("source_row", "raw_doi", "reason"))
        provenance_path = self.root / "input_provenance.json"
        provenance_payload = sanitize_for_log(dict(provenance or {}))
        atomic_write_json(
            provenance_path,
            {
                "updated_at": utc_now(),
                **provenance_payload,
                "input_rows": len(raw_rows),
            },
        )
        request_links_path = self.root / "input_request_links.csv"
        links = []
        final_keys = {str(row.get("record_key", "")) for row in fresh if row.get("record_key")}
        duplicate_source_rows = {
            str(item.get("source_row", ""))
            for item in rejected
            if str(item.get("reason", "")) in ("duplicate_doi", "duplicate_pdf_url")
        }
        direct_targets = {
            str(row.get("direct_pdf_url", "")): str(row.get("record_key", ""))
            for row in fresh
            if row.get("direct_pdf_url") and row.get("record_key")
        }
        for index, item in enumerate(request_links or [], start=1):
            input_kind = item.get("input_kind", item.get("Input Kind", ""))
            query = item.get("query", item.get("Query", ""))
            match_method = item.get("match_method", "")
            if not match_method:
                match_method = "duplicate" if item.get("duplicate") else "resolved"
            record_key = str(item.get("record_key", ""))
            if str(item.get("source_row", "")) in duplicate_source_rows:
                match_method = "duplicate"
            if record_key not in final_keys:
                remapped_key = ""
                if str(input_kind).strip().lower() == "pdf_url":
                    canonical = safe_direct_pdf_url(query)
                    remapped_key = direct_targets.get(canonical, "") if canonical else ""
                if remapped_key:
                    record_key = remapped_key
                    match_method = "deduplicated_to_manifest_record"
                else:
                    record_key = ""
                    match_method = "unresolved_after_manifest_dedup"
            links.append(
                {
                    "request_id": str(item.get("request_id", "request_%06d" % index)),
                    "input_kind": str(input_kind),
                    "query": redact_text(query),
                    "record_key": record_key,
                    "match_method": str(match_method),
                }
            )
        atomic_write_csv(
            request_links_path,
            links,
            ("request_id", "input_kind", "query", "record_key", "match_method"),
        )
        self.reconcile()
        self.write_progress(
            "initialized",
            input_rows=len(raw_rows),
            accepted_rows=len(fresh),
            rejected_rows=len(rejected),
        )
        return {
            "input_rows": len(raw_rows),
            "accepted_rows": len(fresh),
            "rejected_rows": len(rejected),
            "provenance": str(provenance_path),
            "request_links": str(request_links_path),
        }

    def registry_roots(self) -> List[Path]:
        roots = [self.pdf_dir]
        configured_roots = list(self.config.get("paths", {}).get("registry_roots", []))
        if configured_roots and not self.allow_external_registry_roots:
            raise RuntimeError("External registry_roots require --authorize-external-registry-roots on this invocation")
        for raw in configured_roots:
            candidate = Path(str(raw)).expanduser()
            if is_unc_or_remote_path(candidate):
                raise ValueError("UNC and mapped/network registry roots are not allowed")
            if not candidate.is_absolute():
                candidate = self.root / candidate
            candidate = candidate.resolve()
            if is_unc_or_remote_path(candidate):
                raise ValueError("UNC and mapped/network registry roots are not allowed")
            roots.append(candidate)
        unique = []
        seen = set()
        for root in roots:
            key = filename_key(root)
            if key not in seen:
                seen.add(key)
                unique.append(root)
        return unique

    def scan_registry(self) -> List[Dict[str, str]]:
        min_bytes = int(self.config.get("download", {}).get("min_pdf_bytes", 1024))
        max_bytes = int(self.config.get("download", {}).get("max_pdf_bytes", 157286400))
        records = []
        for root in self.registry_roots():
            if not root.exists():
                continue
            for path in root.rglob("*.pdf"):
                if path.is_symlink():
                    continue
                if is_pdf_file(path, min_bytes=min_bytes, max_bytes=max_bytes):
                    records.append(
                        {
                            "basename": path.name,
                            "path": str(path.resolve()),
                            "root": str(root),
                            "size": str(path.stat().st_size),
                            "mtime": str(path.stat().st_mtime),
                            "sha256": sha256_file(path),
                        }
                    )
        records.sort(key=lambda row: (filename_key(row["basename"]), 0 if Path(row["root"]).resolve() == self.pdf_dir.resolve() else 1, filename_key(row["path"])))
        atomic_write_csv(self.registry_path, records, ("basename", "path", "root", "size", "mtime", "sha256"))
        return records

    def reconcile(self) -> Dict[str, Any]:
        rows = self.load_manifest()
        registry = self.scan_registry()
        by_name = {}
        for record in registry:
            by_name.setdefault(filename_key(record["basename"]), []).append(record)
        changed = 0
        for row in rows:
            matches = by_name.get(filename_key(row.get("target_pdf") or ""), [])
            hashes = {record.get("sha256", "") for record in matches if record.get("sha256")}
            expected_hash = row.get("pdf_sha256", "")
            matching_expected = [record for record in matches if expected_hash and record.get("sha256") == expected_hash]
            if matching_expected:
                matches = matching_expected
                hashes = {expected_hash}
            if len(hashes) > 1:
                row["status"] = "registry_ambiguous"
                row["state_detail"] = "same_target_name_multiple_hashes"
                row["resolved_pdf_path"] = ""
                row["pdf_size"] = ""
                row["updated_at"] = utc_now()
                changed += 1
            elif matches:
                record = matches[0]
                if expected_hash and expected_hash != record.get("sha256", ""):
                    row["status"] = "registry_ambiguous"
                    row["state_detail"] = "registry_hash_mismatch"
                    row["resolved_pdf_path"] = ""
                    row["updated_at"] = utc_now()
                    changed += 1
                    continue
                if row.get("status") != "downloaded" or row.get("resolved_pdf_path") != record["path"]:
                    row["status"] = "downloaded"
                    row["resolved_pdf_path"] = record["path"]
                    row["pdf_sha256"] = record.get("sha256", "")
                    row["pdf_size"] = record.get("size", "")
                    row["last_error"] = ""
                    row["updated_at"] = utc_now()
                    changed += 1
            elif row.get("status") == "downloaded":
                row["status"] = "pending"
                row["resolved_pdf_path"] = ""
                row["pdf_sha256"] = ""
                row["pdf_size"] = ""
                row["state_detail"] = "registry_missing_pdf"
                row["updated_at"] = utc_now()
                changed += 1
        self.save_manifest(rows)
        summary = self.write_summary(rows)
        self.write_action_required(rows)
        return {"changed_rows": changed, "registry_files": len(registry), "summary": summary}

    def write_summary(self, rows: Optional[Sequence[Mapping[str, str]]] = None) -> Dict[str, Any]:
        rows = list(rows if rows is not None else self.load_manifest())
        counts = Counter((row.get("status") or "pending") for row in rows)
        payload = {
            "updated_at": utc_now(),
            "total_rows": len(rows),
            "status_counts": dict(sorted(counts.items())),
            "downloaded_rows": counts.get("downloaded", 0),
            "remaining_rows": sum(1 for row in rows if (row.get("status") or "pending") not in TERMINAL_STATUSES),
        }
        atomic_write_json(self.summary_path, payload)
        return payload

    def write_action_required(self, rows: Optional[Sequence[Mapping[str, str]]] = None) -> Dict[str, Any]:
        rows = list(rows if rows is not None else self.load_manifest())
        events = []
        user_events = []
        pause_events = []
        for row in rows:
            status = row.get("status") or ""
            if status not in ACTION_STATUSES | PAUSE_STATUSES:
                continue
            event = {
                "record_id": row.get("record_id", ""),
                "doi": row.get("doi", ""),
                "publisher": row.get("publisher", "generic"),
                "status": status,
                "detail": row.get("state_detail", ""),
                "article_url": row.get("article_url", ""),
            }
            events.append(event)
            if status in PAUSE_STATUSES:
                pause_events.append(event)
            else:
                user_events.append(event)
        payload = {
            "updated_at": utc_now(),
            "requires_user": bool(user_events),
            "pause_required": bool(pause_events),
            "event_count": len(events),
            "user_event_count": len(user_events),
            "pause_event_count": len(pause_events),
            "events": events,
        }
        atomic_write_json(self.action_path, sanitize_for_log(payload))
        return payload

    def update_row(self, record_key: str, **updates: Any) -> Dict[str, str]:
        rows = self.load_manifest()
        target = None
        for row in rows:
            if row.get("record_key") == record_key or row.get("doi") == record_key:
                target = row
                break
        if target is None:
            raise KeyError(record_key)
        for key, value in updates.items():
            if key in MANIFEST_FIELDS:
                if key == "status" and str(value) not in VALID_STATUSES:
                    raise ValueError("Invalid manifest status: %s" % value)
                target[key] = redact_text(value) if key in ("last_error", "state_detail", "article_url", "pdf_url", "source_url") else str(value if value is not None else "")
        target["updated_at"] = utc_now()
        self.save_manifest(rows)
        self.write_summary(rows)
        self.write_action_required(rows)
        return target

    def write_progress(self, stage: str, current: Optional[Mapping[str, str]] = None, **extra: Any) -> None:
        payload = {"updated_at": utc_now(), "stage": stage, "current": dict(current or {})}
        payload.update(sanitize_for_log(extra))
        atomic_write_json(self.progress_path, sanitize_for_log(payload))

    def log_event(self, event: str, row: Optional[Mapping[str, str]] = None, **extra: Any) -> None:
        payload = {"time": utc_now(), "event": event}
        if row:
            payload.update(
                {
                    "record_id": row.get("record_id", ""),
                    "doi": row.get("doi", ""),
                    "publisher": row.get("publisher", "generic"),
                }
            )
        payload.update(extra)
        append_jsonl(self.event_path, payload)

    def selected_rows(self, statuses: Optional[Iterable[str]] = None, ids: Optional[Iterable[str]] = None) -> List[Dict[str, str]]:
        allowed = set(statuses or RUNNABLE_STATUSES)
        selected_ids = {value.strip() for value in (ids or []) if value.strip()}
        result = []
        for row in self.load_manifest():
            if row.get("status", "pending") not in allowed:
                continue
            if selected_ids and row.get("record_id") not in selected_ids and row.get("doi") not in selected_ids:
                continue
            result.append(row)
        return result

    def target_path(self, row: Mapping[str, str]) -> Path:
        name = str(row.get("target_pdf") or "")
        if not name or Path(name).name != name or Path(name).suffix.lower() != ".pdf":
            raise ValueError("Unsafe target_pdf in manifest")
        target = resolve_within(self.pdf_dir, name)
        if target.parent != self.pdf_dir.resolve():
            raise ValueError("Unsafe target_pdf parent")
        return target
