from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .manual_browser import detect_browser_executable
from .publishers import classify_page, detect_publisher
from .util import (
    atomic_write_json,
    is_pdf_file,
    read_json,
    redact_text,
    redact_url,
    resolve_within,
    safe_filename,
    timestamp_slug,
    utc_now,
)
from .visible_ui import import_new_download, snapshot_downloads, visible_plan
from .workspace import Workspace


EDGE_WINDOW_CLASS = "Chrome_WidgetWin_1"
CLICKABLE_TYPES = {"Button", "Hyperlink", "MenuItem", "SplitButton", "Custom"}
CONSENT_LABELS = {
    "accept all",
    "accept all cookies",
    "accept cookies",
    "allow all",
    "agree",
    "i agree",
    "全部接受",
    "接受全部",
    "接受所有 cookie",
    "同意",
}
PDF_LABELS = {
    "pdf",
    "view pdf",
    "download pdf",
    "open pdf",
    "epdf",
    "查看 pdf",
    "下载 pdf",
    "打开 pdf",
}
DOWNLOAD_LABELS = {
    "download",
    "download file",
    "save",
    "save file",
    "下载",
    "下载文件",
    "保存",
}
NEGATIVE_LABELS = {
    "download citation",
    "citation",
    "supplementary",
    "supporting information",
    "full issue",
    "download all",
    "figures",
    "export",
    "references",
    "下载引文",
    "补充材料",
    "参考文献",
}
CHALLENGE_LABELS = {
    "captcha",
    "turnstile",
    "verify you are human",
    "are you a robot",
    "request verification",
    "security verification",
    "just a moment",
    "cloudflare",
    "验证您是真人",
    "人机验证",
    "安全验证",
}


class VisibleClickError(RuntimeError):
    pass


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", wintypes.DWORD), ("union", INPUT_UNION)]


def _windows_modules():
    if os.name != "nt":
        raise VisibleClickError("Visible coordinate clicks require Windows")
    try:
        import win32con
        import win32gui
        import win32process
        from pywinauto import Desktop
    except ImportError as exc:
        raise VisibleClickError(
            "Visible clicks require pywinauto/pywin32; use paper_download_launcher.py for isolated setup"
        ) from exc
    return Desktop, win32con, win32gui, win32process


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    user32 = ctypes.windll.user32
    try:
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


def _edge_windows() -> Dict[int, Dict[str, Any]]:
    _, _, win32gui, win32process = _windows_modules()
    result: Dict[int, Dict[str, Any]] = {}

    def callback(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd) or win32gui.GetClassName(hwnd) != EDGE_WINDOW_CLASS:
                return
            _, process_id = win32process.GetWindowThreadProcessId(hwnd)
            result[int(hwnd)] = {
                "hwnd": int(hwnd),
                "process_id": int(process_id),
                "title": win32gui.GetWindowText(hwnd),
                "rect": tuple(int(value) for value in win32gui.GetWindowRect(hwnd)),
            }
        except Exception:
            return

    win32gui.EnumWindows(callback, None)
    return result


def _profile_path(workspace: Workspace) -> Path:
    raw = str(workspace.config.get("browser", {}).get("profile_dir", "_private_runtime/browser_profile"))
    profile = resolve_within(workspace.root, raw)
    if not (profile / ".paper-download-profile").is_file():
        raise VisibleClickError("No managed logged-in profile exists; complete login/session setup first")
    return profile


