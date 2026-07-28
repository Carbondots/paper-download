---
name: paper-download
description: Resumable lawful acquisition of main-article PDFs from DOI, exact-title, topic, direct-PDF, CSV, TSV, TXT, LIST, XLSX, or XLSM inputs. Use when Codex must run public/OA retrieval first, continue unresolved DOI records through an authorized browser session, classify article/PDF/login/challenge/daily-limit/ambiguous pages before acting, use publisher-specific PDF routes, coordinate rolling parallel pages without duplicate ownership, validate every PDF, and audit the final manifest and registry.
---

# Paper Download

## Operating contract

Download every lawfully accessible main-article PDF and explicitly account for every unresolved record. Do not assume that the operator wrote this Skill, understands CDP, has publisher-author privileges, or has institutional access. The user handles credentials, OTP, institution selection, and unresolved human verification; the Skill handles ordinary article/PDF navigation, validation, archival, and queue continuation.

Use only `scripts/paper_download_launcher.py` for supported state changes. Do not build an ad hoc downloader when a launcher command exists. Never log credentials, Cookie values, authorization headers, signed PDF queries, or raw browser profiles.

Before acting, read:

- [operator-decision-flow.md](references/operator-decision-flow.md) for the state table and recovery rules;
- [input-output-contract.md](references/input-output-contract.md) for accepted inputs, statuses, and workspace files;
- [auth-and-session.md](references/auth-and-session.md) for the Edge/private-browser trust boundary;
- [page-state-and-visible-clicks.md](references/page-state-and-visible-clicks.md) for click and byte-extraction safety;
- [installation-and-portability.md](references/installation-and-portability.md) for runtime and discovery rules.

## Mandatory end-to-end flow

Execute this order. Do not skip ahead because a publisher page looks downloadable.

1. Resolve `$SKILL_ROOT`, run `doctor` on a new machine, and create or reuse one workspace.
2. Run `init` to normalize and deduplicate all table and inline inputs into one manifest.
3. Run `fast` over the whole runnable queue. This public/OA/direct-PDF pass must finish before browser work.
4. Run `status`; read `download_summary.json` and `browser_action_required.json`.
5. If no unresolved DOI remains, skip browser setup and go to final audit.
6. Before the first browser controller, always run the workspace-bound Edge access preflight. If a publisher asks for authentication, let the user complete it; when the required publisher pages are ordinary and accessible, record explicit confirmation.
7. Start or resume one rolling browser controller. Reuse its owned session; do not start a second controller for the same targets.
8. For every page, classify fresh state before any click, reload, download, or close action.
9. Dispatch by the state table. A blocked page blocks only its own slot; ordinary records continue whenever another slot is available.
10. On article/PDF states, bind all routes and bytes to the exact current DOI or PII and follow the safe acquisition order.
11. Mark `downloaded` only after PDF magic, configured size, EOF, browser-print-artifact rejection, exact article identity evidence, and SHA-256 validation plus registry import.
12. Close only the completed record's owned pages, release the slot, and immediately refill it when the gate allows.
13. When the queue is exhausted, stop exact controller/monitor PIDs, then rebuild and audit the registry. Do not report completion from a summary count alone.

## First-run commands

```powershell
$PD = "$SKILL_ROOT\scripts\paper_download_launcher.py"

python -X utf8 $PD doctor --probe-browser

python -X utf8 $PD init `
  --workspace "C:\path\papers_download" `
  --input "C:\path\papers.xlsx"

python -X utf8 $PD fast `
  --workspace "C:\path\papers_download"

python -X utf8 $PD status `
  --workspace "C:\path\papers_download"
```

`init` also accepts repeatable `--doi`, comma-separated `--dois`, exact `--title`, bounded `--topic` plus `--topic-count 1..100`, and public query-free `--pdf-url`. Direct-PDF-only records never enter a DOI browser route. An ordinary article URL without a DOI is not a stable browser identity; resolve a DOI first or record the row as unsupported.

