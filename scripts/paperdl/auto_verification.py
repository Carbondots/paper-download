from __future__ import annotations

import random
import re
import time
from typing import Any, Callable, Dict, Iterable, Mapping, Optional


BUTTON_SELECTOR = (
    "button,input[type='button'],input[type='submit'],a[role='button'],"
    "[role='button'],a.button,a.btn"
)
CHECKBOX_SELECTOR = (
    "input[type='checkbox'],[role='checkbox'],label,"
    "iframe[title*='captcha' i],iframe[title*='challenge' i],"
    "iframe[src*='recaptcha'],iframe[src*='turnstile'],iframe[src*='captcha']"
)
SLIDER_KNOB_SELECTOR = (
    ".geetest_slider_button,.geetest_slide_button,.gt_slider_knob,"
    ".yidun_slider__indicator,.yidun_slider_indicator,.nc_iconfont,.btn_slide,"
    ".dx_captcha_slider_knob,.slider-knob,[class*='slider-knob'],"
    "[class*='slider_knob'],[class*='slide_btn'],.drag-button,"
    "[class*='slider'] [class*='btn'],[class*='slider'] [class*='button']"
)

BUTTON_TEXT = (
    re.compile(r"^\s*(continue|verify|proceed|submit|next|ok|go)\s*$", re.I),
    re.compile(r"^\s*(i'?m not a robot|i am not a robot)\s*$", re.I),
    re.compile(r"^\s*(继续|确认|验证|确定|提交|下一步)\s*$"),
    re.compile(r"(继续访问|开始验证|立即验证|确认并继续)"),
)
CHECKBOX_TEXT = re.compile(
    r"(not a robot|human|verify|captcha|turnstile|robot|cloudflare|人机|真人|验证|安全)",
    re.I,
)
SLIDER_TEXT = re.compile(
    r"(slider|slide|drag|puzzle|geetest|yidun|aliyun|dingxiang|滑块|滑动|拖动|拼图)",
    re.I,
)
NEGATIVE_TEXT = re.compile(
    r"(cookie|privacy|consent|download|pdf|epdf|citation|supplement|supporting|"
    r"sign in|log in|login|register|purchase|get access|subscribe|"
    r"同意|隐私|下载|补充|登录|登入|注册|购买)",
    re.I,
)
_RNG = random.SystemRandom()


def _normal(value: object) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip()


def _frame_sequence(page) -> Iterable[Any]:
    try:
        return list(page.frames)[:24]
    except Exception:
        return []


def _probe_text(probe: Mapping[str, Any]) -> str:
    parts = []
    for key in ("sub_state", "title", "url"):
        parts.append(str(probe.get(key, "")))
    parts.extend(str(value) for value in probe.get("signals", []) or [])
    parts.extend(str(value) for value in probe.get("nature_dom_signals", []) or [])
    parts.extend(str(value) for value in probe.get("visible_controls", []) or [])
    return " ".join(parts)


def _locator_text(locator) -> str:
    values = []
    for getter in (
        lambda: locator.inner_text(timeout=500),
        lambda: locator.get_attribute("aria-label"),
        lambda: locator.get_attribute("title"),
        lambda: locator.get_attribute("value"),
        lambda: locator.get_attribute("name"),
    ):
        try:
            value = getter()
        except Exception:
            value = ""
        if value:
            values.append(str(value))
    return _normal(" ".join(values))


def _visible_enabled(locator) -> bool:
    try:
        return bool(locator.is_visible() and locator.is_enabled() and locator.bounding_box())
    except Exception:
        return False


def _sleep_jitter(min_seconds: float, max_seconds: float) -> None:
    low = max(0.0, float(min_seconds))
    high = max(low, float(max_seconds))
    time.sleep(_RNG.uniform(low, high))