def _launch_normal_edge(workspace: Workspace, doi_url: str) -> Dict[str, Any]:
    browser = detect_browser_executable()
    if not browser:
        raise FileNotFoundError("No installed Edge/Chrome browser was detected")
    profile = _profile_path(workspace)
    before = set(_edge_windows())
    command = [
        browser,
        "--user-data-dir=%s" % profile,
        "--profile-directory=Default",
        "--new-window",
        doi_url,
    ]
    forbidden = ("enable-automation", "remote-debugging", "webdriver", "playwright")
    if any(any(marker in value.lower() for marker in forbidden) for value in command):
        raise VisibleClickError("Refusing to launch a browser with automation/control flags")
    process = subprocess.Popen(command, close_fds=True)
    deadline = time.monotonic() + 30
    selected = 0
    while time.monotonic() < deadline:
        current = _edge_windows()
        created = [hwnd for hwnd in current if hwnd not in before]
        if created:
            selected = created[-1]
            break
        time.sleep(0.25)
    if not selected:
        _, _, win32gui, _ = _windows_modules()
        foreground = int(win32gui.GetForegroundWindow())
        current = _edge_windows()
        # Never attach to an unrelated pre-existing Edge window merely because
        # the launched browser reused an existing process.  A visible-click
        # run must have a newly-created window handle as its ownership token.
        if foreground in current and foreground not in before:
            selected = foreground
    if not selected:
        raise VisibleClickError("The normal browser opened, but its new visible window could not be identified")
    payload = {
        "opened_at": utc_now(),
        "pid": process.pid,
        "hwnd": selected,
        "doi_url": doi_url,
        "profile": str(profile),
        "control_mode": "normal_edge_uia_sendinput",
        "automation_flags": False,
    }
    atomic_write_json(workspace.root / "visible_click_browser.json", payload)
    return payload


def _focus_window(hwnd: int) -> None:
    _, win32con, win32gui, _ = _windows_modules()
    if not win32gui.IsWindow(hwnd):
        raise VisibleClickError("Tracked browser window no longer exists")
    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_TOP,
            0,
            0,
            0,
            0,
            win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_SHOWWINDOW,
        )
    time.sleep(0.25)


def _normalize_label(value: str) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip().lower()


def _window_wrapper(hwnd: int):
    Desktop, _, _, _ = _windows_modules()
    return Desktop(backend="uia").window(handle=hwnd).wrapper_object()


def _read_url(controls: Sequence[Mapping[str, Any]]) -> str:
    for item in controls:
        if item.get("control_type") != "Edit":
            continue
        name = _normalize_label(item.get("name", ""))
        auto_id = _normalize_label(item.get("automation_id", ""))
        value = str(item.get("value", "") or "")
        if "address" in name or "地址" in name or "omnibox" in auto_id or "address" in auto_id:
            if value.startswith(("http://", "https://")):
                return value
    return ""


def _capture_uia_probe_inprocess(hwnd: int, max_controls: int = 3500) -> Dict[str, Any]:
    _enable_dpi_awareness()
    _, _, win32gui, _ = _windows_modules()
    _focus_window(hwnd)
    wrapper = _window_wrapper(hwnd)
    controls: List[Dict[str, Any]] = []
    try:
        descendants = wrapper.descendants()[:max_controls]
    except Exception as exc:
        raise VisibleClickError("UI Automation could not read the browser accessibility tree: %s" % exc) from exc
    for index, control in enumerate(descendants):
        try:
            info = control.element_info
            rect = control.rectangle()
            name = str(info.name or "")[:500]
            control_type = str(info.control_type or "")
            value = ""
            if control_type == "Edit":
                try:
                    value = str(control.get_value() or "")[:4096]
                except Exception:
                    value = ""
            controls.append(
                {
                    "index": index,
                    "name": name,
                    "normalized_name": _normalize_label(name),
                    "control_type": control_type,
                    "automation_id": str(info.automation_id or "")[:300],
                    "class_name": str(info.class_name or "")[:300],
                    "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
                    "visible": bool(control.is_visible()),
                    "enabled": bool(control.is_enabled()),
                    "value": value,
                }
            )
        except Exception:
            continue
    title = str(win32gui.GetWindowText(hwnd) or "")[:1000]
    url = _read_url(controls)
    visible_names = [item["name"] for item in controls if item["visible"] and item["name"]][:1500]
    classification = classify_page(url, title, "\n".join(visible_names), visible_controls=visible_names)
    title_or_url = "%s\n%s" % (title, url)
    if classification.get("state") not in ("challenge", "login") and re.search(
        r"(?i)\.pdf(?:[?&#\s]|$)", title_or_url
    ):
        classification = {"state": "pdf", "sub_state": "visible_pdf_navigation", "signals": ["visible_pdf_title_or_url"]}
    return {
        "captured_at": utc_now(),
        "hwnd": hwnd,
        "title": title,
        "url": redact_url(url),
        "page_state": classification.get("state", "unknown"),
        "sub_state": classification.get("sub_state", ""),
        "decisive_signals": classification.get("signals", []),
        "window_rect": [int(value) for value in win32gui.GetWindowRect(hwnd)],
        "controls": controls,
    }