If browser access is required:

```powershell
python -X utf8 $PD login-open `
  --workspace "C:\path\papers_download" `
  --source-profile Default --confirm-open-login-pages

# Run only after the user explicitly confirms that login is complete.
python -X utf8 $PD login-confirm `
  --workspace "C:\path\papers_download" `
  --source-profile Default --confirm-user-logged-in

python -X utf8 $PD fused-batch `
  --workspace "C:\path\papers_download" `
  --source-profile Default --batch-size 5 `
  --drain-batches 20 `
  --first-check-seconds 90 --final-check-seconds 90 `
  --confirm-playwright-batch --authorize-session-transfer `
  --reuse-live-edge-session
```

`doctor` needs no workspace for a dependency/browser probe and does not launch a browser. `source-profile` is an alias inside the workspace-managed Edge profile, not permission to attach to the user's normal default Edge data directory.

## Choose the next command

- New input or changed input: run `init`, then `fast`, then `status`.
- First browser controller, with or without a credential prompt: run `login-open`; after the access preflight is complete and any required login is finished, run `login-confirm`, then `fused-batch --reuse-live-edge-session`.
- Warm owned private Chromium exists: run `playwright-batch --reuse-private-chromium-session --confirm-playwright-batch`; do not reopen Edge.
- User just said `已验证`: immediately run `playwright-batch --resume-playwright-session --confirm-user-verified`. Do not wait for the next 90-second tick.
- No user verification claim, only a timed review: run `playwright-batch --review-retained-session`.
- Edge login was refreshed while retained Chromium remains alive: run `playwright-batch --refresh-retained-session --authorize-session-transfer --reuse-live-edge-session`.
- Controller stopped but owned Chromium is still alive: retry the normal continuation first. Add `--recover-missing-retained-targets` only after the controller reports missing retained targets.
- User already lawfully obtained one exact PDF: run `import-visible --workspace <workspace> --id <record-id> --pdf <path>`; this validates and binds the file to one record.
- External page inspection proved a state: use `record-page-state`; never hand-edit retained-session JSON.
- Need a read-only progress snapshot: run `status` or `throughput-report`; do not repeatedly parse every event log.

For a finite unattended queue, set `--drain-batches` to a bounded value at least `ceil(unresolved DOI / max_work_pages)` and no more than 100. The controller stops earlier when no runnable DOI remains or every live slot is legitimately retained. Do not start another controller to “help” the same queue.

The normal worker is workspace-isolated private Playwright Chromium after scoped same-user session transfer from Edge. If the configured retry budget is exhausted because that owned browser cannot preserve access or safely acquire an ordinary PDF, stop and ask whether to use workspace-bound Edge/local CDP as an explicit fallback. Never silently switch workers. In Edge fallback mode, all native-viewer Save prohibitions below still apply.

## Classify, then dispatch

Use bounded visible evidence from title, URL, content type, article action area, DOM/body, frames, accessible labels, embedded PDF state, and exact identity. Use the implementation's strict class order `challenge > daily_limit > pdf > access_denied/login > article > unknown`, with these refinements:

- Treat login/access evidence as blocking only when it gates the article or current PDF. A fixed header `Login` label does not override a visible ordinary article with a unique current-DOI PDF control.
- Distinguish recoverable `login`/`cookie_auth_missing` from terminal `access_denied`: the former offers authentication or session recovery; the latter proves lack of access after current identity and entitlement UI are checked.
- Derive purchase/paywall only from bounded access-entitlement UI near the article header/actions. Body prose such as reagents “purchased from” is not paywall evidence.
- Match hard-negative tokens as tokens or phrases. `citation` must not match `excitation`, and `ESI` must not match words such as `resistant`.
- Require corroborating visible challenge evidence; source-code words such as `captcha` or `verify` alone are insufficient.

Use the complete decision table in [operator-decision-flow.md](references/operator-decision-flow.md). The key page rules are:

