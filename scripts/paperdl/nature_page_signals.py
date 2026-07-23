from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse


# Detection-only evidence ported from nature-downloader. These selectors are
# inventory for visible-DOM probes only; this module never clicks, dispatches
# input, reads CAPTCHA image pixels, or attempts to solve a challenge.
NATURE_CHALLENGE_SELECTORS: Tuple[Tuple[str, str], ...] = (
    (
        "recaptcha",
        "iframe[src*='recaptcha'],iframe[title*='recaptcha'],.g-recaptcha,"
        "#recaptcha-anchor,textarea[name='g-recaptcha-response']",
    ),
    (
        "hcaptcha",
        "iframe[src*='hcaptcha'],.h-captcha,[data-hcaptcha-widget-id],"
        "textarea[name='h-captcha-response']",
    ),
    (
        "cloudflare_turnstile",
        "iframe[src*='turnstile'],iframe[src*='challenges.cloudflare'],"
        ".cf-turnstile,[name='cf-turnstile-response']",
    ),
    ("challenge_sitekey", "[data-sitekey]"),
    ("science_direct_verify", "#verify,.verify-button,[data-verify]"),
    (
        "geetest_slider",
        ".geetest_slider,.geetest_canvas,.gt_slider,.gt_slider_knob,"
        ".geetest_slider_button,.geetest_slide_button",
    ),
    (
        "yidun_slider",
        ".yidun_slider,.yidun_slider_indicator,.yidun_slider__track,"
        ".yidun_slider__indicator",
    ),
    ("aliyun_slider", ".nc_wrapper,.nc_scale,.nc_iconfont,.scale_text,.btn_slide"),
    (
        "dingxiang_slider",
        ".dx_captcha_slider,.dx_captcha_slider_knob,.dx_captcha_slider_bg",
    ),
    (
        "generic_slider",
        ".slider-captcha,.verifybox,.slide-verify,.slideVerify,.slider-verify,"
        ".drag_captcha,.drag-slider,.slider-verification,.captcha-block,"
        ".slider-button,.slider-btn,.drag-button,[class*='slide-verify'],"
        "[class*='slideVerify'],[class*='SlideVerify'],[class*='slider-knob'],"
        "[class*='slider_knob'],[class*='slide_btn'],"
        "[class*='slider'] [class*='btn'],[class*='slider'] [class*='button']",
    ),
    # Nature's CNKI fallback also inspects broad class-name matches. Keep them
    # available, but classify them only when the page has corroborating text,
    # host, or other challenge evidence.
    ("generic_captcha_container", "[class*='captcha']"),
    ("generic_verify_container", "[class*='verify']"),
    ("generic_slider_container", "[id*='slide'],[class*='slider']"),
)


FULL_PAGE_CHALLENGE_MARKERS = (
    "unable to access your content",
    "checking your browser before accessing this content",
    "checking your browser",
    "just a moment",
    "ddos protection",
    "enable javascript and cookies to continue",
)

ROBOT_CHECK_MARKERS = (
    "are you a robot",
    "i am not a robot",
    "i'm not a robot",
    "verify you are human",
    "verify that you are human",
)

ROBOT_CONTEXT_MARKERS = (
    "human verification",
    "bot verification",
    "automated queries",
)

CAPTCHA_PRODUCT_MARKERS = (
    "captcha",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "geetest",
)

CAPTCHA_ACTION_MARKERS = (
    "complete the captcha",
    "complete captcha",
    "enter the captcha",
    "solve the captcha",
    "captcha required",
    "captcha challenge",
    "请输入验证码",
    "完成验证码",
    "图形验证码",
)

SLIDER_CHALLENGE_MARKERS = (
    "drag the slider",
    "slide to verify",
    "slide to unlock",
    "拖动滑块",
    "请按住滑块",
    "请拖动",
    "请滑动",
)

SLIDER_CONTEXT_MARKERS = (
    "slider verification",
    "slider captcha",
    "滑块验证",
    "滑动验证",
    "拼图验证",
)

REQUEST_VERIFICATION_MARKERS = (
    "request verification",
    "验证您是真人",
    "验证你是真人",
)

REQUEST_VERIFICATION_CONTEXT_MARKERS = (
    "security verification",
    "人机验证",
    "安全验证",
)

