from __future__ import annotations

import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

from .util import atomic_write_json, ensure_directory, filename_key, is_pdf_file, redact_text, sha256_file, timestamp_slug, utc_now
from .workspace import Workspace


def build_reconcile_plan(workspace: Workspace) -> Dict[str, Any]:
    min_bytes = int(workspace.config.get("download", {}).get("min_pdf_bytes", 1024))
    max_bytes = int(workspace.config.get("download", {}).get("max_pdf_bytes", 157286400))
    invalid: List[Dict[str, str]] = []
    valid: List[Dict[str, str]] = []
    for path in workspace.pdf_dir.glob("*.pdf"):
        recorded_path = str(path.absolute())
        if path.is_symlink():
            invalid.append({"path": recorded_path, "reason": "symlink_pdf_not_allowed"})
        elif is_pdf_file(path, min_bytes, max_bytes):
            valid.append({"path": recorded_path, "sha256": sha256_file(path), "basename": path.name})
        else:
            invalid.append({"path": recorded_path, "reason": "invalid_pdf_magic_or_size"})
    by_hash = defaultdict(list)
    for item in valid:
        by_hash[item["sha256"]].append(item)
    duplicates = []
    manifest_targets = {filename_key(row.get("target_pdf", "")) for row in workspace.load_manifest()}
    for digest, items in sorted(by_hash.items()):
        if len(items) < 2:
            continue
        referenced = [item for item in items if filename_key(item["basename"]) in manifest_targets]
        if len(referenced) >= 2:
            # Identical bytes may legitimately satisfy two distinct manifest
            # records. Never quarantine an officially referenced target.
            continue
        ordered = sorted(items, key=lambda item: (filename_key(item["basename"]) not in manifest_targets, filename_key(item["basename"])))
        keep = ordered[0]
        for duplicate in ordered[1:]:
            duplicates.append({"path": duplicate["path"], "sha256": digest, "keep": keep["path"], "reason": "duplicate_sha256"})
    return {
        "schema_version": 1,
        "created_at": utc_now(),
        "mode": "dry_run",
        "invalid": invalid,
        "duplicates": duplicates,
        "action": "quarantine_only",
    }


def reconcile_files(workspace: Workspace, apply: bool = False) -> Dict[str, Any]:
    plan = build_reconcile_plan(workspace)
    stamp = timestamp_slug()
    plan_path = workspace.root / ("reconcile_plan_%s.json" % stamp)
    moved = []
    atomic_write_json(plan_path, plan)
    if apply:
        quarantine = ensure_directory(workspace.root / "quarantine" / ("reconcile_" + stamp))
        try:
            for item in list(plan["invalid"]) + list(plan["duplicates"]):
                source = Path(item["path"])
                if (not source.is_file() and not source.is_symlink()) or source.parent.resolve() != workspace.pdf_dir.resolve():
                    continue
                target = quarantine / source.name
                counter = 1
                while target.exists():
                    target = quarantine / (source.stem + "_%d" % counter + source.suffix)
                    counter += 1
                shutil.move(str(source), str(target))
                moved.append({"source": str(source), "target": str(target), "reason": item["reason"]})
        except Exception as exc:
            rollback_errors = []
            for record in reversed(moved):
                source = Path(record["source"])
                target = Path(record["target"])
                try:
                    if (target.exists() or target.is_symlink()) and not (source.exists() or source.is_symlink()):
                        shutil.move(str(target), str(source))
                except Exception as rollback_exc:
                    rollback_errors.append(type(rollback_exc).__name__)
            plan["mode"] = "apply_failed_rolled_back" if not rollback_errors else "apply_failed_rollback_incomplete"
            plan["moved_before_failure"] = moved
            plan["rollback_errors"] = rollback_errors
            plan["error"] = redact_text("%s:%s" % (type(exc).__name__, exc))
            atomic_write_json(plan_path, plan)
            raise RuntimeError("Reconcile apply failed; inspect %s" % plan_path) from exc
        plan["mode"] = "applied"
        plan["moved"] = moved
        workspace.reconcile()
        reasons_by_name = {filename_key(Path(record["source"]).name): record["reason"] for record in moved}
        for row in workspace.load_manifest():
            reason = reasons_by_name.get(filename_key(row.get("target_pdf") or ""))
            if reason:
                workspace.update_row(
                    row["record_key"],
                    status="pending",
                    state_detail=reason + "_quarantined",
                    resolved_pdf_path="",
                    pdf_size="",
                    last_error="",
                )
    atomic_write_json(plan_path, plan)
    plan["plan_path"] = str(plan_path)
    return plan