- `article` or `pdf`: acquire, validate, import, close owned pages, refill.
- `challenge`: retain the exact target, continue other records, and reclassify that target every 90 seconds. Elsevier verification is always handed to the user.
- `login` or `cookie_auth_missing`: retain the target, re-authenticate in workspace Edge, then refresh only affected retained pages.
- `daily_limit`: pause only that publisher, retain at most one sentinel, and continue other publishers.
- `page_confirmation_needed` or `unknown`: preserve evidence and the target; never guess a button.
- `registry_ambiguous`: stop import for that record, compare expected and actual paths/sizes/SHA-256, quarantine only through a reviewed reconcile plan, then re-run `status`.
- Elsevier `access_denied`/insufficient-permission UI: first finish every other ordinary accessible record. Then close every task-owned article/PDF page in the private browser context, preserve only its blank anchor, and reopen the exact denied DOI/PII. Repeat at most three full close/reopen rounds. If the third reopened page is still denied, persist `access_denied` with `elsevier_manual_download_required_after_permission_retry_3_of_3`, name the affected records for the user, and accept the lawfully obtained PDF through `import-visible`.
- Non-Elsevier `access_denied`, or Elsevier denial after the three-round recovery: persist the terminal reason, close the owned page, and refill. Do not reinterpret insufficient entitlement as login unless fresh UI offers a real authentication/session-recovery route.
- `not_found` or `skipped`: persist the terminal reason, close the owned page, and refill.
- `failed`: retry only within the configured budget and never repeat a route already proved incompatible.
- `downloaded`: never download again; close any stale owned page.

Ninety seconds is the unattended retained-page review interval, not a global sleep and not a delay after the user says `已验证`.

The operator must choose the next action from page/manifest evidence without
requiring the user to know this Skill's commands or suggest refresh/reopen
steps. Ask the user only for an irreducibly human action: credentials, OTP,
institution selection, unresolved verification, approval for an explicit
worker fallback, or the exact PDF after bounded entitlement recovery is
exhausted. Every handoff must name the affected records, the visible reason,
what the user must do, and what the operator will run immediately afterward.

## Acquire the exact main-article PDF

Follow this order for every ordinary article/PDF state:

1. Create the record's isolated staging directory and verify writability, free-space/file-size budget, and workspace ownership before any network request or publisher click.
2. Derive one non-empty, conflict-free current DOI or PII from the manifest and current article route.
3. Query [publisher-pdf-routes-20260724.json](references/publisher-pdf-routes-20260724.json) or run `scripts/publisher_route_lookup.py <publisher>`.
4. Re-read fresh DOM and require one current-identity main-PDF candidate after excluding citations, references, supporting/ESI/SI files, figures, tables, full issues, bulk actions, permissions, and recommendations.
5. Before an allowed publisher PDF click, install exact DOI/PII `application/pdf` response capture.
6. Try one bounded authenticated in-page fetch with `credentials: include`.
7. Try, in order, the exact captured response body, `Page.getResourceContent`, exact resource/cache body, and validated already-loaded viewer bytes.
8. If an exact signed PDF is already loaded, exhaust those current-page byte paths before any reload. Reload can expire the route or reopen verification.
9. Only when the page still classifies as ordinary article/PDF and one fresh, visible, enabled, center-hit-tested current-article control exists may the controller click the publisher PDF or an allowed Download control.
10. If no safe byte path or unique allowed control exists, persist `page_confirmation_needed`; do not improvise.
11. Under one workspace lock, validate bytes, reject browser-print artifacts, place the PDF, update manifest and registry, then read back and verify all three before closing any article/PDF page.

Never create a main-article candidate with `Page.printToPDF`, browser Print, `Ctrl+P`, “Print to PDF”, or any operating-system PDF printer. Printing an article page, PDF-viewer shell, metadata page, image placeholder, or verification wall creates a structurally valid PDF container without publisher article bytes. Such output is invalid even when its title resembles the article. The central validator hard-rejects known browser/OS print producers, including `Skia/PDF` and `Microsoft Print To PDF`, at every HTTP, visible import, registry, and reconcile entry.

