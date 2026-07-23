---
name: paper-download
description: Resumable batch acquisition of lawful article PDFs from DOI/title/topic/direct-PDF inputs and CSV, TSV, TXT, LIST, XLSX, or XLSM tables. Use when Codex should try public/OA retrieval first, open a workspace-bound Microsoft Edge session only for first-run or refreshed user login over loopback CDP, transfer only scoped same-user session cookies in memory into private Playwright Chromium, keep that private Chromium warm across later batches, apply Nature-derived article/PDF/challenge/daily-limit detection, stop affected publishers when a daily or bulk limit appears, attempt bounded visible verification actions before user handoff, use screenshots to resolve ambiguous buttons, and validate/archive PDFs.
---

# Paper Download

## Required fused order

1. Normalize and deduplicate table plus inline inputs.
2. Run paper-download's public/OA/direct-PDF HTTP pass over the whole runnable queue.
3. Send only unresolved DOI records to the private browser stage.
4. Reuse the explicitly authorized same-user Edge login in private Playwright Chromium through local-loopback CDP.
5. Classify each page before any action. Process ordinary article/PDF pages immediately; retain challenge/login pages for the user without blocking ordinary pages in the same five-page batch.
6. Validate PDF magic, size, EOF, and SHA-256 before marking a record complete.

`playwright-batch` and its `fused-batch` alias enforce step 2 before starting a browser. Direct-PDF-only records never enter a DOI browser route.

## Inputs

Keep the existing table formats and add repeatable inline inputs:

- `--doi` or comma-separated `--dois`;
- `--title` for a unique normalized exact Crossref title match;
- `--topic` with bounded `--topic-count 1..100`;
- `--pdf-url` for a public query-free PDF locator. URL fragments are discarded; query-bearing/signed URLs are rejected rather than persisted.

CSV, TSV, TXT, LIST, XLSX, and XLSM tables may mix DOI rows and `Direct PDF URL`/`PDF URL` rows. DOI and URL identities share one manifest, deduplication pass, progress model, and request-to-record audit file. Do not claim PMID support: this fused intake has no PMID resolver.

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" init `
  --workspace "C:\path\papers_download" `
  --input "C:\path\papers.xlsx" `
  --doi "10.1038/example" `
  --title "Exact article title" `
  --topic "perovskite stability" --topic-count 20 `
  --pdf-url "https://repository.example/article.pdf"
```

## Edge login and private CDP handoff

Use installed Microsoft Edge only for user-controlled publisher login or later re-authentication. `login-open` starts Edge once with a workspace-owned profile under `_private_runtime` and a random loopback CDP port. Credentials, OTP, institution selection, and complex verification stay with the user; keep this Edge window open after login.

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" login-open `
  --workspace "C:\path\papers_download" --source-profile Default `
  --confirm-open-login-pages
```

After the user says `已登录`, bind confirmation to the live Edge session ID, PID, process creation marker, profile fingerprint, and loopback endpoint. Do not close Edge:

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" login-confirm `
  --workspace "C:\path\papers_download" --source-profile Default --confirm-user-logged-in
```

If a private Chromium batch is already retained, refresh that exact session instead of starting another browser. This validates both browser PIDs and every retained target, transfers only the retained records' scoped cookies in memory, reloads only pages classified as login/auth-missing, and keeps Edge open:

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" playwright-batch `
  --workspace "C:\path\papers_download" --source-profile Default `
  --refresh-retained-session --authorize-session-transfer `
  --reuse-live-edge-session
```

If the previous batch left a warm private Chromium session, reuse it directly instead of reopening Edge. Each retained session records its workspace-relative Chromium profile. If that owned Chromium process was closed, the same command may restart that exact profile only after confirming the recorded PID has exited; stale challenge/login targets are deferred back to the manifest rather than reopened ahead of the ordinary queue:

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" playwright-batch `
  --workspace "C:\path\papers_download" `
  --reuse-private-chromium-session `
  --confirm-playwright-batch
```

For a retained session created by an older Skill version before `chromium_profile_root` was recorded, bind its known stopped profile once with `--bind-stopped-private-profile "_private_runtime/playwright_chromium_profile_<timestamp>"`. The binding accepts only an existing workspace-relative profile under `_private_runtime`, rejects a still-running recorded PID, and is then reused by the normal command above.

Start the fused batch with per-run authorization and reuse the still-running Edge session:

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" fused-batch `
  --workspace "C:\path\papers_download" `
  --source-profile Default --batch-size 5 `
  --first-check-seconds 90 --final-check-seconds 90 `
  --confirm-playwright-batch --authorize-session-transfer `
  --reuse-live-edge-session