def capture_uia_probe(hwnd: int, max_controls: int = 3500, timeout_seconds: int = 20) -> Dict[str, Any]:
    child = Path(__file__).resolve().with_name("uia_probe_child.py")
    command = [sys.executable, "-X", "utf8", str(child), str(int(hwnd)), str(int(max_controls))]
    try:
        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(2, int(timeout_seconds)),
            env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1"),
        )
    except subprocess.TimeoutExpired as exc:
        raise VisibleClickError("UI Automation scan exceeded the safety timeout; no click was issued") from exc
    if process.returncode != 0:
        raise VisibleClickError("UI Automation scan failed: %s" % redact_text(process.stderr[-500:]))
    try:
        return json.loads(process.stdout)
    except json.JSONDecodeError as exc:
        raise VisibleClickError("UI Automation scan returned invalid evidence") from exc


def _save_probe(workspace: Workspace, row: Mapping[str, str], probe: Mapping[str, Any], label: str) -> Path:
    stem = "%s_%s_%s.json" % (
        safe_filename(row.get("record_id", "row"), 24),
        safe_filename(label, 40),
        timestamp_slug(),
    )
    path = workspace.debug_dir / stem
    public_controls = []
    for item in probe.get("controls", [])[:3500]:
        if item.get("control_type") not in CLICKABLE_TYPES and item.get("control_type") != "Edit":
            continue
        value = dict(item)
        value.pop("value", None)
        value["name"] = redact_text(value.get("name", ""))[:500]
        value["normalized_name"] = _normalize_label(value["name"])
        public_controls.append(value)
    atomic_write_json(
        path,
        {
            "captured_at": probe.get("captured_at"),
            "title": redact_text(probe.get("title", ""))[:1000],
            "url": probe.get("url", ""),
            "page_state": probe.get("page_state", "unknown"),
            "sub_state": probe.get("sub_state", ""),
            "decisive_signals": probe.get("decisive_signals", []),
            "window_rect": probe.get("window_rect", []),
            "controls": public_controls,
        },
    )
    if bool(workspace.config.get("browser", {}).get("screenshot_on_decision", True)):
        try:
            from PIL import ImageGrab

            rect = tuple(int(value) for value in probe.get("window_rect", []))
            if len(rect) == 4 and rect[2] > rect[0] and rect[3] > rect[1]:
                ImageGrab.grab(bbox=rect, all_screens=True).save(path.with_suffix(".png"), format="PNG")
        except Exception:
            pass
    return path


def _label_matches(label: str, choices: Iterable[str]) -> bool:
    normalized = _normalize_label(label)
    for choice in choices:
        choice = _normalize_label(choice)
        if normalized == choice or (len(choice) >= 4 and choice in normalized):
            return True
    return False


def _candidate_score(item: Mapping[str, Any], mode: str, publisher: str) -> int:
    if not item.get("visible") or not item.get("enabled"):
        return -10000
    if item.get("control_type") not in CLICKABLE_TYPES:
        return -10000
    label = _normalize_label(item.get("name", ""))
    if not label:
        return -10000
    if _label_matches(label, CHALLENGE_LABELS) or _label_matches(label, NEGATIVE_LABELS):
        return -10000
    rect = item.get("rect", [0, 0, 0, 0])
    if len(rect) != 4 or rect[2] - rect[0] < 4 or rect[3] - rect[1] < 4:
        return -10000
    pdf_tokens = [token for token in label.split() if token]
    repeated_exact_pdf = bool(pdf_tokens) and set(pdf_tokens) in ({"pdf"}, {"epdf"})
    score = 0
    if mode == "consent" and _label_matches(label, CONSENT_LABELS):
        score += 200
    elif mode == "pdf" and (_label_matches(label, PDF_LABELS) or repeated_exact_pdf):
        score += 180
        if label in ("pdf", "pdf pdf", "epdf", "view pdf", "open pdf", "download pdf"):
            score += 40
    elif mode == "download" and _label_matches(label, DOWNLOAD_LABELS):
        score += 180
        if label in ("download", "download file", "下载", "下载文件"):
            score += 40
    else:
        return -10000
    if item.get("control_type") in ("Button", "Hyperlink"):
        score += 20
    if publisher == "acs" and mode == "pdf" and "open pdf" in label:
        score += 30
    if publisher == "wiley" and mode == "pdf" and "epdf" in label:
        score += 30
    return score


