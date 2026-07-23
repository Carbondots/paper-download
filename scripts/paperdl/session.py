from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from typing import Dict, Iterable, List, Tuple

from .util import atomic_write_json, atomic_write_text, ensure_directory, harden_private_path, is_unc_or_remote_path, resolve_within, timestamp_slug, utc_now
from .workspace import Workspace


PROFILE_ITEMS = (
    "Network/Cookies",
    "Cookies",
    "Preferences",
    "Secure Preferences",
    "Local Storage",
    "Session Storage",
    "IndexedDB",
)
MAX_PROFILE_SEED_FILES = 200000
MAX_PROFILE_SEED_BYTES = 2 * 1024 * 1024 * 1024


def _copy_item(source: Path, target: Path, max_files: int, max_bytes: int) -> Tuple[int, int]:
    if source.is_symlink():
        raise ValueError("Symlinks are not allowed in cloned browser profile items")
    if source.is_dir():
        file_count = 0
        total = 0
        for path in source.rglob("*"):
            if path.is_symlink():
                raise ValueError("Symlinks are not allowed in cloned browser profile trees")
            if path.is_file():
                file_count += 1
                total += path.stat().st_size
                if file_count > max_files or total > max_bytes:
                    raise ValueError("Selected browser profile state exceeds the clone safety limit")
        shutil.copytree(str(source), str(target), dirs_exist_ok=True)
        return file_count, total
    size = source.stat().st_size
    if max_files < 1 or size > max_bytes:
        raise ValueError("Selected browser profile state exceeds the clone safety limit")
    ensure_directory(target.parent)
    shutil.copy2(str(source), str(target))
    return 1, size


def clone_local_profile(
    workspace: Workspace,
    source_user_data: Path,
    source_profile: str,
    authorize: bool,
    source_browser_closed: bool,
) -> Dict[str, object]:
    if not workspace.config.get("policy", {}).get("allow_profile_seed", False):
        raise RuntimeError("Set policy.allow_profile_seed=true for this workspace before local profile cloning")
    if not authorize:
        raise RuntimeError("Local profile cloning requires --authorize-local-session-clone on every run")
    if not source_browser_closed:
        raise RuntimeError("Confirm the source browser is closed with --source-browser-closed; the tool will not kill it")
    if is_unc_or_remote_path(source_user_data):
        raise ValueError("Network/UNC browser profiles are not supported")
    source_user_data = source_user_data.expanduser().resolve()
    if is_unc_or_remote_path(source_user_data):
        raise ValueError("Mapped/network browser profiles are not supported")
    profile_name = Path(source_profile).name
    if not profile_name or profile_name in (".", "..") or profile_name != source_profile:
        raise ValueError("source_profile must be one local profile directory name")
    source_dir = source_user_data / profile_name
    if not source_dir.is_dir() or not (source_user_data / "Local State").is_file():
        raise FileNotFoundError("Chromium user-data directory or profile was not found")
    active_lock_names = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile")
    active_locks = [
        str(path.name)
        for base in (source_user_data, source_dir)
        for name in active_lock_names
        for path in (base / name,)
        if path.exists() or path.is_symlink()
    ]
    if active_locks:
        raise RuntimeError("Source browser still has active profile lock evidence: %s" % ",".join(sorted(set(active_locks))))
    profile_relative = str(workspace.config.get("browser", {}).get("profile_dir", "_private_runtime/browser_profile"))
    if Path(profile_relative).is_absolute():
        raise ValueError("browser.profile_dir must be relative to the workspace")
    target_root = resolve_within(workspace.root, profile_relative)
    private_root = resolve_within(workspace.root, "_private_runtime")
    try:
        target_root.relative_to(private_root)
    except ValueError as exc:
        raise ValueError("browser.profile_dir must stay under workspace/_private_runtime") from exc
    marker = target_root / ".paper-download-profile"
    if target_root.exists() and any(target_root.iterdir()) and not marker.exists():
        raise RuntimeError("Refusing to replace a non-empty unmarked browser profile")
    staging = private_root / ("profile_clone_staging_%s_%s_%s" % (timestamp_slug(), os.getpid(), uuid.uuid4().hex[:8]))
    ensure_directory(staging)
    atomic_write_text(staging / ".paper-download-profile", "managed by paper-download\n")
    copied: List[Dict[str, object]] = []
    copied_files = 0
    copied_bytes = 0
    backup = None
    try:
        count, total = _copy_item(
            source_user_data / "Local State",
            staging / "Local State",
            MAX_PROFILE_SEED_FILES - copied_files,
            MAX_PROFILE_SEED_BYTES - copied_bytes,
        )
        copied_files += count
        copied_bytes += total
        copied.append({"item": "Local State", "files": count, "bytes": total})
        for relative in PROFILE_ITEMS:
            source = source_dir / relative
            if not source.exists():
                continue
            target = staging / "Default" / relative
            count, total = _copy_item(
                source,
                target,
                MAX_PROFILE_SEED_FILES - copied_files,
                MAX_PROFILE_SEED_BYTES - copied_bytes,
            )
            copied_files += count
            copied_bytes += total
            copied.append({"item": relative, "files": count, "bytes": total})
        if target_root.exists() and any(target_root.iterdir()):
            backup = target_root.with_name("%s_backup_%s_%s_%s" % (target_root.name, timestamp_slug(), os.getpid(), uuid.uuid4().hex[:8]))
            os.replace(str(target_root), str(backup))
        elif target_root.exists():
            target_root.rmdir()
        os.replace(str(staging), str(target_root))
    except Exception:
        if staging.exists():
            shutil.rmtree(str(staging), ignore_errors=True)
        if backup is not None and backup.exists():
            if target_root.exists() and (target_root / ".paper-download-profile").exists():
                shutil.rmtree(str(target_root), ignore_errors=True)
            if not target_root.exists():
                os.replace(str(backup), str(target_root))
        raise
    if backup is not None and backup.exists() and (backup / ".paper-download-profile").exists():
        shutil.rmtree(str(backup), ignore_errors=True)
    harden_private_path(target_root, recursive=True)
    payload = {
        "schema_version": 1,
        "updated_at": utc_now(),
        "mode": "same_user_local_encrypted_profile_clone",
        "source_profile_alias": profile_name,
        "copied_items": copied,
        "warning": "The copied encrypted session is local to the same OS user and is not portable across machines.",
    }
    atomic_write_json(workspace.root / "session_seed_audit.json", payload)
    return payload
