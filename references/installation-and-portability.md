# Installation and portability

The launcher requires Python 3.8+. For `playwright-batch`, it first probes `PAPER_DOWNLOAD_PLAYWRIGHT_PYTHON`; on this computer the default is `F:\\Anaconda\\envs\\mine\\python.exe`. It reuses an installed Playwright runtime only when the package version is exactly the pinned `1.48.0` and its Chromium executable is available. If the managed runtime contains another Playwright version, normal setup reinstalls the pinned version before checking its matching Chromium; `--no-install` reports the mismatch without changing it. On a new computer, or if the preferred probe fails, the launcher creates an isolated runtime, installs pinned dependencies, and runs `python -m playwright install chromium` into a private runtime path. This is the only browser download performed by the Skill; it never installs or alters system Edge.

The launcher detects installed browser executables by file presence and does not launch them during dependency probing. The fused login/session-transfer workflow specifically requires Microsoft Edge for the first login or later credential refresh; `login-open` launches it with a workspace-owned profile under `_private_runtime` because current Edge rejects remote debugging on its default user-data directory. After a successful batch, the private Chromium session may stay warm so later DOI batches can reconnect directly with `--reuse-private-chromium-session` instead of reopening Edge. Legacy manual commands may still detect another normal browser. The Skill does not install Selenium, WebDriver, Computer Use, or system packages. If Edge is missing, browser-session startup fails clearly; system-browser installation remains an explicit user/system-administrator action.

Use `--no-install` or `PAPER_DOWNLOAD_NO_INSTALL=1` for detection-only operation. An already complete managed runtime and matching Chromium are reused under `--no-install`; missing assets are never downloaded in that mode. `fused-batch`, `playwright-batch`, and `parallel-playwright-batch` share the same Playwright dependency decision.

Canonical body: `E:\codex-skill\skills\paper-download`.

Discovery route: `E:\codex\skills\paper-download`, as one per-Skill Junction/symbolic link. Update only the canonical body and verify route target plus `SKILL.md` hashes.

Transfer only `SKILL.md`, `agents`, `assets`, `references`, and `scripts`. Exclude runtimes, browsers, drivers, profiles, Cookies, Local State, Login Data, PDFs, downloads, workspaces, screenshots/HTML, locks, and caches.
