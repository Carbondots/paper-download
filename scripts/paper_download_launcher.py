from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import venv
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional


SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
CORE_REQUIREMENTS = SCRIPT_DIR / "requirements.txt"
VISIBLE_REQUIREMENTS = SCRIPT_DIR / "requirements-visible.txt"
PLAYWRIGHT_REQUIREMENTS = SCRIPT_DIR / "requirements-playwright.txt"
MAIN_SCRIPT = SCRIPT_DIR / "paper_download.py"
MINIMUM_PYTHON = (3, 8)
REQUIRED_PLAYWRIGHT_VERSION = "1.48.0"
SETUP_LOCK_STALE_SECONDS = 3600
SETUP_LOCK_TIMEOUT_SECONDS = 900


class SetupError(RuntimeError):
    pass


def _utf8_environment(source: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    environment = dict(source or os.environ)
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment


def _venv_python(runtime: Path) -> Path:
    if os.name == "nt":
        return runtime / "Scripts" / "python.exe"
    return runtime / "bin" / "python"


def _runtime_candidates(explicit: Optional[Path] = None) -> List[Path]:
    tag = "visible-click-py%s%s" % (sys.version_info.major, sys.version_info.minor)
    if explicit is not None:
        return [explicit.expanduser().resolve()]
    configured = os.environ.get("PAPER_DOWNLOAD_RUNTIME", "").strip()
    if configured:
        return [Path(configured).expanduser().resolve()]
    candidates = [(SKILL_ROOT.parent / ".paper-download-runtime" / tag).resolve()]
    if os.name == "nt" and os.environ.get("LOCALAPPDATA"):
        candidates.append((Path(os.environ["LOCALAPPDATA"]) / "paper-download" / "runtime" / tag).resolve())
    else:
        candidates.append((Path.home() / ".cache" / "paper-download" / "runtime" / tag).resolve())
    return candidates


def choose_runtime(explicit: Optional[Path] = None) -> Path:
    errors = []
    for candidate in _runtime_candidates(explicit):
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            if not os.access(str(candidate.parent), os.W_OK):
                raise PermissionError("parent is not writable")
            return candidate
        except OSError as exc:
            errors.append("%s: %s" % (candidate, exc))
    raise SetupError("No writable isolated runtime location: %s" % "; ".join(errors))


def _mine_playwright_python() -> Optional[Path]:
    configured = os.environ.get("PAPER_DOWNLOAD_PLAYWRIGHT_PYTHON", "").strip()
    candidates = [Path(configured)] if configured else []
    if os.name == "nt":
        candidates.append(Path(r"F:\Anaconda\envs\mine\python.exe"))
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if resolved.is_file():
            return resolved
    return None


def _playwright_browser_ready(python: Path, environment: Mapping[str, str]) -> bool:
    code = (
        "from pathlib import Path; from playwright.sync_api import sync_playwright; "
        "p=sync_playwright().start(); path=Path(p.chromium.executable_path); p.stop(); print(int(path.is_file()))"
    )
    process = subprocess.run(
        [str(python), "-X", "utf8", "-c", code],
        env=dict(environment),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    return process.returncode == 0 and process.stdout.strip().splitlines()[-1:] == ["1"]


def browser_path_for(runtime: Path) -> Path:
    configured = os.environ.get("PAPER_DOWNLOAD_BROWSERS_PATH", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (runtime / "browsers").resolve()


def _option_value(arguments: Iterable[str], name: str, default: str = "") -> str:
    values = list(arguments)
    for index, value in enumerate(values):
        if value == name and index + 1 < len(values):
            return values[index + 1]
        prefix = name + "="
        if value.startswith(prefix):
            return value[len(prefix) :]
    return default


def command_name(arguments: Iterable[str]) -> str:
    for value in arguments:
        if value and not value.startswith("-"):
            return value
    return ""


def needs_openpyxl(arguments: Iterable[str], setup_only: bool = False) -> bool:
    if setup_only:
        return True
    input_value = _option_value(arguments, "--input", "")
    return Path(input_value).suffix.lower() in (".xlsx", ".xlsm") if input_value else False


def browser_required(arguments: Iterable[str], mode: str = "auto", setup_only: bool = False) -> bool:
    if mode == "never":
        return False
    if mode == "always" or setup_only:
        return True
    return command_name(arguments) in {
        "doctor",
        "browser",
        "manual-assist",
        "run",
        "monitor",
        "visible-click",
        "playwright-batch",
        "parallel-playwright-batch",
        "fused-batch",
    }


def playwright_required(arguments: Iterable[str], setup_only: bool = False) -> bool:
    if setup_only:
        return True
    return command_name(arguments) in {"playwright-batch", "parallel-playwright-batch", "fused-batch"}


def visible_click_required(arguments: Iterable[str], setup_only: bool = False) -> bool:
    if setup_only:
        # Setup-only prepares the canonical Playwright workflow.  Legacy UIA
        # dependencies are installed only when a legacy visible-click command
        # is actually requested.
        return False
    return command_name(arguments) in {"browser", "manual-assist", "run", "monitor", "visible-click"}


def _runtime_report(python: Path, environment: Mapping[str, str]) -> Dict[str, Any]:
    code = r'''
import importlib.util
import json
import os
from pathlib import Path
try:
    from importlib.metadata import version as package_version
except ImportError:
    from importlib_metadata import version as package_version

packages = {name: bool(importlib.util.find_spec(name)) for name in ("requests", "openpyxl", "pywinauto", "PIL", "playwright")}
versions = {}
for name in packages:
    if packages[name]:
        try:
            versions[name] = package_version(name)
        except Exception:
            versions[name] = ""
candidates = []
if os.name == "nt":
    candidates.extend([
        os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe"),
        os.path.expandvars(r"%ProgramFiles%\Google\Chrome\Application\chrome.exe"),
        os.path.expandvars(r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"),
    ])
path = next((str(Path(value).resolve()) for value in candidates if Path(value).is_file()), "")
browser = {"exists": bool(path), "path": path, "error": "", "source": "normal_system_browser"}
print(json.dumps({"packages": packages, "versions": versions, "browser": browser}))
'''
    process = subprocess.run(
        [str(python), "-X", "utf8", "-c", code],
        env=dict(environment),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if process.returncode != 0:
        return {
            "packages": {"requests": False, "openpyxl": False, "pywinauto": False, "PIL": False, "playwright": False},
            "versions": {},
            "browser": {"exists": False, "path": "", "error": process.stderr[-500:]},
        }
    try:
        return json.loads(process.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise SetupError("Dependency probe returned invalid JSON: %s" % exc)


def _ready(
    report: Mapping[str, Any],
    require_openpyxl: bool,
    require_browser: bool,
    require_playwright: bool = False,
    require_visible: bool = False,
) -> bool:
    packages = report.get("packages", {})
    if not packages.get("requests"):
        return False
    if require_openpyxl and not packages.get("openpyxl"):
        return False
    if require_visible and (not packages.get("pywinauto") or not packages.get("PIL")):
        return False
    if require_browser and not report.get("browser", {}).get("exists"):
        return False
    if require_playwright and not packages.get("playwright"):
        return False
    if require_playwright and report.get("versions", {}).get("playwright") != REQUIRED_PLAYWRIGHT_VERSION:
        return False
    return True


def _activate_browser_environment(environment: Dict[str, str], report: Mapping[str, Any], playwright_browsers: Optional[Path] = None) -> None:
    environment.pop("PAPER_DOWNLOAD_SYSTEM_BROWSER_CHANNEL", None)
    if playwright_browsers is None:
        environment.pop("PLAYWRIGHT_BROWSERS_PATH", None)
    else:
        environment["PLAYWRIGHT_BROWSERS_PATH"] = str(playwright_browsers)


def _install_playwright_chromium(python: Path, environment: Dict[str, str], runtime: Path) -> None:
    browser_root = runtime / "playwright-browsers"
    browser_root.mkdir(parents=True, exist_ok=True)
    environment["PLAYWRIGHT_BROWSERS_PATH"] = str(browser_root)
    _run_setup([str(python), "-m", "playwright", "install", "chromium"], environment, "installing Playwright managed Chromium")


@contextmanager
def setup_lock(path: Path):
    deadline = time.monotonic() + SETUP_LOCK_TIMEOUT_SECONDS
    descriptor = None
    while descriptor is None:
        try:
            descriptor = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(descriptor, ("pid=%s\ntime=%s\n" % (os.getpid(), int(time.time()))).encode("ascii"))
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime > SETUP_LOCK_STALE_SECONDS:
                    path.unlink()
                    continue
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise SetupError("Timed out waiting for dependency setup lock: %s" % path)
            time.sleep(0.25)
    try:
        yield
    finally:
        if descriptor is not None:
            os.close(descriptor)
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _run_setup(command: List[str], environment: Mapping[str, str], label: str) -> None:
    print("[paper-download setup] %s" % label, file=sys.stderr, flush=True)
    process = subprocess.run(command, env=dict(environment), stdout=sys.stderr, stderr=sys.stderr)
    if process.returncode != 0:
        raise SetupError("%s failed with exit code %s" % (label, process.returncode))


def ensure_managed_runtime(
    runtime: Path,
    require_openpyxl: bool,
    require_browser: bool,
    require_playwright: bool,
    require_visible: bool,
    allow_install: bool,
) -> Dict[str, Any]:
    python = _venv_python(runtime)
    environment = _utf8_environment()
    lock = runtime.parent / (runtime.name + ".setup.lock")
    with setup_lock(lock):
        if not python.is_file():
            if not allow_install:
                raise SetupError("Isolated runtime is missing and automatic installation is disabled: %s" % runtime)
            print("[paper-download setup] creating isolated Python environment at %s" % runtime, file=sys.stderr, flush=True)
            venv.EnvBuilder(with_pip=True, clear=False).create(str(runtime))
        report = _runtime_report(python, environment)
        packages = report.get("packages", {})
        core_missing = not packages.get("requests") or (require_openpyxl and not packages.get("openpyxl"))
        if core_missing:
            if not allow_install:
                raise SetupError("Core Python dependencies are missing and automatic installation is disabled")
            _run_setup(
                [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(CORE_REQUIREMENTS)],
                environment,
                "installing pinned core dependencies",
            )
            report = _runtime_report(python, environment)
        packages = report.get("packages", {})
        visible_missing = require_visible and (not packages.get("pywinauto") or not packages.get("PIL"))
        if visible_missing:
            if not allow_install:
                raise SetupError("Visible-click UI dependencies are missing and automatic installation is disabled")
            _run_setup(
                [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(VISIBLE_REQUIREMENTS)],
                environment,
                "installing pinned Windows UIA/screenshot dependencies",
            )
            report = _runtime_report(python, environment)
        packages = report.get("packages", {})
        playwright_version = str(report.get("versions", {}).get("playwright", ""))
        playwright_incompatible = require_playwright and (
            not packages.get("playwright")
            or playwright_version != REQUIRED_PLAYWRIGHT_VERSION
        )
        if playwright_incompatible:
            if not allow_install:
                raise SetupError(
                    "Playwright %s is required but the managed runtime has %s; automatic installation is disabled"
                    % (REQUIRED_PLAYWRIGHT_VERSION, playwright_version or "no installed version")
                )
            _run_setup(
                [str(python), "-m", "pip", "install", "--disable-pip-version-check", "-r", str(PLAYWRIGHT_REQUIREMENTS)],
                environment,
                "installing compatible pinned Playwright dependencies",
            )
            report = _runtime_report(python, environment)
        if require_playwright:
            environment["PLAYWRIGHT_BROWSERS_PATH"] = str((runtime / "playwright-browsers").resolve())
            if not _playwright_browser_ready(python, environment):
                if not allow_install:
                    raise SetupError("Playwright Chromium is missing and installation is disabled by --no-install")
                _install_playwright_chromium(python, environment, runtime)
        if not _ready(report, require_openpyxl, require_browser, require_playwright, require_visible):
            raise SetupError("Managed runtime did not pass dependency verification: %s" % json.dumps(report, ensure_ascii=False))
        _activate_browser_environment(environment, report, runtime / "playwright-browsers" if require_playwright else None)
    return {
        "python": str(python),
        "runtime": str(runtime),
        "managed": True,
        "browser_path": report.get("browser", {}).get("path", ""),
        "environment": environment,
        "report": report,
    }


def resolve_runtime(
    forwarded: List[str],
    explicit_runtime: Optional[Path],
    browser_mode: str,
    setup_only: bool,
    allow_install: bool,
) -> Dict[str, Any]:
    if sys.version_info < MINIMUM_PYTHON:
        raise SetupError("A Python 3.8+ interpreter is required to start dependency setup")
    require_openpyxl = needs_openpyxl(forwarded, setup_only=setup_only)
    require_browser = browser_required(forwarded, mode=browser_mode, setup_only=setup_only)
    require_playwright = playwright_required(forwarded, setup_only=setup_only)
    require_visible = visible_click_required(forwarded, setup_only=setup_only)
    current_environment = _utf8_environment()
    current_report = _runtime_report(Path(sys.executable), current_environment)
    if require_playwright:
        mine_python = _mine_playwright_python()
        if mine_python is not None:
            mine_report = _runtime_report(mine_python, current_environment)
            if _ready(mine_report, require_openpyxl, require_browser, True, require_visible) and _playwright_browser_ready(
                mine_python, current_environment
            ):
                _activate_browser_environment(current_environment, mine_report)
                return {
                    "python": str(mine_python),
                    "runtime": "mine-playwright",
                    "managed": False,
                    "browser_path": mine_report.get("browser", {}).get("path", ""),
                    "environment": current_environment,
                    "report": mine_report,
                }
    if explicit_runtime is None and not require_playwright and _ready(
        current_report, require_openpyxl, require_browser, require_playwright, require_visible
    ):
        _activate_browser_environment(current_environment, current_report)
        return {
            "python": str(Path(sys.executable).resolve()),
            "runtime": "current",
            "managed": False,
            "browser_path": current_report.get("browser", {}).get("path", ""),
            "environment": current_environment,
            "report": current_report,
        }
    runtime = choose_runtime(explicit_runtime)
    return ensure_managed_runtime(runtime, require_openpyxl, require_browser, require_playwright, require_visible, allow_install)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        add_help=False,
        description="Self-configuring launcher for paper-download",
    )
    parser.add_argument("--runtime", type=Path, help="Managed venv path; defaults beside the skill")
    parser.add_argument(
        "--ensure-browser",
        choices=("auto", "always", "never"),
        default="auto",
        help="Install/verify dependencies; playwright-batch first reuses PAPER_DOWNLOAD_PLAYWRIGHT_PYTHON or F:\\Anaconda\\envs\\mine, then downloads a matching private Chromium only if needed",
    )
    parser.add_argument("--no-install", action="store_true", help="Detect only; fail instead of downloading missing dependencies")
    parser.add_argument("--setup-only", action="store_true", help="Prepare and verify the full runtime without running a DOI command")
    parser.add_argument("--launcher-help", action="store_true", help="Show launcher options")
    return parser


def main() -> int:
    parser = build_parser()
    options, forwarded = parser.parse_known_args()
    if forwarded and forwarded[0] == "--":
        forwarded = forwarded[1:]
    if options.launcher_help:
        parser.print_help()
        return 0
    if not forwarded and not options.setup_only:
        forwarded = ["--help"]
    allow_install = not options.no_install and os.environ.get("PAPER_DOWNLOAD_NO_INSTALL", "").strip() not in ("1", "true", "yes")
    try:
        runtime = resolve_runtime(
            forwarded,
            options.runtime,
            options.ensure_browser,
            options.setup_only,
            allow_install,
        )
        public = {key: value for key, value in runtime.items() if key != "environment"}
        if options.setup_only:
            print(json.dumps({"setup": public}, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        command = [runtime["python"], "-X", "utf8", str(MAIN_SCRIPT)] + forwarded
        return subprocess.run(command, env=runtime["environment"]).returncode
    except KeyboardInterrupt:
        print(json.dumps({"error": "interrupted"}, ensure_ascii=False), file=sys.stderr)
        return 130
    except Exception as exc:
        print(
            json.dumps(
                {"error": type(exc).__name__, "detail": str(exc), "automatic_install": allow_install},
                ensure_ascii=False,
                indent=2,
            ),
            file=sys.stderr,
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