ACCESS_DENIED_MARKERS = (
    "access denied",
    "you don't have permission",
    "you do not have permission",
    "does not have permission",
    "permission denied",
    "not authorized to access",
    "not authorised to access",
    "no institutional access",
    "access to this page has been denied",
    "access to this resource has been denied",
    "无权访问",
    "权限不足",
    "没有访问权限",
    "没有权限",
    "无全文权限",
)

CNKI_ACCESS_DENIED_MARKERS = (
    "未订购",
    "未购买",
    "余额不足",
    "下载权限",
    "未开通",
    "forbidden",
    "403",
)

CNKI_LOGIN_MARKERS = (
    "登录",
    "统一身份认证",
    "机构登录",
    "校外访问",
    "账号登录",
    "扫码登录",
    "验证码",
)

CNKI_STRONG_LOGIN_MARKERS = (
    "统一身份认证",
    "校外访问",
)

_INSTITUTIONAL_PATH_RE = re.compile(
    r"(?:^|/)(?:authserver|idp|shibboleth(?:\.sso)?|samlsso|wayf|sso|cas)(?:/|$)",
    re.IGNORECASE,
)
_EXACT_DENIED_TITLE_RE = re.compile(
    r"^(?:403(?:\s+(?:forbidden|access denied))?|forbidden|access denied|permission denied)$",
    re.IGNORECASE,
)
_EXPLICIT_403_RE = re.compile(
    r"\b403\s*(?:forbidden|access denied|permission denied|error)\b",
    re.IGNORECASE,
)
_CONTEXTUAL_DOM_TYPES = {
    "generic_captcha_container",
    "generic_slider",
    "generic_slider_container",
    "generic_verify_container",
    "science_direct_verify",
}


def _normal(value: object) -> str:
    return " ".join(str(value or "").replace("\u00a0", " ").split()).strip().lower()


def _first_hits(text: str, markers: Iterable[str], limit: int = 8) -> List[str]:
    hits: List[str] = []
    for marker in markers:
        if re.search(r"[a-z0-9]", marker):
            pattern = r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(marker)
            matched = re.search(pattern, text, re.IGNORECASE) is not None
        else:
            matched = marker in text
        if matched:
            hits.append(marker)
        if len(hits) >= limit:
            break
    return hits


def _unique(values: Iterable[str], limit: int = 8) -> List[str]:
    return list(dict.fromkeys(value for value in values if value))[:limit]


def _parsed_url(url: str):
    try:
        return urlparse(str(url or ""))
    except ValueError:
        return urlparse("")


def _is_cnki_host(host: str) -> bool:
    return _host_matches(host, "cnki.net") or _host_matches(host, "cnki.com.cn")


def _host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _is_sciencedirect_host(host: str) -> bool:
    return _host_matches(host, "sciencedirect.com") or _host_matches(
        host, "sciencedirect.elsevier.com"
    )