def _offset_target_point(box: Mapping[str, Any]) -> Optional[tuple[float, float]]:
    try:
        left = float(box["x"])
        top = float(box["y"])
        width = float(box["width"])
        height = float(box["height"])
    except (KeyError, TypeError, ValueError):
        return None
    if width <= 1 or height <= 1:
        return None
    center_x = left + width / 2.0
    center_y = top + height / 2.0
    dx = max(2.0, min(width * 0.28, _RNG.uniform(width * 0.12, width * 0.28)))
    dy = max(1.0, min(height * 0.22, _RNG.uniform(height * 0.08, height * 0.22)))
    target_x = center_x + dx * (-1 if _RNG.random() < 0.5 else 1)
    target_y = center_y + dy * (-1 if _RNG.random() < 0.5 else 1)
    target_x = min(left + width - 2.0, max(left + 2.0, target_x))
    target_y = min(top + height - 2.0, max(top + 2.0, target_y))
    return target_x, target_y


def _move_mouse_path(page, start_x: float, start_y: float, end_x: float, end_y: float, steps: int) -> None:
    page.mouse.move(start_x, start_y)
    for step in range(1, max(4, steps) + 1):
        progress = step / max(4, steps)
        curve = 1 - (1 - progress) * (1 - progress)
        jitter_x = _RNG.uniform(-2.5, 2.5)
        jitter_y = _RNG.uniform(-2.5, 2.5)
        page.mouse.move(
            start_x + (end_x - start_x) * curve + jitter_x,
            start_y + (end_y - start_y) * curve + jitter_y,
        )
        time.sleep(_RNG.uniform(0.015, 0.045))


def _humanized_click(page, locator) -> bool:
    try:
        box = locator.bounding_box()
    except Exception:
        return False
    target = _offset_target_point(box or {})
    if target is None:
        return False
    target_x, target_y = target
    start_x = max(1.0, target_x - _RNG.uniform(40.0, 140.0))
    start_y = max(1.0, target_y + _RNG.uniform(-45.0, 45.0))
    try:
        _sleep_jitter(0.8, 4.6)
        _move_mouse_path(page, start_x, start_y, target_x, target_y, _RNG.randint(9, 19))
        page.mouse.down()
        time.sleep(_RNG.uniform(0.04, 0.16))
        page.mouse.up()
        return True
    except Exception:
        return False


def _click_first_matching(page, selector: str, probe_text: str, kind: str) -> Optional[str]:
    for frame in _frame_sequence(page):
        try:
            controls = frame.locator(selector)
            count = min(48, controls.count())
        except Exception:
            continue
        for index in range(count):
            locator = controls.nth(index)
            if not _visible_enabled(locator):
                continue
            text = _locator_text(locator)
            combined = " ".join((text, probe_text))
            if kind == "button":
                if not text or len(text) > 40 or NEGATIVE_TEXT.search(text):
                    continue
                if not any(pattern.search(text) for pattern in BUTTON_TEXT):
                    continue
            elif kind == "checkbox":
                if NEGATIVE_TEXT.search(text):
                    continue
                if text and not CHECKBOX_TEXT.search(text):
                    continue
                if not (CHECKBOX_TEXT.search(combined) or "recaptcha" in combined.lower() or "turnstile" in combined.lower()):
                    continue
            else:
                continue
            try:
                if _humanized_click(page, locator):
                    return "%s:%s" % (kind, text[:60] or "visible-control")
            except Exception:
                continue
    return None


def _slider_probe_says_attemptable(probe_text: str) -> bool:
    return bool(SLIDER_TEXT.search(probe_text))


def _nearest_track_box(knob) -> Optional[Mapping[str, float]]:
    try:
        result = knob.evaluate(
            """element => {
              const knob = element.getBoundingClientRect();
              let node = element;
              for (let i = 0; node && i < 6; i++, node = node.parentElement) {
                const rect = node.getBoundingClientRect();
                if (rect.width >= Math.max(80, knob.width * 2) && rect.height >= knob.height && rect.height <= 220) {
                  return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
                }
              }
              return null;
            }"""
        )
    except Exception:
        return None
    if not isinstance(result, Mapping):
        return None
    try:
        width = float(result.get("width", 0))
        height = float(result.get("height", 0))
    except (TypeError, ValueError):
        return None
    if width < 80 or height <= 0:
        return None
    return result