```

The running source Edge and private Playwright Chromium use allowlisted loopback-CDP commands. The command must not contain `--enable-automation`, `--test-type`, or `--disable-infobars`; do not add arbitrary browser arguments. Validate the live Edge PID before reading cookies, filter values to requested publisher/DOI domains, copy them only in memory, detach without closing Edge, and never print or serialize them outside the private browser profile. Use `--legacy-closed-profile-session --source-browser-closed --source-user-data <path>` only when explicitly selecting the old closed-profile path.

“Private Chromium” means a workspace-isolated persistent profile, not incognito mode. Profile reuse preserves browser-owned Cookie/localStorage state for the same Windows user and machine, subject to publisher expiry and risk-control invalidation. It does not copy Edge passwords, saved usernames, password-manager entries, form-autofill data, OTPs, or institution-selection form data into private Chromium; a current access session represented by allowed scoped Cookies may still carry an institutional authorization state. If the restored site session has expired, reopen the workspace Edge for user login and perform the scoped in-memory Cookie refresh; never ask the Skill to auto-fill credentials.

## Nature-style recognition plus paper-download safeguards

Collect bounded evidence across up to 24 frames and open shadow roots from visible controls, accessibility labels, titles, `href`, MIME/`rel`/`download`, `data-href`, `data-url`, `data-download-url`, `citation_pdf_url`, alternate PDF links, embedded viewers, page URL/title/body, frame URLs, and visible labels. Preserve Nature's detection inventory for CAPTCHA, reCAPTCHA, hCaptcha, Cloudflare Turnstile, ScienceDirect robot checks, Geetest, Yidun, Aliyun, DingXiang, generic slider/puzzle controls, CAS/CARSI/Shibboleth/SSO, CNKI login, and access-denied walls.

Merge and rank that evidence for three actions: article-to-PDF, viewer download, and authenticated in-page PDF fetch. Exact PDF/ePDF/View/Open/Download controls and PDF MIME/routes score positively. On ScienceDirect, a `/pdfft` route whose PII equals the current article PII must outrank recommendation/reference-article PDF routes; the visible “Other users also viewed these articles” modal may be closed only through its unique `close window` control. Citation, RIS/BibTeX/EndNote, supporting information, source data, figures/tables, full issue/bulk download, export, references, permissions, CAJ, HTML reading, and verification controls are hard negatives. Hidden, disabled, tiny, ambiguous, or below-threshold controls are not clicked.

Before every click, classify and re-read fresh DOM evidence, pin the chosen node to an `ElementHandle`, and cancel if its URL/text fingerprint changed or the node detached. Use the strict order `challenge > daily_limit > PDF > login > article`. Challenge, daily-limit, login, unknown, and action/state mismatch produce zero automatic candidates. A generic Cookie label such as `I agree`, `Accept all`, or `同意` is eligible only inside a bounded ancestor with cookie/privacy/consent semantics. Publisher popups are classified before use; ordinary PDF popups are automated, while an unresolved popup is copied back to the owned tab or retained under its own verified CDP target if the opener closed.

For a selected PDF route, before clicking the article control, first use Nature's authenticated in-page `fetch(..., credentials: "include")` with a byte ceiling and chunked transfer into the private workspace. Browser Fetch redirects are rejected; only CORS/CSP/redirect-unavailable cases may fall back to a scoped-cookie streaming HTTP request whose redirect hops are individually validated as public HTTP(S). The total automated direct-fetch budget is bounded; oversize, non-PDF, HTTP-denied, or challenge-like results never trigger another direct request in the same attempt. URLs and credentials are never logged, and all bytes still pass paper-download's PDF magic/size/EOF/SHA-256 validation. Supporting/ESI/SI files remain hard negatives for the main-article pipeline.

Persist a workspace-private publisher route policy after a publisher's direct PDF route is verified to fail. Later records from that publisher skip direct fetch, but the Skill still selects and clicks a high-confidence main-PDF control on an ordinary article page, handles the PDF/viewer route, and saves it automatically. For Elsevier, retain only a real challenge page for user interaction and skip bounded automatic verification there. Give every retained challenge an ordinary-batch recheck at 90 seconds; as soon as fresh evidence classifies it as an article or PDF, the Skill—not the user—must complete all ordinary PDF navigation, download/save, validation, archival, and successful-page closure. Explicit human-review rounds recheck again at each 90-second interval. For Chromium's built-in PDF viewer, derive one non-empty, conflict-free current-article PII only from allowlisted Elsevier/ScienceDirect manifest paths and require it to equal the allowlisted top-level PDF path PII. Require exactly one matching top-level PDF page and one matching full-viewport extension OOPIF in that browser context. Before a visible download—which may re-request an expired publisher URL—require the current stable edit/password fields to have explicit known-good types/values; require at least one version-available saved/unsaved-edit field (`hasSavedEdits_` or `hasUnsavedEdits_`) and require every available member of that pair to be explicitly `false`; if both are missing, fail closed. Also require `textboxState_` to equal Chromium's dynamically imported `TextBoxState.INACTIVE`. Then request the viewer plugin's byte-returning `ANNOTATION` save mode for the already-loaded document, enforce the tighter of `max_browser_memory_pdf_bytes` and `max_pdf_bytes`, transfer the bytes in bounded local-CDP chunks, and validate magic/size/EOF/SHA-256. If loaded-byte extraction is unavailable, require exactly one computed-visible, enabled, hit-tested, in-bounds Download control before dispatching trusted mouse input. Apply context-specific CDP download behavior; fall back to the default context only for Chromium's exact `Failed to find browser context` response. Bind `downloadWillBegin` to that page/OOPIF frame ID and PII, correlate same-GUID progress, reject any canceled GUID, and require one exact stable GUID-named file. Restore the prior default download behavior successfully before importing the PDF; on reset failure, stop that path and retain its temporary directory. Never send `Ctrl+S`, because Chromium may open a native Windows Save As dialog outside CDP ownership; retain the page as `page_confirmation_needed` when no unique viewer Download control exists. Reject HTML, multiple files, or any file that fails PDF magic/size/EOF/SHA-256 validation. Do not use Windows Computer Use for browser/PDF actions.

Treat a publisher daily/bulk download limit as a publisher-scoped operational circuit breaker, never as a challenge or ambiguous button. Persist `daily_limit`, stop PDF actions on every remaining page for that publisher in the current batch, keep at most one live retained CDP sentinel for each limited publisher, and set `publisher_limit_reached`, `limited_publishers`, and `pause_required` in the session. Exclude that publisher from automatic selection and refill released rolling slots from other publishers; `--drain-batches` continues until its normal bounds or no other runnable DOI remains. No click, CAPTCHA action, login refresh, or screenshot-assisted button choice can clear a real limit. Keep the browser profile and sentinel page, wait for the publisher to reset the limit, then run `--review-retained-session`; only a fresh article/PDF classification may resume that publisher.

If Codex confirms the limit from a retained-page screenshot or visible text outside the running controller, persist the publisher-wide pause through the supported state command, not by editing session JSON: `paper_download_launcher.py record-page-state --workspace <workspace> --id <observed-record-id> --page-state daily_limit --signals <redacted-evidence>`. The command updates all same-publisher retained targets while preserving unrelated challenge/login/manual pages.

## Human verification and five-page fallback

Before user handoff, run at most two bounded visible verification attempts on the same retained Chromium page when the gate exposes one of these low-scope controls: a simple `Continue`/`Verify`/`确认` button, a visible checkbox-style robot check, or a slider/drag widget with a visible knob and track. Never run those bounded automatic verification attempts for Elsevier; only the real challenge gate goes to the user. The user's responsibility ends when the page becomes an ordinary article/PDF state. Do not read CAPTCHA images, invoke provider callbacks, enter credentials or OTP, solve image grids, or loop retries. Reclassify every retained blocked page at the ordinary batch's 90-second checkpoint on the same Playwright page/CDP target; explicit human-review mode repeats that check every 90 seconds for its configured rounds. Other ordinary pages continue automatically.

If blocked pages remain, leave the private Chromium pages open for the user. Credentials, OTP, account login, and institution selection return to the workspace Edge followed by `--refresh-retained-session`; unresolved challenge verification stays on its exact retained Chromium target. After the user completes the visible challenge and says `已验证`, resume the same CDP session:

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" playwright-batch `
  --workspace "C:\path\papers_download" `
  --resume-playwright-session --confirm-user-verified
```