def choose_candidate(probe: Mapping[str, Any], mode: str, publisher: str) -> Optional[Dict[str, Any]]:
    state = str(probe.get("page_state", "unknown"))
    visible_text = "\n".join(str(item.get("name", "")) for item in probe.get("controls", []) if item.get("visible"))
    if state in ("challenge", "login", "cookie_auth_missing", "unknown", "not_found"):
        return None
    if _label_matches(visible_text, CHALLENGE_LABELS):
        return None
    if mode in ("consent", "pdf") and state != "article":
        return None
    if mode == "download" and state != "pdf":
        return None
    ranked = []
    seen = set()
    window_rect = [int(value) for value in probe.get("window_rect", [0, 0, 0, 0])]
    for item in probe.get("controls", []):
        score = _candidate_score(item, mode, publisher)
        if score > 0:
            rect = tuple(int(value) for value in item.get("rect", [0, 0, 0, 0]))
            if len(window_rect) == 4 and rect[1] < window_rect[1] + 70:
                continue
            fingerprint = (_normalize_label(item.get("name", "")), item.get("control_type"), rect)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            ranked.append((score, dict(item)))
    ranked.sort(key=lambda pair: (-pair[0], pair[1].get("rect", [0, 0, 0, 0])[1]))
    if not ranked:
        return None
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 20:
        first = ranked[0][1]
        second = ranked[1][1]
        if _normalize_label(first.get("name", "")) != _normalize_label(second.get("name", "")):
            return None
    result = ranked[0][1]
    result["score"] = ranked[0][0]
    return result


def _candidate_point(candidate: Mapping[str, Any]) -> Tuple[int, int]:
    rect = [int(value) for value in candidate.get("rect", [])]
    if len(rect) != 4:
        raise VisibleClickError("Candidate has no valid screen rectangle")
    return (
        int(rect[0] + max(2, (rect[2] - rect[0]) * 0.42)),
        int(rect[1] + max(2, (rect[3] - rect[1]) * 0.58)),
    )


def _verify_candidate(hwnd: int, candidate: Mapping[str, Any], mode: str, publisher: str) -> Dict[str, Any]:
    fresh = capture_uia_probe(hwnd)
    selected = choose_candidate(fresh, mode, publisher)
    if not selected:
        raise VisibleClickError("Page changed or no longer has one safe click candidate")
    if _normalize_label(selected.get("name", "")) != _normalize_label(candidate.get("name", "")):
        raise VisibleClickError("Page candidate changed before the click")
    old_point = _candidate_point(candidate)
    new_point = _candidate_point(selected)
    if abs(old_point[0] - new_point[0]) > 12 or abs(old_point[1] - new_point[1]) > 12:
        raise VisibleClickError("Candidate moved before the click; rescan required")
    return selected


def sendinput_click(hwnd: int, candidate: Mapping[str, Any]) -> Tuple[int, int]:
    _enable_dpi_awareness()
    _, _, win32gui, _ = _windows_modules()
    _focus_window(hwnd)
    window_rect = win32gui.GetWindowRect(hwnd)
    x, y = _candidate_point(candidate)
    if not (window_rect[0] <= x < window_rect[2] and window_rect[1] <= y < window_rect[3]):
        raise VisibleClickError("Refusing to click outside the tracked browser window")
    user32 = ctypes.windll.user32
    point = wintypes.POINT(x, y)
    child = int(user32.WindowFromPoint(point))
    root = int(user32.GetAncestor(child, 2)) if child else 0
    if root != int(hwnd):
        raise VisibleClickError("The click point is not owned by the tracked Edge window")
    if not user32.SetCursorPos(x, y):
        raise VisibleClickError("SetCursorPos failed")
    extra = ctypes.c_ulong(0)
    inputs = (INPUT * 2)()
    inputs[0].type = 0
    inputs[0].mi = MOUSEINPUT(0, 0, 0, 0x0002, 0, ctypes.pointer(extra))
    inputs[1].type = 0
    inputs[1].mi = MOUSEINPUT(0, 0, 0, 0x0004, 0, ctypes.pointer(extra))
    sent = user32.SendInput(2, inputs, ctypes.sizeof(INPUT))
    if sent != 2:
        raise VisibleClickError("Win32 SendInput did not deliver the complete click")
    return x, y


