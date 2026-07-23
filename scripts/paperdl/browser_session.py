from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Set, Tuple
from urllib.parse import quote, urlparse

from .util import (
    atomic_write_json,
    harden_private_path,
    is_unc_or_remote_path,
    read_json,
    resolve_within,
    utc_now,
)


LOCK_NAMES = ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile")
FORBIDDEN_CDP_SWITCHES = {"--enable-automation", "--test-type", "--disable-infobars"}
ALLOWED_CDP_SWITCHES = {
    "--remote-debugging-address",
    "--remote-debugging-port",
    "--user-data-dir",
    "--profile-directory",
    "--no-first-run",
    "--no-default-browser-check",
}
LIVE_EDGE_SESSION_SCHEMA = 2
LIVE_EDGE_SESSION_MODE = "paper_download_live_edge_cdp_login"
LIVE_EDGE_SESSION_RELATIVE = "_private_runtime/edge_login_session.json"
SESSION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
FINGERPRINT_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def validate_profile_name(profile: str) -> str:
    """Return a safe, single Edge profile-directory name."""
    if not isinstance(profile, str):
        raise TypeError("profile must be a string")
    if not profile or profile != profile.strip():
        raise ValueError("profile must be a non-empty name without surrounding whitespace")
    if profile in (".", "..") or any(character in profile for character in ('/', '\\')):
        raise ValueError("profile must be one local directory name")
    if any(ord(character) < 32 for character in profile) or any(
        character in profile for character in '<>:"|?*'
    ):
        raise ValueError("profile contains characters that are invalid in a Windows directory name")
    if Path(profile).is_absolute():
        raise ValueError("profile must not be an absolute path")
    return profile


def source_user_data_fingerprint(user_data: Path, profile: str) -> str:
    """Validate a local Edge root/profile and return a non-reversible path binding."""
    profile_name = validate_profile_name(profile)
    source_root = Path(user_data).expanduser()
    if is_unc_or_remote_path(source_root):
        raise ValueError("Source browser data must be on a local drive")
    try:
        source_root = source_root.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Source browser data path could not be resolved") from exc
    if is_unc_or_remote_path(source_root):
        raise ValueError("Source browser data must be on a local drive")
    profile_root = (source_root / profile_name).resolve()
    try:
        profile_root.relative_to(source_root)
    except ValueError as exc:
        raise ValueError("Source Edge profile must stay under its user-data root") from exc
    if not (source_root / "Local State").is_file() or not profile_root.is_dir():
        raise FileNotFoundError("Source Edge Local State or profile directory was not found")
    normalized = str(source_root).casefold() if os.name == "nt" else str(source_root)
    return hashlib.sha256(normalized.encode("utf-8", "surrogatepass")).hexdigest()


def assert_source_browser_closed(
    user_data: Path, profile: str, confirmed: bool
) -> Tuple[Path, Path]:
    """Validate a closed, local Edge profile without stopping any process."""
    if confirmed is not True:
        raise RuntimeError("Source browser closure requires explicit confirmation")
    profile_name = validate_profile_name(profile)
    source_user_data_fingerprint(user_data, profile_name)
    source_root = Path(user_data).expanduser().resolve()
    profile_root = (source_root / profile_name).resolve()
    cookie_candidates = (profile_root / "Network" / "Cookies", profile_root / "Cookies")
    if not any(candidate.is_file() for candidate in cookie_candidates):
        raise FileNotFoundError("Source Edge profile Cookies database was not found")

    active_locks = sorted(
        {
            lock_name
            for base in (source_root, profile_root)
            for lock_name in LOCK_NAMES
            for lock_path in (base / lock_name,)
            if lock_path.exists() or lock_path.is_symlink()
        }
    )
    if active_locks:
        raise RuntimeError(
            "Source browser still has active profile lock evidence: %s"
            % ",".join(active_locks)
        )
    return source_root, profile_root


def _workspace_root(workspace: Any) -> Path:
    if isinstance(workspace, (str, os.PathLike)):
        root = workspace
    else:
        root = getattr(workspace, "root", None)
        if root is None:
            raise ValueError("workspace must provide a valid local root path")
    try:
        return Path(root).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("workspace must provide a valid local root path") from exc


def _workspace_config(workspace: Any) -> Mapping[str, Any]:
    value = getattr(workspace, "config", {})
    return value if isinstance(value, Mapping) else {}