When the user explicitly requests a human-first challenge batch, pass at most five exact record IDs with `--human-challenge-review --human-review-rounds <n> --reuse-private-chromium-session`. Open them with the normal random sub-five-second stagger, never auto-click verification controls in this mode, and reclassify visible state every 90 seconds. Use `--review-retained-session` for a state review without claiming that the user verified anything; it may continue ordinary PDF/download work only after fresh DOM evidence classifies a retained target as article/PDF.

If direct in-page fetch and bounded candidate selection still cannot prove the right PDF control, save the private screenshot/probe, classify the page as `page_confirmation_needed`, and use that screenshot in chat with Codex to identify the exact visible button before clicking. Do not guess between ambiguous article, citation, supplementary, or verification controls.

One invocation opens at most five unresolved DOI pages, diversified by publisher first and then filled from the remaining queue. One page's malformed or non-PDF download is isolated as `page_confirmation_needed` so the other channels continue. The retained page map contains only records still needing user action; a closed unresolved target is recreated from its DOI before ownership is persisted. A live retained private session cannot be overwritten by a new batch, and its endpoint is cleared only after the owned Chromium PID is confirmed stopped. Elsevier remains last unless explicitly included.

Treat five pages as a rolling ceiling, not five new tabs per command. Retained challenge/login/manual targets consume slots and keep their exact CDP ownership; a limited publisher consumes at most one sentinel slot. At the start of a continuation batch, re-probe every retained target first; if it has become an article/PDF, complete its ordinary download and close it, then fill the released slot. Probe all newly launched pages before entering any slow click or viewer-save path. Persist target ownership before slow work, record deterministic stage timings, and continue refilling released slots until the configured run bound is reached, no runnable DOI remains, or all five live slots are blocked. Never use threads with Playwright sync objects or share a `Workspace` writer across threads.

