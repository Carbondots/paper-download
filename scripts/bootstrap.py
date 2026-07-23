from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import venv
from pathlib import Path


def venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def main() -> int:
    parser = argparse.ArgumentParser(description="Create an isolated environment for paper-download")
    parser.add_argument("--venv", type=Path, required=True, help="Target virtual environment directory")
    parser.add_argument("--with-ui", action="store_true", help="Install pinned UIA/screenshot packages for ordinary visible clicks")
    parser.add_argument("--with-browser", action="store_true", help="Compatibility alias for --with-ui; installs neither system browser nor driver")
    parser.add_argument("--with-system-deps", action="store_true", help="Unsupported compatibility option; install OS dependencies separately")
    args = parser.parse_args()
    if args.with_system_deps:
        parser.error("OS dependency installation is not performed by bootstrap.py")
    if sys.version_info < (3, 8):
        parser.error("paper-download requires Python 3.8 or newer")
    target = args.venv.expanduser().resolve()
    requirements = Path(__file__).resolve().with_name("requirements.txt")
    if not target.exists():
        venv.EnvBuilder(with_pip=True, clear=False).create(str(target))
    python = venv_python(target)
    subprocess.run([str(python), "-m", "pip", "install", "--upgrade", "pip"], check=True)
    subprocess.run([str(python), "-m", "pip", "install", "-r", str(requirements)], check=True)
    if args.with_ui or args.with_browser:
        visible_requirements = Path(__file__).resolve().with_name("requirements-visible.txt")
        subprocess.run([str(python), "-m", "pip", "install", "-r", str(visible_requirements)], check=True)
    print(
        json.dumps(
            {
                "venv": str(target),
                "python": str(python),
                "browser_installed": False,
                "ui_dependencies_installed": bool(args.with_ui or args.with_browser),
                "browser_mode": "edge_login_playwright_managed_chromium_batch",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