def _wait_for_enter(timeout_seconds: int) -> bool:
    if not sys.stdin.isatty():
        return False
    deadline = time.time() + max(0, timeout_seconds)
    if os.name == "nt":
        import msvcrt

        while time.time() < deadline:
            if msvcrt.kbhit() and msvcrt.getwch() in ("\r", "\n"):
                return True
            time.sleep(0.1)
        return False
    return False


def _handle_human_state(
    workspace: Workspace,
    row: Mapping[str, str],
    hwnd: int,
    probe: Mapping[str, Any],
    interactive: bool,
) -> Tuple[bool, Dict[str, Any]]:
    state = str(probe.get("page_state", "unknown"))
    if state not in ("challenge", "login", "cookie_auth_missing"):
        return True, dict(probe)
    workspace.update_row(
        row["record_key"],
        status=state,
        state_detail=":".join(str(value) for value in probe.get("decisive_signals", []))[:500],
        last_error="",
    )
    workspace.write_action_required()
    if not interactive:
        return False, dict(probe)
    print("\nHuman action required for %s (%s): %s" % (row.get("record_id"), row.get("doi"), state))
    if state == "challenge":
        print("Complete the visible CAPTCHA/Turnstile/verification yourself. The Skill will never click it.")
    else:
        print("Complete login/access in the same normal browser window.")
    print("Press Enter here only after the page is ready.")
    if not _wait_for_enter(int(workspace.config.get("browser", {}).get("manual_wait_seconds", 900))):
        return False, dict(probe)
    after = capture_uia_probe(hwnd)
    time.sleep(1.0)
    confirmed = capture_uia_probe(hwnd)
    _save_probe(workspace, row, confirmed, "after_human_action")
    blocked = {"challenge", "login", "cookie_auth_missing", "unknown"}
    if str(after.get("page_state")) in blocked or str(confirmed.get("page_state")) in blocked:
        return False, after
    return True, confirmed


def _reload_row(workspace: Workspace, record_key: str) -> Dict[str, str]:
    for item in workspace.load_manifest():
        if item.get("record_key") == record_key:
            return item
    raise KeyError("Manifest record disappeared: %s" % record_key)


def _wait_for_page(hwnd: int, timeout_seconds: int = 60) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = capture_uia_probe(hwnd)
        state = str(last.get("page_state", "unknown"))
        if state in ("article", "pdf", "challenge", "login", "cookie_auth_missing", "not_found"):
            return last
        time.sleep(1.0)
    return last