In workspace Edge, permanently forbid viewer controls labeled `Save (Ctrl+S)`, `保存 (Ctrl+S)`, or equivalent. Never send `Ctrl+S`, never press `Enter` on a focused viewer Save control, and never automate a native Windows Save As dialog. A direct route that fails does not authorize viewer Save; use exact response/resource/cache/loaded-byte paths or retain the page.

Publisher landmarks:

- Wiley: PDF/ePDF below DOI metadata and above Abstract; require exact `/doi/pdf/{doi}` or `/doi/epdf/{doi}`, then exact `/doi/pdfdirect/{doi}`.
- ACS: one current-DOI `/doi/pdf/{doi}` control near title/DOI; install response capture before clicking.
- RSC: the `Views — PDF — Share` row below DOI/history or its sticky form; accept only exact DOI-suffix `/article-pdf/` or verified Silverchair delivery paths.
- Elsevier: one current-PII `/science/article/pii/{pii}/pdfft`; after opening, allow the viewer/resource to settle before probing and never repeat the publisher click during that interval.
- Unknown publisher: use the generic exact-identity candidate rules. If identity, visibility, or main-article scope remains ambiguous, fail closed as `page_confirmation_needed` and add a verified reusable route only after success.

Treat route landmarks as hints, never as permission to skip fresh classification, exact identity checks, or PDF validation. Store reusable locations and actions in the machine-readable route JSON; never store fixed screen coordinates or one-time signed URLs.

## Rolling concurrency, CPU, and ownership

- Use one global rolling page ceiling across all agents/controllers. The default is five HTTP(S) work pages unless the user and implementation explicitly set another ceiling.
- Count retained challenge/login/manual targets as work slots. Count at most one daily-limit sentinel per publisher. Do not count the preserved `about:blank` anchor or extension frames as new work pages.
- Assign every record ID and CDP target to exactly one owner. Parallel agents must receive disjoint record IDs or publisher lanes.
- Reserve a new-page slot atomically: under the shared gate lock, re-read the global page count, reserve one slot, then create the page. Never let two lanes independently pass the same stale page-count check.
- Use one manifest/registry writer per workspace. Do not share a `Workspace` writer or Playwright sync object between threads.
- Start at most one page/CPU gate and one 90-second retained-page poller. Multiple agents must consume their shared state instead of starting duplicate monitors.
- When the user sets a CPU threshold, measure only the task-owned browser/controller/monitor process tree, not total machine CPU. At the ceiling, pause only page refill; do not kill browsers, downloads, or retained targets. Resume after the configured recovery samples.
- Probe all newly opened pages before slow viewer work. On success, close the exact completed pages and refill immediately.
- Use nonblocking navigation with the configured random stagger. Do not open all DOI pages simultaneously.
- Prefer event-driven progress plus 45–90-second summary reads. Avoid repeated screenshots, duplicate classification, and high-frequency model polling.
- Stop a retained-page monitor when it has no live reviewable target or when consecutive reviews yield only already-downloaded, missing-target, or unchanged terminal states.
- Stop processes by verified exact PID/command ownership. Never bulk-kill Edge, Chromium, Python, or all targets.

## Human verification and screenshots

Except for Elsevier, the controller may make at most two bounded attempts on a simple visible Continue/Verify control, checkbox-style robot check, or unambiguous slider with a visible knob and track. It must make zero attempts for credentials, OTP, institution selection, QR/image-grid CAPTCHA, ambiguous widgets, or any Elsevier verification. Preserve the exact target for the user when the gate remains.

When DOM evidence cannot uniquely identify the state or main-PDF control:

