from __future__ import annotations

import csv
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence
from urllib.parse import unquote, urlsplit, urlunsplit


# DOI suffixes in older records can contain characters such as angle brackets.
# Stop at whitespace/quotes, then trim only clearly external punctuation below.
DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"']+", re.IGNORECASE)
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
PDF_PRINT_ARTIFACT_MARKERS = (
    b"/Producer (Skia/PDF",
    b"/Producer(Microsoft Print To PDF",
    b"/Producer (Microsoft Print To PDF",
)
PDF_MARKER_SCAN_BYTES = 64 * 1024


def configure_utf8_console() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError):
                pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp_slug() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def normalize_space(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def normalize_header(value: Any) -> str:
    text = normalize_space(value).lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text)


def normalize_doi(value: Any) -> str:
    text = normalize_space(value)
    if not text:
        return ""
    text = re.sub(r"^doi\s*:\s*", "", text, flags=re.IGNORECASE)
    if re.match(r"^https?://(?:dx\.)?doi\.org/", text, flags=re.IGNORECASE):
        parts = urlsplit(text)
        text = unquote(parts.path.lstrip("/"))
    match = DOI_RE.search(text)
    if not match:
        return ""
    doi = match.group(0).split("?", 1)[0].split("#", 1)[0].rstrip(".,\"").lower()
    pairs = (("(", ")"), ("[", "]"), ("{", "}"), ("<", ">"))
    changed = True
    while doi and changed:
        changed = False
        for opening, closing in pairs:
            if doi.endswith(closing) and doi.count(closing) > doi.count(opening):
                doi = doi[:-1].rstrip(".,")
                changed = True
    return doi


def is_unc_or_remote_path(path: Path) -> bool:
    """Reject UNC and mapped/network-drive paths for sensitive local data."""
    raw = str(path.expanduser())
    if raw.startswith(("\\\\", "//")):
        return True
    if os.name != "nt":
        return False
    try:
        import ctypes

        resolved = str(path.expanduser().resolve())
        drive, _ = os.path.splitdrive(resolved)
        if not drive:
            return False
        # DRIVE_REMOTE == 4. A trailing slash is required by GetDriveTypeW.
        return int(ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")) == 4
    except (AttributeError, OSError, ValueError):
        return False


def doi_slug(doi: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", normalize_doi(doi)).strip("_")


def safe_filename(value: Any, max_length: int = 120, fallback: str = "article") -> str:
    text = normalize_space(value)
    text = INVALID_FILENAME_CHARS.sub("_", text)
    text = re.sub(r"\s+", "_", text).strip(" ._")
    text = re.sub(r"_+", "_", text)
    if not text:
        text = fallback
    return text[:max_length].rstrip(" ._") or fallback


def filename_key(value: Any) -> str:
    """Use platform case semantics when matching filenames."""
    return os.path.normcase(str(value or ""))


def csv_safe_value(value: Any) -> Any:
    """Prevent spreadsheet formula execution when CSV state is opened manually."""
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def target_pdf_name(source_row: str, title: str = "", doi: str = "") -> str:
    prefix = safe_filename(source_row, 24, "row")
    middle = safe_filename(redact_text(title), max_length=96, fallback=doi_slug(doi) or "article")
    return "%s_%s.pdf" % (prefix, middle)


def redact_url(url: str) -> str:
    """Remove query strings and fragments so signed tokens never enter logs."""
    try:
        parts = urlsplit(str(url or ""))
        if parts.scheme.lower() not in ("http", "https"):
            return ""
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        netloc = host
        if parts.port:
            netloc += ":%d" % parts.port
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return ""


def redact_text(value: Any) -> str:
    text = str(value or "")
    text = re.sub(r"https?://[^\s'\"<>]+", lambda match: redact_url(match.group(0)), text, flags=re.IGNORECASE)
    text = re.sub(r"(?i)(authorization|cookie|token|password|secret)\s*[:=]\s*[^\s,;]+", r"\1=[REDACTED]", text)
    return text


def sanitize_for_log(value: Any, key: str = "") -> Any:
    lowered = key.lower()
    if any(token in lowered for token in ("cookie", "authorization", "password", "secret", "token")):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {str(k): sanitize_for_log(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_for_log(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def _has_disallowed_pdf_print_marker(*chunks: bytes) -> bool:
    sample = b"".join(chunks)
    return any(marker in sample for marker in PDF_PRINT_ARTIFACT_MARKERS)


def is_pdf_bytes(data: bytes, min_bytes: int = 1024, max_bytes: int = 0) -> bool:
    if len(data) < int(min_bytes) or (max_bytes and len(data) > int(max_bytes)):
        return False
    if not data[:32].lstrip().startswith(b"%PDF") or b"%%EOF" not in data[-4096:]:
        return False
    scan = int(PDF_MARKER_SCAN_BYTES)
    return not _has_disallowed_pdf_print_marker(data[:scan], data[-scan:])


def is_pdf_file(path: Path, min_bytes: int = 1024, max_bytes: int = 0) -> bool:
    try:
        size = path.stat().st_size if path.is_file() else 0
        if size < int(min_bytes) or (max_bytes and size > int(max_bytes)):
            return False
        with path.open("rb") as handle:
            head = handle.read(32)
            handle.seek(0)
            marker_head = handle.read(PDF_MARKER_SCAN_BYTES)
            marker_tail_offset = max(0, size - PDF_MARKER_SCAN_BYTES)
            handle.seek(marker_tail_offset)
            marker_tail = handle.read()
            handle.seek(max(0, size - 4096))
            tail = handle.read()
            return (
                head.lstrip().startswith(b"%PDF")
                and b"%%EOF" in tail
                and not _has_disallowed_pdf_print_marker(marker_head, marker_tail)
            )
    except OSError:
        return False


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_directory(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def harden_private_path(path: Path, recursive: bool = False) -> None:
    """Best-effort POSIX permissions for browser/session material."""
    if os.name == "nt" or path.is_symlink() or not path.exists():
        return
    try:
        path.chmod(0o700 if path.is_dir() else 0o600)
    except OSError:
        pass
    if recursive and path.is_dir():
        for child in path.rglob("*"):
            if child.is_symlink():
                continue
            try:
                child.chmod(0o700 if child.is_dir() else 0o600)
            except OSError:
                pass


def atomic_write_bytes(path: Path, data: bytes) -> None:
    ensure_directory(path.parent)
    fd, temp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp_name, str(path))
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def atomic_write_csv(path: Path, rows: Sequence[Mapping[str, Any]], fieldnames: Sequence[str]) -> None:
    ensure_directory(path.parent)
    fd, temp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".csv", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(fieldnames), extrasaction="ignore")
            writer.writeheader()
            writer.writerows({key: csv_safe_value(value) for key, value in row.items()} for row in rows)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp_name, str(path))
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _replace_with_retry(source: str, target: str) -> None:
    delays = (0.05, 0.1, 0.2, 0.4, 0.8, 1.0)
    for attempt in range(len(delays) + 1):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            transient_windows_lock = os.name == "nt" and getattr(exc, "winerror", None) in (5, 32)
            if not isinstance(exc, PermissionError) and not transient_windows_lock:
                raise
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    ensure_directory(path.parent)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(sanitize_for_log(dict(payload)), ensure_ascii=False, sort_keys=True) + "\n")


def resolve_within(root: Path, relative: str) -> Path:
    root_resolved = root.resolve()
    candidate = (root_resolved / relative).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError("Path escapes workspace: %s" % relative) from exc
    return candidate


def unique_preserve(items: Iterable[str]) -> List[str]:
    seen = set()
    result = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            result.append(item)
    return result