def _wait_for_safe_candidate(
    hwnd: int,
    mode: str,
    publisher: str,
    timeout_seconds: int,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    deadline = time.monotonic() + timeout_seconds
    last: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = capture_uia_probe(hwnd)
        if str(last.get("page_state")) in ("challenge", "login", "cookie_auth_missing"):
            return last, None
        candidate = choose_candidate(last, mode, publisher)
        if candidate:
            return last, candidate
        time.sleep(1.0)
    return last, None


def _wait_for_download(snapshot_token: Path, timeout_seconds: int, stable_polls: int = 2, min_pdf_bytes: int = 1024) -> bool:
    snapshot = read_json(snapshot_token, {})
    root = Path(str(snapshot.get("downloads_dir", "")))
    before = snapshot.get("files", {})
    deadline = time.monotonic() + timeout_seconds
    stable: Dict[str, Tuple[int, int]] = {}
    stable_counts: Dict[str, int] = {}
    while time.monotonic() < deadline:
        def changed(path: Path) -> bool:
            prior = before.get(path.name)
            if not isinstance(prior, dict):
                return True
            stat = path.stat()
            return int(prior.get("size", -1)) != stat.st_size or int(prior.get("mtime_ns", -1)) != stat.st_mtime_ns

        incomplete = [
            path
            for path in root.iterdir()
            if path.is_file() and changed(path) and path.suffix.lower() in (".crdownload", ".part", ".tmp")
        ]
        candidates = [
            path
            for path in root.iterdir()
            if path.is_file()
            and changed(path)
            and path.suffix.lower() not in (".crdownload", ".part", ".tmp")
            and is_pdf_file(path, min_bytes=min_pdf_bytes)
        ]
        if not incomplete and len(candidates) == 1:
            candidate = candidates[0]
            stat = candidate.stat()
            signature = (stat.st_size, stat.st_mtime_ns)
            if stable.get(candidate.name) == signature:
                stable_counts[candidate.name] = stable_counts.get(candidate.name, 1) + 1
            else:
                stable_counts[candidate.name] = 1
            if stable_counts[candidate.name] >= max(2, int(stable_polls)):
                return True
            stable[candidate.name] = signature
        time.sleep(1.0)
    return False


def download_one_visible_click(
    workspace: Workspace,
    row: Mapping[str, str],
    interactive: bool = True,
    downloads_dir: Optional[Path] = None,
) -> Dict[str, str]:
    current = workspace.update_row(
        row["record_key"], attempts_browser=str(int(row.get("attempts_browser") or 0) + 1), last_error=""
    )
    doi_url = "https://doi.org/%s" % current["doi"]
    opened = _launch_normal_edge(workspace, doi_url)
    hwnd = int(opened["hwnd"])
    target_downloads = (downloads_dir or (Path.home() / "Downloads")).expanduser().resolve()
    snapshot = snapshot_downloads(workspace, target_downloads)
    snapshot_token = Path(snapshot["token"])
    publisher = detect_publisher(current.get("doi", ""), "", current.get("journal", ""))
    probe = _wait_for_page(hwnd, timeout_seconds=int(workspace.config.get("browser", {}).get("navigation_timeout_ms", 90000)) // 1000)
    _save_probe(workspace, current, probe, "doi_entry")
    can_continue, probe = _handle_human_state(workspace, current, hwnd, probe, interactive)
    if not can_continue:
        return _reload_row(workspace, current["record_key"])
    if probe.get("page_state") == "not_found":
        return workspace.update_row(current["record_key"], status="not_found", state_detail="uia_not_found")
    consent = choose_candidate(probe, "consent", publisher)
    if consent:
        consent = _verify_candidate(hwnd, consent, "consent", publisher)
        sendinput_click(hwnd, consent)
        time.sleep(1.0)
        probe = _wait_for_page(hwnd, timeout_seconds=15)
        _save_probe(workspace, current, probe, "after_consent")
        can_continue, probe = _handle_human_state(workspace, current, hwnd, probe, interactive)
        if not can_continue:
            return _reload_row(workspace, current["record_key"])
    pdf_candidate = choose_candidate(probe, "pdf", publisher)
    if not pdf_candidate:
        return workspace.update_row(
            current["record_key"], status="page_confirmation_needed", state_detail="uia_no_decisive_pdf_control"
        )
    before_pdf_windows = set(_edge_windows())
    pdf_candidate = _verify_candidate(hwnd, pdf_candidate, "pdf", publisher)
    click_point = sendinput_click(hwnd, pdf_candidate)
    workspace.log_event("visible_click", current, kind="pdf", label=_normalize_label(pdf_candidate.get("name", ""))[:80], point=click_point)
    download_cfg = workspace.config.get("download", {})
    browser_cfg = workspace.config.get("browser", {})
    min_pdf_bytes = int(download_cfg.get("min_pdf_bytes", 1024))
    stable_polls = max(2, int(browser_cfg.get("download_stable_polls", 2)))
    if _wait_for_download(snapshot_token, 8, stable_polls=stable_polls, min_pdf_bytes=min_pdf_bytes):
        return import_new_download(workspace, current["record_id"], snapshot_token)
    time.sleep(1.0)
    foreground = int(ctypes.windll.user32.GetForegroundWindow())
    current_windows = _edge_windows()
    if foreground == hwnd or (foreground in current_windows and foreground not in before_pdf_windows):
        hwnd = foreground
    probe, download_candidate = _wait_for_safe_candidate(hwnd, "download", publisher, timeout_seconds=45)
    _save_probe(workspace, current, probe, "after_pdf_click")
    can_continue, probe = _handle_human_state(workspace, current, hwnd, probe, interactive)
    if not can_continue:
        return _reload_row(workspace, current["record_key"])
    if _wait_for_download(snapshot_token, 2, stable_polls=stable_polls, min_pdf_bytes=min_pdf_bytes):
        return import_new_download(workspace, current["record_id"], snapshot_token)
    if not download_candidate:
        return workspace.update_row(
            current["record_key"], status="page_confirmation_needed", state_detail="uia_no_decisive_download_control"
        )
    download_candidate = _verify_candidate(hwnd, download_candidate, "download", publisher)
    click_point = sendinput_click(hwnd, download_candidate)
    workspace.log_event("visible_click", current, kind="download", label=_normalize_label(download_candidate.get("name", ""))[:80], point=click_point)
    if not _wait_for_download(
        snapshot_token,
        int(browser_cfg.get("record_timeout_seconds", 180)),
        stable_polls=stable_polls,
        min_pdf_bytes=min_pdf_bytes,
    ):
        return workspace.update_row(
            current["record_key"], status="page_confirmation_needed", state_detail="visible_download_not_observed"
        )
    return import_new_download(workspace, current["record_id"], snapshot_token)


def run_visible_clicks(
    workspace: Workspace,
    limit: int = 0,
    ids: Optional[Iterable[str]] = None,
    publishers: Optional[Iterable[str]] = None,
    include_elsevier: bool = False,
    interactive: bool = True,
    downloads_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    plan = visible_plan(
        workspace,
        limit=limit,
        ids=ids,
        publishers=publishers,
        include_elsevier=include_elsevier,
    )
    before = workspace.write_summary()
    results = []
    for item in plan["items"]:
        matches = workspace.selected_rows(
            statuses=("pending", "failed", "browser_needed", "login", "challenge", "cookie_auth_missing", "page_confirmation_needed", "retry_exhausted"),
            ids=(item["record_id"],),
        )
        if not matches:
            continue
        results.append(
            download_one_visible_click(
                workspace,
                matches[0],
                interactive=interactive,
                downloads_dir=downloads_dir,
            )
        )
    after = workspace.write_summary()
    workspace.write_action_required()
    return {"processed": len(results), "before": before, "after": after, "results": results}


def _parallel_challenge_items(
    workspace: Workspace,
    batch_size: int,
    ids: Optional[Iterable[str]],
    publishers: Optional[Iterable[str]],
    include_elsevier: bool,
) -> List[Dict[str, Any]]:
    """Select one confirmed representative per publisher unless IDs were explicit."""
    plan = visible_plan(
        workspace,
        limit=0,
        ids=ids,
        publishers=publishers,
        include_elsevier=include_elsevier,
    )
    requested_ids = {str(value).strip() for value in (ids or []) if str(value).strip()}
    selected: List[Dict[str, Any]] = []
    seen_publishers = set()
    for item in plan.get("items", []):
        publisher = str(item.get("publisher", "generic"))
        if not requested_ids and publisher in seen_publishers:
            continue
        seen_publishers.add(publisher)
        selected.append(dict(item))
        if len(selected) >= max(1, min(5, int(batch_size))):
            break
    return selected


def _wait_to_checkpoint(started: float, checkpoint_seconds: int) -> None:
    """Wait interruptibly so a user can cancel a long human-verification preflight."""
    deadline = started + max(0, int(checkpoint_seconds))
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(1.0, remaining))


def run_parallel_challenge_preflight(
    workspace: Workspace,
    batch_size: int = 5,
    ids: Optional[Iterable[str]] = None,
    publishers: Optional[Iterable[str]] = None,
    include_elsevier: bool = False,
    checkpoints_seconds: Sequence[int] = (200, 600),
) -> Dict[str, Any]:
    """Open up to five DOI pages first, then only reclassify challenge state.

    This intentionally performs no cookie/PDF/download clicks.  It lets the user
    solve any visible publisher verification in parallel before the ordinary
    visible-click worker resumes.
    """
    checkpoints = sorted({max(0, int(value)) for value in checkpoints_seconds})
    if not checkpoints:
        raise ValueError("At least one challenge checkpoint is required")
    items = _parallel_challenge_items(workspace, batch_size, ids, publishers, include_elsevier)
    if not items:
        raise RuntimeError("No confirmed publisher records are available for parallel challenge preflight")

    opened: List[Dict[str, Any]] = []
    for item in items:
        matches = workspace.selected_rows(
            statuses=(
                "pending",
                "failed",
                "browser_needed",
                "login",
                "challenge",
                "cookie_auth_missing",
                "page_confirmation_needed",
                "retry_exhausted",
            ),
            ids=(str(item.get("record_id", "")),),
        )
        if not matches:
            continue
        row = matches[0]
        try:
            opened_window = _launch_normal_edge(workspace, "https://doi.org/%s" % row["doi"])
            workspace.log_event(
                "parallel_challenge_launch",
                row,
                publisher=item.get("publisher", ""),
                hwnd=opened_window["hwnd"],
            )
            opened.append({"row": row, "publisher": item.get("publisher", ""), "hwnd": int(opened_window["hwnd"])})
        except Exception as exc:
            workspace.update_row(
                row["record_key"], status="page_confirmation_needed", state_detail="parallel_launch_failed", last_error=redact_text(exc)
            )
    if not opened:
        raise RuntimeError("No normal Edge challenge-preflight windows could be opened")

    started = time.monotonic()
    checks: List[Dict[str, Any]] = []
    latest: Dict[str, str] = {}
    for checkpoint in checkpoints:
        _wait_to_checkpoint(started, checkpoint)
        checkpoint_rows = []
        for entry in opened:
            row = entry["row"]
            try:
                probe = capture_uia_probe(entry["hwnd"])
                _save_probe(workspace, row, probe, "parallel_challenge_%ss" % checkpoint)
                state = str(probe.get("page_state", "unknown"))
                signals = [str(value) for value in probe.get("decisive_signals", [])][:8]
            except Exception as exc:
                state = "unknown"
                signals = ["uia_probe_failed"]
                workspace.update_row(
                    row["record_key"], status="page_confirmation_needed", state_detail="parallel_probe_failed", last_error=redact_text(exc)
                )
            latest[row["record_key"]] = state
            if state in ("challenge", "login", "cookie_auth_missing"):
                workspace.update_row(
                    row["record_key"], status=state, state_detail=":".join(signals)[:500], last_error=""
                )
            checkpoint_rows.append(
                {
                    "record_id": row["record_id"],
                    "publisher": entry["publisher"],
                    "state": state,
                    "signals": signals,
                }
            )
        checks.append({"seconds_after_launch": checkpoint, "pages": checkpoint_rows})

    still_challenge = [
        {"record_id": entry["row"]["record_id"], "publisher": entry["publisher"]}
        for entry in opened
        if latest.get(entry["row"]["record_key"]) == "challenge"
    ]
    payload = {
        "schema_version": 1,
        "mode": "parallel_normal_edge_challenge_preflight",
        "batch_size": len(opened),
        "checkpoints_seconds": checkpoints,
        "checks": checks,
        "still_challenge": still_challenge,
        "requires_user": bool(still_challenge),
        "next_step": (
            "Complete the visible challenge in each listed normal Edge window, then reply 已验证 and resume visible-click."
            if still_challenge
            else "No page remained a challenge at the final checkpoint; resume visible-click for ordinary PDF/download actions."
        ),
        "completed_at": utc_now(),
    }
    atomic_write_json(workspace.root / "parallel_challenge_preflight.json", payload)
    workspace.write_summary()
    workspace.write_action_required()
    return payload
