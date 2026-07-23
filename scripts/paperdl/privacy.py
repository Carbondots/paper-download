from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .util import atomic_write_json, ensure_directory, resolve_within, timestamp_slug, utc_now
from .workspace import Workspace


def _tree_stats(root: Path) -> Dict[str, int]:
    files = 0
    total = 0
    if root.exists():
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                files += 1
                try:
                    total += path.stat().st_size
                except OSError:
                    pass
    return {"files": files, "bytes": total}


def cleanup_private_data(
    workspace: Workspace,
    remove_artifacts: bool,
    remove_profile: bool,
    apply: bool = False,
    confirm: bool = False,
) -> Dict[str, Any]:
    if not remove_artifacts and not remove_profile:
        raise ValueError("Select --artifacts and/or --profile")
    if apply and not confirm:
        raise RuntimeError("Applying private-data cleanup requires --confirm-delete-private-data")
    profile_relative = str(workspace.config.get("browser", {}).get("profile_dir", "_private_runtime/browser_profile"))
    profile = resolve_within(workspace.root, profile_relative)
    marker = profile / ".paper-download-profile"
    if remove_profile and profile.exists() and any(profile.iterdir()) and not marker.exists():
        raise RuntimeError("Refusing to remove a non-empty unmarked browser profile")
    selected: List[Tuple[str, Path]] = []
    unmanaged_remnants = 0
    if remove_artifacts:
        selected.append(("artifacts", workspace.debug_dir))
    if remove_profile:
        selected.append(("browser_profile", profile))
        private_root = resolve_within(workspace.root, "_private_runtime")
        remnants = list(private_root.glob(profile.name + "_backup_*")) + list(private_root.glob("profile_clone_staging_*"))
        for index, remnant in enumerate(remnants, start=1):
            if (remnant / ".paper-download-profile").is_file():
                selected.append(("managed_profile_remnant_%s" % index, remnant))
            elif remnant.exists():
                unmanaged_remnants += 1
    payload: Dict[str, Any] = {
        "schema_version": 1,
        "created_at": utc_now(),
        "mode": "dry_run",
        "selected": {name: _tree_stats(path) for name, path in selected},
        "unmanaged_remnants_skipped": unmanaged_remnants,
    }
    report_path = workspace.root / ("private_cleanup_%s.json" % timestamp_slug())
    atomic_write_json(report_path, payload)
    if apply:
        for name, path in selected:
            if path.exists():
                shutil.rmtree(str(path))
            if name == "artifacts":
                ensure_directory(path)
        payload["mode"] = "applied"
        payload["completed_at"] = utc_now()
        atomic_write_json(report_path, payload)
    payload["report"] = str(report_path)
    return payload