def managed_edge_user_data(workspace: Any) -> Path:
    """Return the workspace-owned persistent Edge login profile root."""
    root = _workspace_root(workspace)
    browser_config = _workspace_config(workspace).get("browser", {})
    if not isinstance(browser_config, Mapping):
        browser_config = {}
    relative = str(browser_config.get("profile_dir", "_private_runtime/browser_profile"))
    if Path(relative).is_absolute():
        raise ValueError("browser.profile_dir must be relative to the workspace")
    target = resolve_within(root, relative)
    private_root = resolve_within(root, "_private_runtime")
    try:
        target.relative_to(private_root)
    except ValueError as exc:
        raise ValueError("The live Edge profile must stay under workspace/_private_runtime") from exc
    return target


def live_edge_session_path(workspace: Any) -> Path:
    return resolve_within(_workspace_root(workspace), LIVE_EDGE_SESSION_RELATIVE)


def _default_edge_user_data() -> Optional[Path]:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return None
    try:
        return (Path(local_app_data) / "Microsoft" / "Edge" / "User Data").resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _validate_live_edge_root(workspace: Any, user_data: Path) -> Path:
    root = Path(user_data).expanduser()
    if is_unc_or_remote_path(root):
        raise ValueError("Live Edge user data must be on a local drive")
    try:
        root = root.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("Live Edge user-data path could not be resolved") from exc
    if is_unc_or_remote_path(root):
        raise ValueError("Live Edge user data must be on a local drive")
    private_root = resolve_within(_workspace_root(workspace), "_private_runtime")
    try:
        root.relative_to(private_root)
    except ValueError as exc:
        raise ValueError("Live Edge CDP requires a workspace-owned profile under _private_runtime") from exc
    default_root = _default_edge_user_data()
    if default_root is not None and root == default_root:
        raise ValueError("Edge 136+ does not expose CDP for the default Edge user-data directory")
    return root


def _profile_locks(user_data: Path, profile: str) -> Set[str]:
    profile_root = user_data / validate_profile_name(profile)
    return {
        lock_name
        for base in (user_data, profile_root)
        for lock_name in LOCK_NAMES
        for path in (base / lock_name,)
        if path.exists() or path.is_symlink()
    }


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def validate_loopback_cdp_endpoint(endpoint: str) -> str:
    try:
        parsed = urlparse(str(endpoint or ""))
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("The live Edge CDP endpoint is invalid") from exc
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
        raise RuntimeError("Live Edge accepts only a bare loopback HTTP CDP endpoint")
    return "http://127.0.0.1:%d" % int(port)


def _cdp_version(endpoint: str, timeout: float = 2.0) -> Mapping[str, Any]:
    endpoint = validate_loopback_cdp_endpoint(endpoint)
    try:
        with urllib.request.urlopen(endpoint + "/json/version", timeout=timeout) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise RuntimeError("The live Edge CDP version payload is too large")
        payload = json.loads(raw.decode("utf-8"))
    except RuntimeError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError("The live Edge CDP endpoint could not be read") from exc
    if not isinstance(payload, Mapping):
        raise RuntimeError("The live Edge CDP endpoint returned an invalid version payload")
    websocket = str(payload.get("webSocketDebuggerUrl", ""))
    try:
        ws = urlparse(websocket)
        endpoint_parts = urlparse(endpoint)
        ws_port = ws.port
    except ValueError as exc:
        raise RuntimeError("The live Edge CDP endpoint returned an invalid browser websocket") from exc
    if (
        ws.scheme.lower() != "ws"
        or ws.hostname != "127.0.0.1"
        or ws_port != endpoint_parts.port
        or ws.username is not None
        or ws.password is not None
        or not ws.path.startswith("/devtools/browser/")
        or ws.params
        or ws.query
        or ws.fragment
    ):
        raise RuntimeError("The live Edge CDP endpoint did not return a browser websocket")
    return payload


def _wait_cdp_endpoint(port: int, timeout_seconds: int = 30) -> str:
    endpoint = "http://127.0.0.1:%d" % int(port)
    deadline = time.monotonic() + max(1, int(timeout_seconds))
    while time.monotonic() < deadline:
        try:
            _cdp_version(endpoint)
            return endpoint
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("The system Edge login browser did not expose its loopback CDP endpoint")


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