def _drag_first_slider(page, probe_text: str) -> Optional[str]:
    if not _slider_probe_says_attemptable(probe_text):
        return None
    for frame in _frame_sequence(page):
        try:
            knobs = frame.locator(SLIDER_KNOB_SELECTOR)
            count = min(16, knobs.count())
        except Exception:
            continue
        for index in range(count):
            knob = knobs.nth(index)
            if not _visible_enabled(knob):
                continue
            try:
                box = knob.bounding_box()
            except Exception:
                box = None
            track = _nearest_track_box(knob)
            if not box or not track:
                continue
            try:
                start = _offset_target_point(box)
                if start is None:
                    continue
                start_x, start_y = start
                target_x = float(track["x"]) + float(track["width"]) - 8.0
            except (KeyError, TypeError, ValueError):
                continue
            distance = max(40.0, min(420.0, target_x - start_x))
            if distance < 35:
                continue
            try:
                _sleep_jitter(0.9, 4.7)
                _move_mouse_path(
                    page,
                    max(1.0, start_x - _RNG.uniform(45.0, 120.0)),
                    max(1.0, start_y + _RNG.uniform(-35.0, 35.0)),
                    start_x,
                    start_y,
                    _RNG.randint(8, 16),
                )
                page.mouse.down()
                time.sleep(_RNG.uniform(0.05, 0.18))
                steps = _RNG.randint(16, 28)
                for step in range(1, steps + 1):
                    progress = step / steps
                    # Slight ease-out and vertical jitter; do not inspect challenge images.
                    x = start_x + distance * (1 - (1 - progress) * (1 - progress)) + _RNG.uniform(-1.8, 1.8)
                    y = start_y + _RNG.uniform(-1.8, 1.8)
                    page.mouse.move(x, y)
                    time.sleep(_RNG.uniform(0.018, 0.05))
                page.mouse.up()
                return "slider_drag"
            except Exception:
                try:
                    page.mouse.up()
                except Exception:
                    pass
                continue
    return None


def attempt_visible_verification(
    page,
    probe: Mapping[str, Any],
    probe_func: Callable[[Any], Mapping[str, Any]],
    max_attempts: int = 2,
    settle_seconds: float = 6.0,
) -> Dict[str, Any]:
    """Bounded visible verification attempt before user handoff.

    The routine only interacts with visible controls in the user's already
    authorized browser context. It does not read credentials, inspect CAPTCHA
    images, call provider callbacks, or run unbounded retry loops.
    """
    if str(probe.get("state", "")) != "challenge":
        return {"attempted": False, "passed": False, "probe": probe, "reason": "not_challenge"}
    attempts = max(0, min(int(max_attempts or 0), 2))
    if attempts <= 0:
        return {"attempted": False, "passed": False, "probe": probe, "reason": "disabled"}

    last_probe: Mapping[str, Any] = probe
    methods = []
    for _attempt in range(attempts):
        probe_text = _probe_text(last_probe)
        method = (
            _click_first_matching(page, BUTTON_SELECTOR, probe_text, "button")
            or _click_first_matching(page, CHECKBOX_SELECTOR, probe_text, "checkbox")
            or _drag_first_slider(page, probe_text)
        )
        if not method:
            return {
                "attempted": bool(methods),
                "passed": False,
                "probe": last_probe,
                "methods": methods,
                "reason": "no_visible_auto_control",
            }
        methods.append(method)
        time.sleep(max(0.5, float(settle_seconds)))
        try:
            last_probe = probe_func(page)
        except Exception:
            last_probe = probe
        if str(last_probe.get("state", "")) != "challenge":
            return {
                "attempted": True,
                "passed": True,
                "probe": last_probe,
                "methods": methods,
                "method": method,
                "state_after": str(last_probe.get("state", "unknown")),
            }
    return {
        "attempted": True,
        "passed": False,
        "probe": last_probe,
        "methods": methods,
        "state_after": str(last_probe.get("state", "unknown")),
        "reason": "still_challenge",
    }