Use `--drain-batches 20` (bounded to `1..100`) for unattended ordinary progress. The first round may reuse the authorized Edge session; later rounds reuse the same private Chromium directly. Stop automatically when all five slots are retained for user action, when no runnable DOI remains, or when the bound is reached. Keep the default at one batch for targeted or human-review operations.

When a batch reports `publisher_limit_reached`, pause only the publishers listed in `limited_publishers` and continue draining unrelated publishers. A retained daily-limit sentinel is a timed pause, not user action; do not ask the user to click or reply `已验证`. After that publisher's reset window, use `--review-retained-session` first. If the limit is gone, the Skill completes ordinary PDF navigation and saving; if it remains, preserve one sentinel and continue the publisher-scoped pause without opening new pages for that publisher.

If the owned Chromium PID exited while paused, its CDP targets cannot be reviewed. Keep the recorded profile, wait for the reset, then restart only one explicit `daily_limit` record as a sentinel: run `playwright-batch --reuse-private-chromium-session --confirm-playwright-batch --include-elsevier --ids <record-id>`. Explicit IDs may select a daily-limit record even when dead retained targets previously filled all five slots; automatic queues never do. The normal stopped-profile recovery restarts the exact profile and probes that one DOI. Requeue same-publisher `daily_limit` siblings as `browser_needed` only after the sentinel produces a fully validated PDF; an article-page classification alone does not prove that the download limit reset.

If a controller process is interrupted while its owned private Chromium remains live, first retry the normal continuation. Only when it reports a missing retained target, rerun that same confirmed continuation with `--recover-missing-retained-targets`. The Skill verifies the recorded browser PID and loopback endpoint, keeps every still-owned target, and defers only absent target records back to their existing manifest states before refilling released slots. Never use this flag to bypass a PID, endpoint, or live-target ownership mismatch, and never edit the retained session JSON by hand.

When opening a batch of DOI pages in private Chromium, do not open them simultaneously. Start each trusted manifest DOI with nonblocking local-CDP `Page.navigate`, then stagger the next new article-page launch with a random 0.8–4.8 second delay. Do not wait for one publisher response before opening the next tab; loading and the 90-second state review are separate phases.

Private Chromium remains the default worker. If repeated private-Chromium attempts cannot preserve login or complete ordinary PDF saving, stop and ask whether the user wants to switch to the workspace-bound Edge with local CDP. This Skill only presents that Edge route as a fallback choice and waits for explicit authorization; it does not create, persist, or silently enable an Edge worker mode.

Inspect throughput without ad hoc log analysis:

```powershell
python -X utf8 "$SKILL_ROOT\scripts\paper_download_launcher.py" throughput-report `
  --workspace "C:\path\papers_download" --hours 24
```

Use stage medians/p95 and event counts to tune bounded waits. Prefer rolling-slot utilization, probe-first scheduling, retained-page recovery, publisher route policies, and loaded-viewer byte extraction over increasing the five-page ceiling. Do not increase raw visible concurrency when challenge frequency or publisher throttling rises.

## Setup, evidence, and migration

Use `scripts/paper_download_launcher.py`. It prefers `PAPER_DOWNLOAD_PLAYWRIGHT_PYTHON`, then this computer's `F:\Anaconda\envs\mine\python.exe`; otherwise it creates an isolated runtime and installs only missing pinned dependencies/browser assets. `--no-install` reuses an already complete runtime without reinstalling Chromium.

Read [input-output-contract.md](references/input-output-contract.md), [auth-and-session.md](references/auth-and-session.md), [page-state-and-visible-clicks.md](references/page-state-and-visible-clicks.md), and [installation-and-portability.md](references/installation-and-portability.md).

Store only redacted state evidence and private screenshots. Transfer packages exclude cookies, profiles, browser runtimes, PDFs, downloads, workspaces, screenshots/HTML, and caches. Validate with the full unit suite and Skill validator, then verify the discovery Junction/symbolic link and compare the canonical/discovery `SKILL.md` SHA-256 hashes.