def process_creation_marker(pid: int) -> int:
    """Return the Windows process creation FILETIME to prevent PID-reuse attachment."""
    if not _pid_is_running(pid):
        raise RuntimeError("The live Edge process is not running")
    if os.name != "nt":
        return 0
    try:
        import ctypes

        class FILETIME(ctypes.Structure):
            _fields_ = (("low", ctypes.c_ulong), ("high", ctypes.c_ulong))

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            raise RuntimeError("The live Edge process could not be inspected")
        try:
            created = FILETIME()
            exited = FILETIME()
            kernel = FILETIME()
            user = FILETIME()
            if not kernel32.GetProcessTimes(
                handle,
                ctypes.byref(created),
                ctypes.byref(exited),
                ctypes.byref(kernel),
                ctypes.byref(user),
            ):
                raise RuntimeError("The live Edge process creation time could not be read")
            return (int(created.high) << 32) | int(created.low)
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError, ValueError) as exc:
        raise RuntimeError("The live Edge process could not be inspected") from exc


def _open_cdp_tab(endpoint: str, url: str) -> Mapping[str, Any]:
    parsed = urlparse(str(url or ""))
    if parsed.scheme.lower() != "https" or parsed.hostname != "doi.org" or parsed.query or parsed.fragment:
        raise ValueError("Live Edge login tabs must use query-free https://doi.org URLs")
    request = urllib.request.Request(
        validate_loopback_cdp_endpoint(endpoint) + "/json/new?" + quote(url, safe=""),
        method="PUT",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise RuntimeError("The live Edge CDP target response is too large")
        payload = json.loads(raw.decode("utf-8"))
    except RuntimeError:
        raise
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError("The live Edge CDP endpoint could not create a login tab") from exc
    if not isinstance(payload, Mapping) or not payload.get("id"):
        raise RuntimeError("The live Edge CDP endpoint did not create a login tab")
    return payload


def validate_live_edge_session(workspace: Any, require_confirmed: bool = False) -> Dict[str, Any]:
    path = live_edge_session_path(workspace)
    try:
        payload = read_json(path, {})
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError("The recorded live Edge login session could not be read") from exc
    if not isinstance(payload, Mapping) or payload.get("schema_version") != LIVE_EDGE_SESSION_SCHEMA:
        raise RuntimeError("No supported live Edge login session is recorded; run login-open")
    if payload.get("mode") != LIVE_EDGE_SESSION_MODE:
        raise RuntimeError("The recorded Edge login session mode is invalid")
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
        raise RuntimeError("The recorded Edge login session ID is invalid")
    state = payload.get("state")
    if state not in ("awaiting_login", "login_confirmed"):
        raise RuntimeError("The recorded Edge login session state is invalid")
    if require_confirmed and state != "login_confirmed":
        raise RuntimeError("The live Edge login session has not been confirmed by the user")
    endpoint = validate_loopback_cdp_endpoint(str(payload.get("cdp_endpoint", "")))
    pid = payload.get("browser_pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or not _pid_is_running(pid):
        raise RuntimeError("The recorded live Edge process is no longer running")
    marker = payload.get("process_creation_marker")
    if isinstance(marker, bool) or not isinstance(marker, int) or marker != process_creation_marker(pid):
        raise RuntimeError("The recorded live Edge PID no longer identifies the original process")
    relative = str(payload.get("user_data_relative", ""))
    if not relative or Path(relative).is_absolute():
        raise RuntimeError("The recorded live Edge profile path is invalid")
    try:
        user_data = _validate_live_edge_root(
            workspace,
            resolve_within(_workspace_root(workspace), relative),
        )
        profile = validate_profile_name(str(payload.get("profile_alias", "")))
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError("The recorded live Edge profile binding is invalid") from exc
    fingerprint = payload.get("user_data_fingerprint")
    if not isinstance(fingerprint, str) or not FINGERPRINT_PATTERN.fullmatch(fingerprint):
        raise RuntimeError("The recorded live Edge profile fingerprint is invalid")
    try:
        current_fingerprint = source_user_data_fingerprint(user_data, profile)
    except (OSError, TypeError, ValueError) as exc:
        raise RuntimeError("The recorded live Edge profile could not be inspected") from exc
    if current_fingerprint != fingerprint:
        raise RuntimeError("The live Edge profile no longer matches the recorded session")
    version = _cdp_version(endpoint)
    browser_name = str(version.get("Browser", ""))
    if not browser_name.lower().startswith("edg/"):
        raise RuntimeError("The recorded login endpoint is not Microsoft Edge")
    recorded_browser = str(payload.get("browser_version", ""))
    if recorded_browser and recorded_browser != browser_name:
        raise RuntimeError("The recorded Edge browser version no longer matches the live endpoint")
    result = dict(payload)
    result["cdp_endpoint"] = endpoint
    result["user_data_root"] = str(user_data)
    return result


def open_live_edge_session(
    workspace: Any,
    executable: Any,
    urls: Iterable[str],
    user_data: Optional[Path] = None,
    profile: str = "Default",
    popen_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Launch or reuse one workspace-owned system Edge CDP login session."""
    profile_name = validate_profile_name(profile)
    root = _validate_live_edge_root(workspace, user_data or managed_edge_user_data(workspace))
    path = live_edge_session_path(workspace)
    try:
        existing = read_json(path, {})
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError(
            "The recorded Edge login session is unreadable; inspect it before starting another browser"
        ) from exc
    if isinstance(existing, Mapping) and existing:
        try:
            live = validate_live_edge_session(workspace, require_confirmed=False)
        except RuntimeError:
            pid = existing.get("browser_pid")
            if isinstance(pid, int) and not isinstance(pid, bool) and _pid_is_running(pid):
                raise RuntimeError("A recorded Edge login process is alive but its CDP ownership cannot be validated")
        else:
            if Path(str(live["user_data_root"])).resolve() != root:
                raise RuntimeError("The requested Edge user-data root differs from the recorded live session")
            if str(live.get("profile_alias", "")).casefold() != profile_name.casefold():
                raise RuntimeError("The requested Edge profile differs from the recorded live session")
            targets = [_open_cdp_tab(live["cdp_endpoint"], url) for url in urls]
            return {**live, "reused": True, "opened_target_ids": [str(item["id"]) for item in targets]}

    locks = _profile_locks(root, profile_name)
    if locks:
        raise RuntimeError(
            "The workspace Edge login profile is already open without the recorded CDP session: %s"
            % ",".join(sorted(locks))
        )
    root.mkdir(parents=True, exist_ok=True)
    (root / profile_name).mkdir(parents=True, exist_ok=True)
    harden_private_path(root, recursive=True)
    port = _free_loopback_port()
    process = launch_cdp_browser(
        executable,
        root,
        port,
        profile=profile_name,
        popen_factory=popen_factory,
    )
    endpoint = _wait_cdp_endpoint(port)
    pid = getattr(process, "pid", None)
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise RuntimeError("The system Edge login browser did not return a valid process ID")
    marker = process_creation_marker(pid)
    fingerprint = source_user_data_fingerprint(root, profile_name)
    version = _cdp_version(endpoint)
    browser_name = str(version.get("Browser", ""))
    if not browser_name.lower().startswith("edg/"):
        raise RuntimeError("The launched login browser is not Microsoft Edge")
    workspace_root = _workspace_root(workspace)
    payload = {
        "schema_version": LIVE_EDGE_SESSION_SCHEMA,
        "mode": LIVE_EDGE_SESSION_MODE,
        "session_id": uuid.uuid4().hex,
        "state": "awaiting_login",
        "user_data_relative": root.relative_to(workspace_root).as_posix(),
        "user_data_fingerprint": fingerprint,
        "profile_alias": profile_name,
        "cdp_endpoint": endpoint,
        "browser_pid": pid,
        "process_creation_marker": marker,
        "browser_version": browser_name,
        "created_at": utc_now(),
        "secrets_recorded": False,
    }
    atomic_write_json(path, payload)
    harden_private_path(path, recursive=False)
    targets = [_open_cdp_tab(endpoint, url) for url in urls]
    return {**payload, "reused": False, "opened_target_ids": [str(item["id"]) for item in targets], "user_data_root": str(root)}


def confirm_live_edge_session(
    workspace: Any,
    expected_session: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    payload = validate_live_edge_session(workspace, require_confirmed=False)
    if expected_session is not None:
        for field in (
            "session_id",
            "browser_pid",
            "process_creation_marker",
            "profile_alias",
            "user_data_fingerprint",
            "cdp_endpoint",
        ):
            if payload.get(field) != expected_session.get(field):
                raise RuntimeError(
                    "The live Edge session changed before login confirmation: %s" % field
                )
    stored = {key: value for key, value in payload.items() if key != "user_data_root"}
    stored["state"] = "login_confirmed"
    stored["confirmed_at"] = utc_now()
    atomic_write_json(live_edge_session_path(workspace), stored)
    harden_private_path(live_edge_session_path(workspace), recursive=False)
    return validate_live_edge_session(workspace, require_confirmed=True)


def _publisher_set(values: Optional[Iterable[str]], field: str) -> Set[str]:
    if values is None:
        return set()
    if isinstance(values, (str, bytes)):
        raise TypeError("%s must be an iterable of publisher names" % field)
    result: Set[str] = set()
    for value in values:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("%s contains an invalid publisher name" % field)
        result.add(value.strip().lower())
    return result


def validate_login_confirmation(
    workspace: Any,
    publishers: Optional[Iterable[str]],
    profile: str,
    source_user_data: Optional[Path] = None,
    live_session: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Validate that this batch is covered by the recorded user login."""
    profile_name = validate_profile_name(profile)
    confirmation_path = _workspace_root(workspace) / "login_confirmation.json"
    try:
        payload = read_json(confirmation_path, {})
    except (OSError, ValueError) as exc:
        raise RuntimeError("Login confirmation could not be read") from exc
    if not isinstance(payload, Mapping) or not payload:
        raise RuntimeError("Run login-confirm after the user replies 已登录")
    schema_version = payload.get("schema_version")
    if type(schema_version) is not int or schema_version not in (1, 2):
        raise RuntimeError("Unsupported or missing login confirmation schema")
    if payload.get("user_confirmation") != "logged_in":
        raise RuntimeError("Login confirmation does not record a completed user login")

    recorded_raw = payload.get("publishers")
    if not isinstance(recorded_raw, list):
        raise RuntimeError("Login confirmation publishers are missing or invalid")
    recorded = _publisher_set(recorded_raw, "login confirmation publishers")
    if not recorded:
        raise RuntimeError("Login confirmation contains no publishers")
    requested = _publisher_set(publishers, "requested publishers")
    missing = requested - recorded
    if missing:
        raise RuntimeError(
            "Login confirmation does not cover publishers: %s" % ",".join(sorted(missing))
        )

    aliases = [
        payload.get(key)
        for key in ("source_profile_alias", "profile_alias")
        if payload.get(key) is not None
    ]
    if not aliases:
        if profile_name.casefold() != "default":
            raise RuntimeError(
                "Legacy login confirmation without a profile alias is valid only for Default"
            )
    else:
        validated_aliases = [validate_profile_name(alias) for alias in aliases]
        if len({alias.casefold() for alias in validated_aliases}) != 1:
            raise RuntimeError("Login confirmation contains conflicting profile aliases")
        if validated_aliases[0].casefold() != profile_name.casefold():
            raise RuntimeError("Login confirmation was recorded for a different Edge profile")
    recorded_root = str(payload.get("source_user_data_fingerprint", ""))
    if not recorded_root:
        raise RuntimeError(
            "Login confirmation predates Edge user-data-root binding; rerun login-open and login-confirm"
        )
    if schema_version == 2:
        session_id = payload.get("edge_session_id")
        if not isinstance(session_id, str) or not SESSION_ID_PATTERN.fullmatch(session_id):
            raise RuntimeError("Login confirmation live Edge session ID is invalid")
        recorded_pid = payload.get("edge_browser_pid")
        if isinstance(recorded_pid, bool) or not isinstance(recorded_pid, int) or recorded_pid <= 0:
            raise RuntimeError("Login confirmation live Edge process ID is invalid")
        recorded_marker = payload.get("edge_process_creation_marker")
        if (
            isinstance(recorded_marker, bool)
            or not isinstance(recorded_marker, int)
            or recorded_marker < 0
        ):
            raise RuntimeError("Login confirmation live Edge process marker is invalid")
        recorded_endpoint = str(payload.get("edge_cdp_endpoint", ""))
        if validate_loopback_cdp_endpoint(recorded_endpoint) != recorded_endpoint:
            raise RuntimeError("Login confirmation live Edge endpoint is not canonical")
        if not FINGERPRINT_PATTERN.fullmatch(recorded_root):
            raise RuntimeError("Login confirmation live Edge profile fingerprint is invalid")

        # Explicit legacy mode closes the confirmed source profile before the
        # batch. Its session identity remains auditable, while the profile
        # fingerprint and closed-profile checks replace a live CDP probe.
        if live_session is None and source_user_data is not None:
            if source_user_data_fingerprint(source_user_data, profile_name) != recorded_root:
                raise RuntimeError("Login confirmation was recorded for a different Edge user-data root")
            return dict(payload)

        session = dict(live_session or validate_live_edge_session(workspace, require_confirmed=True))
        if session.get("state") != "login_confirmed":
            raise RuntimeError("Login confirmation requires a confirmed live Edge session")
        if str(payload.get("edge_session_id", "")) != str(session.get("session_id", "")):
            raise RuntimeError("Login confirmation was recorded for a different live Edge session")
        if payload.get("edge_browser_pid") != session.get("browser_pid"):
            raise RuntimeError("Login confirmation Edge PID does not match the live session")
        if payload.get("edge_process_creation_marker") != session.get("process_creation_marker"):
            raise RuntimeError("Login confirmation Edge process ownership no longer matches")
        if str(payload.get("edge_cdp_endpoint", "")) != str(session.get("cdp_endpoint", "")):
            raise RuntimeError("Login confirmation Edge endpoint does not match the live session")
        if recorded_root != str(session.get("user_data_fingerprint", "")):
            raise RuntimeError("Login confirmation live Edge profile fingerprint does not match")
        if str(session.get("profile_alias", "")).casefold() != profile_name.casefold():
            raise RuntimeError("Login confirmation live Edge profile alias does not match")
        if source_user_data is not None and source_user_data_fingerprint(source_user_data, profile_name) != recorded_root:
            raise RuntimeError("Login confirmation was recorded for a different Edge user-data root")
        return dict(payload)
    if source_user_data is None:
        raise RuntimeError("Login confirmation requires the recorded Edge user-data root")
    if source_user_data_fingerprint(source_user_data, profile_name) != recorded_root:
        raise RuntimeError("Login confirmation was recorded for a different Edge user-data root")
    return dict(payload)


def _path_argument(value: Any, field: str) -> str:
    try:
        raw = os.fspath(value)
    except TypeError as exc:
        raise TypeError("%s must be a filesystem path" % field) from exc
    if not isinstance(raw, str) or not raw or any(ord(character) < 32 for character in raw):
        raise ValueError("%s must be a non-empty path without control characters" % field)
    return raw


def _assert_safe_cdp_command(command: Iterable[str]) -> None:
    arguments = list(command)
    if not arguments:
        raise ValueError("CDP browser command must not be empty")
    for argument in arguments[1:]:
        if not argument.startswith("--"):
            continue
        switch = argument.split("=", 1)[0].casefold()
        if switch in FORBIDDEN_CDP_SWITCHES:
            raise ValueError("Forbidden browser switch: %s" % switch)
        if switch not in ALLOWED_CDP_SWITCHES:
            raise ValueError("Browser switch is not allowlisted: %s" % switch)


def build_cdp_command(
    executable: Any, user_data: Path, port: int, profile: Optional[str] = None
) -> list:
    """Build the complete allowlisted command for a visible loopback CDP browser."""
    executable_value = _path_argument(executable, "executable")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer from 1 through 65535")
    user_data_path = Path(_path_argument(user_data, "user_data")).expanduser()
    if is_unc_or_remote_path(user_data_path):
        raise ValueError("CDP browser user data must be on a local drive")
    try:
        user_data_value = str(user_data_path.resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("CDP browser user-data path could not be resolved") from exc
    if is_unc_or_remote_path(Path(user_data_value)):
        raise ValueError("CDP browser user data must be on a local drive")

    command = [
        executable_value,
        "--remote-debugging-address=127.0.0.1",
        "--remote-debugging-port=%d" % port,
        "--user-data-dir=%s" % user_data_value,
    ]
    if profile is not None:
        command.append("--profile-directory=%s" % validate_profile_name(profile))
    command.extend(("--no-first-run", "--no-default-browser-check", "about:blank"))
    _assert_safe_cdp_command(command)
    return command


def launch_cdp_browser(
    executable: Any,
    user_data: Path,
    port: int,
    profile: Optional[str] = None,
    popen_factory: Optional[Callable[..., Any]] = None,
) -> Any:
    """Launch an allowlisted CDP browser; popen_factory supports isolated tests."""
    command = build_cdp_command(executable, user_data, port, profile=profile)
    factory = popen_factory or subprocess.Popen
    return factory(command, close_fds=True)


__all__ = [
    "assert_source_browser_closed",
    "build_cdp_command",
    "confirm_live_edge_session",
    "LIVE_EDGE_SESSION_MODE",
    "LIVE_EDGE_SESSION_RELATIVE",
    "live_edge_session_path",
    "launch_cdp_browser",
    "managed_edge_user_data",
    "open_live_edge_session",
    "process_creation_marker",
    "source_user_data_fingerprint",
    "validate_live_edge_session",
    "validate_loopback_cdp_endpoint",
    "validate_login_confirmation",
    "validate_profile_name",
]
