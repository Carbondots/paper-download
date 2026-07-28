# Authentication and session boundary

The user performs credential entry, OTP, institution selection, and every complex or unresolved challenge verification in a normal browser. Except for Elsevier, the Skill may first make at most two bounded attempts on a simple visible Continue/Verify button, checkbox-style robot check, or unambiguous visible slider. After the page is an ordinary article/PDF state, the Skill performs repetitive Cookie/PDF/viewer-download actions.

After `已登录`, the human-facing login audit records only publisher names and confirmation time. Technical session-ownership state may also record the workspace session ID, browser PID and creation marker, profile fingerprint, loopback endpoint, and owned target IDs; none of these may contain credentials or Cookie values. Never request or log passwords, OTPs, cookie values, or authorization tokens.

For the default live-session transfer into private Playwright Chromium:

- let `login-open` start installed Edge with a workspace-owned user-data root under `_private_runtime`, `--profile-directory=<alias>`, and a random loopback debugging port from the beginning;
- reject the system default Edge user-data root because current Edge does not expose remote debugging there;
- keep that exact Edge process open after login and bind `login-confirm` to its session ID, PID, process creation marker, profile fingerprint, and bare `127.0.0.1` endpoint;
- retain the private Chromium session after a successful batch when policy enables it, so later DOI batches can reconnect with `--reuse-private-chromium-session` instead of reopening Edge;
- record only the private profile's workspace-relative path; when its owned PID has exited, restart that exact profile and defer stale retained challenge/login/manual-confirmation targets back to their manifest states before opening ordinary records;
- require `--authorize-session-transfer --reuse-live-edge-session` on every new live batch and reject `--source-browser-closed` in this mode;
- reconnect to the confirmed endpoint, verify the CDP browser PID, and read only allowed publisher, article, and `doi.org` cookies in memory;
- add those cookies to private Playwright Chromium, clear the Python cookie-value list, and detach from the source without calling `Browser.close` or stopping Edge;
- never log, serialize, package, or transfer cookie values;
- keep the Playwright profile under workspace `_private_runtime` and exclude it from packages.

This local loopback session transfer exists because current Edge cookie storage can be app-bound encrypted. It is a same-user, same-device convenience only; it is neither a cookie-extraction export nor a transferable login package. The Skill may stop only a temporary legacy Edge process or private Chromium that it launched and owns. The default live Edge remains running. Keep `--legacy-closed-profile-session --source-user-data <path> --source-browser-closed` only as an explicit compatibility route, and prefer `--reuse-private-chromium-session` once a warm private browser is already retained.

Private Chromium remains the default download worker. After repeated failures to preserve login or save ordinary PDFs there, stop and ask the user whether to use the workspace-bound Edge with local CDP as an explicit fallback. The Skill only presents that choice and waits for explicit authorization; it does not create, persist, or silently enable an Edge worker mode.

Both the workspace Edge and private Chromium commands are built from a fixed switch allowlist and loopback-only debugging address. They explicitly reject `--enable-automation`, `--test-type`, and `--disable-infobars`; arbitrary extra browser arguments are not accepted. This avoids the automation-infobar launch switch while preserving visible CDP control.

After a retained challenge is completed manually, reconnect only when the user explicitly supplies `--confirm-user-verified`. Never interpret elapsed time as proof that a verification succeeded.

If a retained page still requires credentials, OTP, account login, or institution selection, run `login-open` again with the same workspace-managed Edge profile and keep Edge open. After `login-confirm`, run `playwright-batch --refresh-retained-session --authorize-session-transfer --reuse-live-edge-session`. Validate the new Edge identity and the existing Chromium PID/endpoint/target map, query cookies only for retained record domains, inject them into that Chromium context in memory, and reload only retained login/auth-missing pages. Never start a second Chromium or ask the user to enter credentials in private Chromium as the normal path.

Elsevier insufficient-permission/entitlement UI is not automatically a login
failure. Finish other ordinary accessible records, then perform the fixed
three-round private-context close/reopen recovery described in the decision
flow. Re-run login only when fresh UI offers a real credential, institution,
or session-recovery route. After round 3 remains denied, request the exact PDF
for validated `import-visible`; do not ask the user to diagnose or propose a
refresh sequence.

For verification gates that remain inside the retained Chromium, perform at most two bounded visible attempts on simple continue/verify buttons, checkbox-style robot checks, or slider drags. If those attempts do not clear the gate, preserve the exact page and hand it to the user.

A retained session stores a loopback endpoint, owned browser PID, and CDP target IDs only for records that still require user action. A new batch refuses to overwrite a still-live retained session. Resume checks all three ownership boundaries; if completion requires closing Chromium, it clears the endpoint only after `Browser.close` and confirmed PID exit. A closed unresolved page is recreated from its DOI under a new owned target before the session map is written or the record is processed.

Windows Chromium cookies remain encrypted to the same OS user/machine. The Skill does not read credentials or persist decrypted cookies outside the browser profiles.

The private browser is a workspace-isolated persistent profile, not incognito mode. It can therefore retain its own browser-managed Cookie/localStorage session across an orderly or user-initiated browser exit. It does not inherit Edge password-manager records, saved-account form fields, autofill data, OTPs, credentials, or institution-selection form history; allowed scoped Cookies may still represent the currently authorized institutional session. Cookie expiry, server-side session invalidation, or publisher risk control can still require a fresh user login in the workspace Edge followed by scoped in-memory Cookie refresh.

If Chromium exits during a publisher daily-limit pause, the recorded CDP targets are no longer reviewable, but the profile remains reusable. After the limit reset window, explicitly select one recorded `daily_limit` record with `--ids`, reuse the stopped private profile, and probe it as a sentinel. Dead retained targets do not consume slots for this explicit recovery. Never let the ordinary queue select daily-limit records automatically; release same-publisher paused siblings only after the sentinel yields a fully validated PDF.