def _institutional_login_url(url: str) -> bool:
    parsed = _parsed_url(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = unquote(parsed.path or "/")
    if host in ("carsi.edu", "carsi.edu.cn") or host.endswith(".carsi.edu") or host.endswith(".carsi.edu.cn"):
        return True
    if _INSTITUTIONAL_PATH_RE.search(path):
        return True
    labels = host.split(".")
    return bool(
        labels
        and labels[0] in ("cas", "idp", "sso")
        and re.search(r"(?:^|/)(?:login|auth)(?:/|$)", path, re.IGNORECASE)
    )


def _frame_challenge_hits(frame_urls: Sequence[str]) -> List[str]:
    hits: List[str] = []
    for value in frame_urls:
        parsed = _parsed_url(value)
        host = (parsed.hostname or "").lower().rstrip(".")
        path = unquote(parsed.path or "/").lower()
        if host == "challenges.cloudflare.com" or host.endswith(".challenges.cloudflare.com"):
            hits.append("frame:cloudflare_turnstile")
        elif "turnstile" in path and (host.endswith("cloudflare.com") or host.endswith("cloudflare.net")):
            hits.append("frame:cloudflare_turnstile")
        if any(
            _host_matches(host, domain)
            for domain in ("google.com", "recaptcha.net", "gstatic.com")
        ) and "recaptcha" in path:
            hits.append("frame:recaptcha")
        if _host_matches(host, "hcaptcha.com") and ("captcha" in path or "checkbox" in path):
            hits.append("frame:hcaptcha")
        if _host_matches(host, "geetest.com") and ("captcha" in path or "challenge" in path):
            hits.append("frame:geetest")
        if _host_matches(host, "cstaticdun.126.net") or _host_matches(host, "dun.163.com"):
            hits.append("frame:yidun_slider")
        if _host_matches(host, "aliyun.com") and any(
            marker in path for marker in ("captcha", "nocaptcha", "verify")
        ):
            hits.append("frame:aliyun_slider")
        if _host_matches(host, "dingxiang-inc.com") and "captcha" in path:
            hits.append("frame:dingxiang_slider")
    return _unique(hits)


def _dom_signal_type(signal: str) -> str:
    normalized = _normal(signal)
    ordered_types = sorted(
        (signal_type for signal_type, _selector in NATURE_CHALLENGE_SELECTORS),
        key=len,
        reverse=True,
    )
    for signal_type in ordered_types:
        if signal_type in normalized:
            return signal_type
    return normalized.split(":", 1)[-1]


def _challenge_result(sub_state: str, signals: Iterable[str]) -> Dict[str, object]:
    return {
        "state": "challenge",
        "sub_state": sub_state,
        "signals": _unique(signals),
        "detector": "nature_detection_only",
    }


def detect_nature_page_state(
    url: str,
    title: str,
    body_text: str,
    frame_urls: Optional[Sequence[str]] = None,
    visible_controls: Optional[Sequence[str]] = None,
    dom_signals: Optional[Sequence[str]] = None,
    article_evidence_count: int = 0,
) -> Optional[Dict[str, object]]:
    """Classify Nature-derived page-wall evidence without interacting with it."""
    parsed = _parsed_url(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    title_text = _normal(title)
    body = _normal(body_text)
    controls = " ".join(_normal(value) for value in (visible_controls or ()))
    structural = " ".join((title_text, controls))
    dom = [_normal(value) for value in (dom_signals or ()) if _normal(value)]
    frame_hits = _frame_challenge_hits(frame_urls or ())

    strong_dom: List[str] = []
    contextual_dom: List[str] = []
    for signal in dom:
        if _dom_signal_type(signal) in _CONTEXTUAL_DOM_TYPES:
            contextual_dom.append(signal)
        else:
            strong_dom.append(signal)
    if strong_dom or frame_hits:
        signal_text = " ".join(strong_dom + frame_hits)
        sub_state = "interactive_verification_gate"
        if "cloudflare" in signal_text and "turnstile" not in signal_text:
            sub_state = "full_page_verification_shell"
        if _is_sciencedirect_host(host) and any(token in signal_text for token in ("recaptcha", "robot", "verify")):
            sub_state = "sciencedirect_robot_check"
        return _challenge_result(sub_state, strong_dom + frame_hits)

    full_page_hits = _first_hits(
        structural, FULL_PAGE_CHALLENGE_MARKERS
    ) + _first_hits(body, FULL_PAGE_CHALLENGE_MARKERS)
    if full_page_hits:
        return _challenge_result("full_page_verification_shell", full_page_hits)

    robot_hits = _first_hits(structural, ROBOT_CHECK_MARKERS) + _first_hits(
        body, ROBOT_CHECK_MARKERS
    )
    if article_evidence_count < 2:
        robot_hits += _first_hits(
            structural + " " + body, ROBOT_CONTEXT_MARKERS
        )
    unusual_traffic_gate = "unusual traffic" in (structural + " " + body) and any(
        marker in (structural + " " + body)
        for marker in ("please verify", "verify you are human", "automated queries", "your computer network")
    )
    if robot_hits or unusual_traffic_gate:
        signals = robot_hits or ["unusual traffic + verification context"]
        if _is_sciencedirect_host(host):
            sub_state = "sciencedirect_robot_check"
        elif unusual_traffic_gate and not robot_hits:
            sub_state = "full_page_verification_shell"
        else:
            sub_state = "interactive_verification_gate"
        return _challenge_result(sub_state, signals)

    slider_hits = _first_hits(
        structural, SLIDER_CHALLENGE_MARKERS
    ) + _first_hits(body, SLIDER_CHALLENGE_MARKERS)
    if article_evidence_count < 2:
        slider_hits += _first_hits(
            structural + " " + body, SLIDER_CONTEXT_MARKERS
        )
    if slider_hits:
        return _challenge_result("interactive_verification_gate", slider_hits)

    request_hits = _first_hits(
        structural, REQUEST_VERIFICATION_MARKERS
    ) + _first_hits(body, REQUEST_VERIFICATION_MARKERS)
    if article_evidence_count < 2:
        request_hits += _first_hits(
            structural + " " + body, REQUEST_VERIFICATION_CONTEXT_MARKERS
        )
    if request_hits:
        sub_state = (
            "static_request_verification_page"
            if "request verification" in request_hits
            else "interactive_verification_gate"
        )
        return _challenge_result(sub_state, request_hits)

    action_hits = _first_hits(structural, CAPTCHA_ACTION_MARKERS) + _first_hits(body, CAPTCHA_ACTION_MARKERS)
    product_hits: List[str] = []
    if article_evidence_count < 2:
        product_hits = _first_hits(structural, CAPTCHA_PRODUCT_MARKERS) + _first_hits(body, CAPTCHA_PRODUCT_MARKERS)
    challenge_text = structural + " " + body
    cloudflare_pair = "cloudflare" in challenge_text and (
        any(
            marker in challenge_text
            for marker in ("ray id", "ddos", "checking your browser")
        )
        or (article_evidence_count < 2 and "challenge" in challenge_text)
    )
    contextual_ok = bool(
        contextual_dom
        and (
            action_hits
            or product_hits
            or slider_hits
            or _is_cnki_host(host)
            or _is_sciencedirect_host(host)
            or article_evidence_count < 2
        )
    )
    if action_hits or product_hits or cloudflare_pair or contextual_ok:
        signals = action_hits + product_hits
        if cloudflare_pair:
            signals.append("cloudflare + challenge metadata")
        signals.extend(contextual_dom)
        sub_state = "sciencedirect_robot_check" if _is_sciencedirect_host(host) else "interactive_verification_gate"
        return _challenge_result(sub_state, signals)

    combined = " ".join((title_text, body, controls))
    denied: List[str] = []
    if _EXACT_DENIED_TITLE_RE.fullmatch(title_text):
        denied.append(title_text)
    denied.extend(_first_hits(combined, ACCESS_DENIED_MARKERS))
    if _EXPLICIT_403_RE.search(combined):
        denied.append("403 access denial")
    cnki_denied = (
        _first_hits(combined, CNKI_ACCESS_DENIED_MARKERS)
        if _is_cnki_host(host)
        else []
    )
    denied.extend(cnki_denied)
    strong_cnki_denied = [
        marker for marker in cnki_denied if marker not in ("forbidden", "403")
    ]
    strong_denied = [
        marker
        for marker in denied
        if marker
        not in ("access denied", "permission denied", "forbidden", "403")
    ]
    if denied and (
        article_evidence_count < 2
        or _EXACT_DENIED_TITLE_RE.fullmatch(title_text)
        or bool(strong_denied)
        or bool(strong_cnki_denied)
    ):
        return {
            "state": "access_denied",
            "sub_state": "publisher_or_institution_denied",
            "signals": _unique(denied),
            "detector": "nature_detection_only",
        }

    if _institutional_login_url(url):
        return {
            "state": "login",
            "sub_state": "institutional_handoff",
            "signals": ["institutional_login_url"],
            "detector": "nature_detection_only",
        }

    cnki_login = _first_hits(combined, CNKI_LOGIN_MARKERS)
    strong_cnki_login = _first_hits(combined, CNKI_STRONG_LOGIN_MARKERS)
    if cnki_login and (article_evidence_count < 2 or strong_cnki_login):
        return {
            "state": "login",
            "sub_state": "cnki_or_institution_login",
            "signals": _unique(strong_cnki_login or cnki_login),
            "detector": "nature_detection_only",
        }
    return None


__all__ = ["NATURE_CHALLENGE_SELECTORS", "detect_nature_page_state"]