1. Capture one full-page long screenshot when available.
2. If segmented capture is required and the page exceeds six viewports, capture the first three and last three distinct viewport positions.
3. If the page has six or fewer viewports, capture each existing position once; never duplicate images to reach six.
4. Record viewport size, device-pixel ratio, visual scale, scroll position, scroll height, and redacted URL.
5. Use the screenshot only to locate a candidate. Before clicking, re-check fresh DOM, accessible name, href, visibility, exact identity, and hit test.

After the first screenshot pack, later 90-second reviews use URL/title/DOM/state evidence only unless the page materially changes. Do not capture the same unchanged page repeatedly.

User confirmation can identify where to look, but it never overrides challenge state, wrong DOI/PII, hard negatives, hidden/disabled controls, or PDF validation.

After the user identifies an ambiguous button, run `playwright-batch --review-retained-session` on the same retained target. The controller must rebuild DOM candidates using the confirmed landmark and may proceed only if the exact current-identity control is now uniquely machine-verifiable. If the confirmation remains screenshot-only or coordinate-only, keep `page_confirmation_needed`; there is no command that converts an unverified coordinate into click authorization.

For a non-Elsevier challenge, choose the bounded attempt count deterministically: use zero for credentials, OTP, institution/QR/image-grid flows, ambiguous controls, or any missing hit-test evidence; use one for a single simple allowed control; use a second only if the first action caused measurable state progress and a different simple allowed gate remains. Never repeat the same verification action.

## Completion and recovery audit

Do not run `reconcile --apply` while downloads or imports are active.

1. Wait for any current import to finish.
2. Stop only the exact owned controller, poller, and gate PIDs; preserve unrelated Edge/Chromium processes and the user's blank anchor when requested.
3. Run non-destructive reconciliation first. Apply quarantine moves only after reviewing the plan.
4. Rebuild or verify `downloaded_pdf_registry.csv`.
5. Require equality among downloaded manifest rows, registry rows, and valid PDF files.
6. For every downloaded row, verify resolved path, byte size, `%PDF-` magic, trailing `%%EOF`, absence of browser/OS print-producer markers, stable file metadata during hashing, exact DOI/title identity evidence, and SHA-256.
7. Audit `manual_inbox`, staging, downloads, and quarantine by path and SHA-256. Copied files consume additional disk space; moved files do not remain at the original path. Delete no duplicate staging copy without an explicit deletion authorization after path/size/SHA-256 review, and never delete unique, small, or unverified files.
8. Confirm `remaining = 0`, or report every lawful-access terminal state and its evidence.
9. Write the timestamped engineering log and archive only the intended files without disturbing unrelated worktree changes.

The standard `playwright-batch` controller owns its configured retained-page checkpoints; do not start a separate poller or CPU gate for the standard path. If an explicitly authorized Edge fallback requires local helper processes, record each command/PID in workspace state, start one of each, and stop those exact PIDs before audit. The launcher has no broad “kill all” command.

Use `reconcile` for the supported registry/quarantine plan. If the installed version has no dedicated full-audit subcommand, perform the remaining final checks as a deterministic read-only manifest/registry/file audit, save its timestamped results, and do not invent a mutating command. The Skill's completion test is the evidence checklist above, not the existence of a particular helper name.

## Setup and portability

The launcher requires Python 3.8+. It prefers `PAPER_DOWNLOAD_PLAYWRIGHT_PYTHON`, then the configured local environment, otherwise an isolated managed runtime. `--no-install` performs detection/reuse only. The Skill never installs or modifies system Edge.

Canonical body: `E:\codex-skill\skills\paper-download`.

Discovery route on this machine: `E:\codex\skills\paper-download`, as one per-Skill Junction/symbolic link. Update only the canonical body, then validate the Skill, verify the route target, and compare canonical/discovery `SKILL.md` SHA-256.

Transfer only `SKILL.md`, `agents`, `assets`, `references`, and `scripts`. Exclude workspaces, PDFs, runtimes, browsers, drivers, profiles, cookies, screenshots/HTML, downloads, locks, logs, and caches.
