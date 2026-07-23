from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, Dict, Mapping

from .util import atomic_write_json, read_json, resolve_within


def skill_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_config_path() -> Path:
    return skill_root() / "assets" / "default_config.json"


def deep_merge(base: Dict[str, Any], override: Mapping[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def load_config(workspace: Path, explicit_path: Path = None) -> Dict[str, Any]:
    base = read_json(default_config_path(), {})
    workspace_path = workspace / "config.json"
    if explicit_path is not None and not explicit_path.is_file():
        raise FileNotFoundError(str(explicit_path))
    override_path = explicit_path or workspace_path
    override = read_json(override_path, {}) if override_path.exists() else {}
    config = deep_merge(base, override)
    if config.get("policy", {}).get("browser_control_mode") in (
        "manual_visible_browser",
        "visible_coordinate_clicks",
        "playwright_dom_real_clicks",
    ):
        config["policy"]["browser_control_mode"] = "edge_login_playwright_managed_chromium_batch"
        config["policy"]["direct_url_downloads"] = False
    validate_config(config)
    return config


def ensure_workspace_config(workspace: Path) -> Path:
    path = workspace / "config.json"
    if not path.exists():
        atomic_write_json(path, read_json(default_config_path(), {}))
    return path


def validate_config(config: Mapping[str, Any]) -> None:
    allowed_keys = {
        "schema_version": None,
        "download": {"timeout_seconds", "trust_env", "max_attempts", "min_pdf_bytes", "max_pdf_candidates", "max_pdf_bytes", "max_browser_memory_pdf_bytes", "max_html_bytes", "delay_seconds", "user_agent"},
        "browser": {
            "headless",
            "channel",
            "executable_path",
            "profile_dir",
            "navigation_timeout_ms",
            "record_timeout_seconds",
            "manual_wait_seconds",
            "ui_scan_timeout_seconds",
            "click_settle_ms",
            "download_stable_polls",
            "min_target_score",
                "score_margin",
                "screenshot_on_decision",
                "parallel_batch_size",
                "challenge_check_seconds",
                "retain_private_chromium",
        },
        "oa_sources": {"enabled", "crossref", "europe_pmc", "openalex", "unpaywall", "openalex_api_key_env", "unpaywall_email_env"},
        "paths": {"pdf_dir", "debug_dir", "registry_roots"},
        "artifacts": {"enabled", "save_html", "save_screenshot", "body_excerpt_chars"},
        "throttle": {"elsevier_max_per_60_minutes", "default_max_per_60_minutes"},
        "policy": {
            "authorized_access_only",
            "manual_challenge_only",
            "auto_verification_before_handoff",
            "challenge_auto_attempts",
            "browser_control_mode",
            "direct_url_downloads",
            "never_log_cookie_values",
            "allow_profile_seed",
        },
    }
    unknown_top = set(config) - set(allowed_keys)
    if unknown_top:
        raise ValueError("Unknown config keys: %s" % ",".join(sorted(unknown_top)))
    for section, allowed in allowed_keys.items():
        if allowed is None:
            continue
        value = config.get(section)
        if not isinstance(value, Mapping):
            raise ValueError("Config section %s must be an object" % section)
        unknown = set(value) - allowed
        if unknown:
            raise ValueError("Unknown %s config keys: %s" % (section, ",".join(sorted(unknown))))
    if config.get("schema_version") != 1:
        raise ValueError("Unsupported config schema_version")
    policy = config.get("policy", {})
    if policy.get("authorized_access_only") is not True:
        raise ValueError("policy.authorized_access_only must remain true")
    if not isinstance(policy.get("manual_challenge_only"), bool):
        raise ValueError("policy.manual_challenge_only must be boolean")
    if not isinstance(policy.get("auto_verification_before_handoff", False), bool):
        raise ValueError("policy.auto_verification_before_handoff must be boolean")
    auto_attempts = policy.get("challenge_auto_attempts", 0)
    if not isinstance(auto_attempts, int) or isinstance(auto_attempts, bool) or auto_attempts < 0 or auto_attempts > 2:
        raise ValueError("policy.challenge_auto_attempts must be an integer between 0 and 2")
    if policy.get("manual_challenge_only") and policy.get("auto_verification_before_handoff"):
        raise ValueError("policy.manual_challenge_only conflicts with auto_verification_before_handoff")
    allowed_modes = {"normal_edge_uia_sendinput", "edge_login_playwright_managed_chromium_batch"}
    if policy.get("browser_control_mode") not in allowed_modes:
        raise ValueError("policy.browser_control_mode must remain an approved browser-control mode")
    if policy.get("direct_url_downloads") is not False:
        raise ValueError("policy.direct_url_downloads must remain false for browser records; the public/OA pass is separate")
    if policy.get("never_log_cookie_values") is not True:
        raise ValueError("policy.never_log_cookie_values must remain true")
    if not isinstance(policy.get("allow_profile_seed"), bool):
        raise ValueError("policy.allow_profile_seed must be boolean")
    download = config.get("download", {})
    user_agent = download.get("user_agent")
    if not isinstance(user_agent, str) or not user_agent.strip() or len(user_agent) > 512 or any(character in user_agent for character in ("\r", "\n")):
        raise ValueError("download.user_agent must be a non-empty single-line string up to 512 characters")

    def bounded_int(section: Mapping[str, Any], key: str, minimum: int, maximum: int) -> int:
        raw = section.get(key)
        if not isinstance(raw, int) or isinstance(raw, bool):
            raise ValueError("%s must be an integer" % key)
        value = raw
        if value < minimum or value > maximum:
            raise ValueError("%s must be between %s and %s" % (key, minimum, maximum))
        return value

    timeout_raw = download.get("timeout_seconds", 0)
    if not isinstance(timeout_raw, (int, float)) or isinstance(timeout_raw, bool):
        raise ValueError("download.timeout_seconds must be numeric")
    timeout = float(timeout_raw)
    if not math.isfinite(timeout) or timeout < 1 or timeout > 300:
        raise ValueError("download.timeout_seconds must be between 1 and 300")
    bounded_int(download, "max_attempts", 1, 10)
    min_pdf = bounded_int(download, "min_pdf_bytes", 128, 10 * 1024 * 1024)
    max_pdf = bounded_int(download, "max_pdf_bytes", 1024 * 1024, 512 * 1024 * 1024)
    browser_memory = bounded_int(download, "max_browser_memory_pdf_bytes", min_pdf, 128 * 1024 * 1024)
    if min_pdf > max_pdf or browser_memory > max_pdf:
        raise ValueError("PDF byte limits must satisfy min <= browser_memory <= max")
    bounded_int(download, "max_html_bytes", 1024, 10 * 1024 * 1024)
    bounded_int(download, "max_pdf_candidates", 1, 50)
    delays = download.get("delay_seconds", [])
    if not isinstance(delays, list) or len(delays) != 2:
        raise ValueError("download.delay_seconds must be a two-number list")
    if any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in delays):
        raise ValueError("download.delay_seconds values must be numeric")
    delay_low, delay_high = float(delays[0]), float(delays[1])
    if not math.isfinite(delay_low) or not math.isfinite(delay_high) or delay_low < 0 or delay_high < delay_low or delay_high > 60:
        raise ValueError("download.delay_seconds must satisfy 0 <= low <= high <= 60")
    if download.get("trust_env", False) is not False:
        raise ValueError("download.trust_env must remain false to avoid implicit proxy routing")
    browser = config.get("browser", {})
    if browser.get("headless") is not False:
        raise ValueError("browser.headless must remain false because UIA coordinate clicks require a visible interactive desktop")
    if str(browser.get("executable_path", "") or "").strip():
        raise ValueError("browser.executable_path is disabled; use the detected installed Edge/Chrome browser")
    channel = str(browser.get("channel", "") or "").strip().lower()
    if channel not in ("", "chromium", "chrome", "chrome-beta", "chrome-dev", "msedge", "msedge-beta", "msedge-dev"):
        raise ValueError("browser.channel is not an allowed Chromium-family label")
    bounded_int(browser, "navigation_timeout_ms", 1000, 300000)
    bounded_int(browser, "record_timeout_seconds", 1, 3600)
    bounded_int(browser, "manual_wait_seconds", 1, 7200)
    bounded_int(browser, "ui_scan_timeout_seconds", 1, 300)
    bounded_int(browser, "click_settle_ms", 100, 10000)
    bounded_int(browser, "download_stable_polls", 1, 10)
    bounded_int(browser, "min_target_score", 100, 1000)
    bounded_int(browser, "score_margin", 0, 500)
    bounded_int(browser, "parallel_batch_size", 1, 5)
    challenge_checks = browser.get("challenge_check_seconds")
    if not isinstance(challenge_checks, list) or len(challenge_checks) not in (1, 2):
        raise ValueError("browser.challenge_check_seconds must contain one or two checkpoints")
    normalized_checks = [
        bounded_int({"value": value}, "value", 1, 3600 if index == 0 else 7200)
        for index, value in enumerate(challenge_checks)
    ]
    if any(current >= following for current, following in zip(normalized_checks, normalized_checks[1:])):
        raise ValueError("browser.challenge_check_seconds must be strictly increasing")
    if not isinstance(browser.get("screenshot_on_decision"), bool):
        raise ValueError("browser.screenshot_on_decision must be boolean")
    if not isinstance(browser.get("retain_private_chromium", False), bool):
        raise ValueError("browser.retain_private_chromium must be boolean")
    profile_dir = Path(str(browser.get("profile_dir", "")))
    if not str(profile_dir) or profile_dir.is_absolute() or ".." in profile_dir.parts or profile_dir.parts[:1] != ("_private_runtime",):
        raise ValueError("browser.profile_dir must be a relative path under _private_runtime")
    oa = config.get("oa_sources", {})
    for key in ("enabled", "crossref", "europe_pmc", "openalex", "unpaywall"):
        if not isinstance(oa.get(key), bool):
            raise ValueError("oa_sources.%s must be boolean" % key)
    if str(oa.get("openalex_api_key_env", "OPENALEX_API_KEY")) != "OPENALEX_API_KEY":
        raise ValueError("oa_sources.openalex_api_key_env must be OPENALEX_API_KEY")
    if str(oa.get("unpaywall_email_env", "UNPAYWALL_EMAIL")) != "UNPAYWALL_EMAIL":
        raise ValueError("oa_sources.unpaywall_email_env must be UNPAYWALL_EMAIL")
    paths = config.get("paths", {})
    local_paths = {}
    for key in ("pdf_dir", "debug_dir"):
        path = Path(str(paths.get(key, "")))
        if not str(path) or str(path) == "." or path.is_absolute() or ".." in path.parts:
            raise ValueError("paths.%s must be a non-empty relative subdirectory" % key)
        local_paths[key] = path
    def overlaps(first: Path, second: Path) -> bool:
        first_parts = first.parts
        second_parts = second.parts
        return first_parts == second_parts[: len(first_parts)] or second_parts == first_parts[: len(second_parts)]

    if overlaps(local_paths["pdf_dir"], local_paths["debug_dir"]):
        raise ValueError("paths.pdf_dir and paths.debug_dir must not overlap")
    if local_paths["debug_dir"].parts[:1] != ("_private_runtime",):
        raise ValueError("paths.debug_dir must stay under _private_runtime")
    if local_paths["pdf_dir"].parts[:1] == ("_private_runtime",):
        raise ValueError("paths.pdf_dir must stay outside _private_runtime")
    if overlaps(profile_dir, local_paths["pdf_dir"]) or overlaps(profile_dir, local_paths["debug_dir"]):
        raise ValueError("browser.profile_dir must not overlap PDF or artifact directories")
    registry_roots = paths.get("registry_roots", [])
    if not isinstance(registry_roots, list):
        raise ValueError("paths.registry_roots must be a list")
    for raw in registry_roots:
        text = str(raw)
        if not text or text.startswith(("\\\\", "//")):
            raise ValueError("paths.registry_roots entries must be non-empty local paths")
    artifacts = config.get("artifacts", {})
    for key in ("enabled", "save_html", "save_screenshot"):
        if not isinstance(artifacts.get(key), bool):
            raise ValueError("artifacts.%s must be boolean" % key)
    bounded_int(artifacts, "body_excerpt_chars", 0, 100000)
    throttle = config.get("throttle", {})
    bounded_int(throttle, "elsevier_max_per_60_minutes", 0, 1000)
    bounded_int(throttle, "default_max_per_60_minutes", 0, 1000)


def configured_path(workspace: Path, config: Mapping[str, Any], key: str) -> Path:
    relative = str(config.get("paths", {}).get(key, ""))
    if not relative:
        raise ValueError("Missing paths.%s" % key)
    return resolve_within(workspace, relative)
