# Operator decision flow

Use this reference as the single next-action map. Always classify a page from fresh evidence before dispatch. A retained page blocks only its own rolling slot.

## State decision table

| Fresh/manifest state | Minimum evidence | Required next action | Page lifecycle | Queue lifecycle |
|---|---|---|---|---|
| `pending`, `browser_needed` | Public/OA pass finished and a DOI remains unresolved | Add to the ordinary browser queue | Open only when a global slot is available | Continue until the rolling ceiling |
| `article` | Ordinary article DOM and exact current DOI/PII identity | Query publisher route, install response capture, then acquire the exact main PDF | Close only after validated import; otherwise re-dispatch by new state | Other slots continue |
| `pdf` | PDF MIME/viewer/exact route and exact current identity | Run safe byte paths, validate, and import | Close on success; retain if no safe path | Refill immediately after success |
| `challenge` | Visible verification wall corroborated by title, frame URL, DOM, or control evidence | Elsevier: user handoff immediately. Others: zero to two allowed bounded visible attempts, then handoff | Keep the exact target | Recheck only retained targets every 90 seconds; ordinary queue continues |
| `login`, `cookie_auth_missing` | Blocking credential, OTP, institution, SSO, or expired-session UI | Re-authenticate in workspace Edge, reconfirm login, refresh only affected retained pages | Keep the target unless verified recovery must recreate it | Continue unaffected authenticated publishers |
| `daily_limit` | Explicit publisher daily/bulk-limit UI | Persist publisher-scoped pause and retain one sentinel | Release duplicate same-publisher limit pages | Exclude that publisher; continue others |
| `page_confirmation_needed` | State, identity, control, popup, or result is ambiguous | Save a redacted probe and long screenshot; identify one candidate without clicking | Retain exact target | Continue ordinary work in other free slots |
| `registry_ambiguous` | Expected path/hash conflicts with registry or an imported filename | Compare paths, sizes, and SHA-256; review a non-destructive reconcile plan | No browser page is required | Do not overwrite or delete; resume only after one identity is proved |
| Elsevier `access_denied` / insufficient permission, retry round not exhausted | Bounded entitlement UI proves access unavailable and no unique current-article PDF exists | Finish other ordinary accessible records; then close all task-owned article/PDF pages and reopen the exact DOI/PII | Preserve only the private context's blank anchor between rounds; close the denied page after classification | Schedule exactly the next of three full reopen rounds; do not ask the user to suggest refresh/reopen |
| `access_denied` terminal | Non-Elsevier denial, or Elsevier still denied after reopened round 3 | Persist exact evidence; for exhausted Elsevier mark `elsevier_manual_download_required_after_permission_retry_3_of_3` and identify the record for manual acquisition/import | Close owned pages | Refill; do not retry as login without fresh authentication UI |
| `failed` | Recoverable timeout, network, or process error | Retry within the configured budget using an eligible path | Preserve or recreate according to owned-target state | Never repeat a path already proved incompatible |
| `retry_exhausted`, `unknown` | Budget exhausted or insufficient evidence | Produce zero automatic candidates and escalate to confirmation | Retain or safely recreate | Other records continue |
| `downloaded` | Registry-confirmed validated PDF and SHA-256 | Do not download again | Close stale owned pages | Release slot |
| `not_found`, `skipped` | Resolver or policy terminal evidence | Persist exact reason | Close owned pages | Do not enqueue again |

Read retry ceilings from workspace `config.json`, especially `download.max_attempts` and browser timing/record limits. An eligible retry must use a route not already persisted as incompatible, or follow a material page/authentication-state change. When the configured attempts are consumed, persist `retry_exhausted`; do not let an operator invent another unbounded loop.

The Elsevier permission-reopen budget is a separate fixed recovery sequence:
the first denial schedules reopened round 1; denial on rounds 1 and 2 schedules
the next round; denial on reopened round 3 becomes terminal manual download.
Store the round in `state_detail` as
`elsevier_permission_retry_pending_N_of_3`. A retry round may start only after
the ordinary queue is empty and no retained challenge/login/manual target
would be destroyed by the close-all barrier.

## Autonomous handoff contract

The user need not know the command router or diagnose the page. For every
state, the operator independently classifies, persists, closes or retains, and
continues according to the table. A user message is permitted only when the
next action is inherently human:

| Situation | Operator does before asking | User is asked for | Operator resumes with |
|---|---|---|---|
| Credentials, OTP, institution/SSO | Preserve the exact target and name the affected publisher/record | Complete the stated login step in workspace Edge | `login-confirm`, then scoped retained-session refresh |
| Challenge | Preserve exact target, use only allowed bounded non-Elsevier attempts, continue free slots | Complete the visible gate; Elsevier is always handed off immediately | Immediate retained-target reclassification after `已验证` |
| Ambiguous control/state | Save redacted evidence and continue free slots | Identify the visible landmark only when DOM evidence cannot decide | Same-target DOM rebuild and safe reclassification |
| Elsevier permission retries exhausted | Complete all other accessible records and all three full reopen rounds; close the terminal denied page | Lawfully obtain the named exact article PDF | `import-visible`, validation, registry import |
| Explicit Edge fallback required | Exhaust the configured private-browser budget and preserve evidence | Approve or decline workspace Edge/local-CDP fallback | Start only the approved supported worker |

`daily_limit`, ordinary network retries, `not_found`, `skipped`, successful
downloads, queue refill, and final audit do not require the user to explain
what the Skill should do.

## Command router

1. New/changed input: `init` → `fast` → `status`.
2. First browser run, even if no credential prompt appears: `login-open` → complete access preflight/required login → `login-confirm` → `fused-batch --reuse-live-edge-session`.
3. Warm private browser: `playwright-batch --reuse-private-chromium-session --confirm-playwright-batch`.
4. User just finished verification: `playwright-batch --resume-playwright-session --confirm-user-verified`.
5. Timed review without a verification claim: `playwright-batch --review-retained-session`.
6. Refreshed Edge login for live retained Chromium: `playwright-batch --refresh-retained-session --authorize-session-transfer --reuse-live-edge-session`.
7. User-provided exact PDF: `import-visible --id <record-id> --pdf <path>`.
8. Externally observed state: `record-page-state`; never edit state JSON by hand.
9. Final consistency work: stop active writers → non-destructive `reconcile` → review → optional authorized `reconcile --apply` → full registry/PDF audit.

For a finite unattended queue, pass a bounded `--drain-batches` value of at least `ceil(unresolved DOI / max_work_pages)` and at most 100. The controller still stops early when no runnable DOI exists or all slots are retained.

## Safe PDF acquisition order

1. Pre-create and verify the record's writable staging directory and byte budget.
2. Establish one exact current DOI or PII.
3. Locate one main-article route after hard-negative exclusion.
4. Install exact PDF response capture before a publisher click.
5. Try one bounded authenticated in-page fetch.
6. Try exact response body.
7. Try `Page.getResourceContent`.
8. Try exact resource/cache body.
9. Try validated already-loaded viewer bytes.
10. Only then use one freshly verified publisher PDF or allowed viewer Download control.
11. In Edge, never use viewer Save, `Ctrl+S`, Enter-on-Save, or native Save As.
12. Never use `Page.printToPDF`, browser Print, `Ctrl+P`, or an operating-system PDF printer as a download path.
13. Reject `Skia/PDF`, `Microsoft Print To PDF`, and other proved browser/OS print artifacts before import or reconcile; a printed viewer, metadata page, image placeholder, or challenge page is not an article PDF.
14. If no safe path exists, persist `page_confirmation_needed`.
15. Under one workspace lock, validate, import, update manifest/registry, read back, close, and refill.

## Retained-page timing

- The standard `playwright-batch` controller owns its configured retained-page checkpoints; do not add a separate poller to that path.
- In an explicitly authorized Edge fallback with a local helper, run at most one retained-page poller and record its exact PID/command.
- Poll retained blocked targets every 90 seconds; do not sleep or pause ordinary targets.
- When the user says `已验证`, reclassify the same target immediately rather than waiting for the poller.
- When fresh state becomes `article` or `pdf`, the Skill completes ordinary navigation and saving automatically.
- Do not open a replacement for a live retained target. Recreate only after verified target loss and supported ownership recovery.
- Stop the poller when no live retained target remains or repeated reviews contain only downloaded, missing-target, or unchanged terminal results.

## Daily-limit recovery

Fresh `article`/`pdf` evidence lets the sentinel itself proceed. Do not release same-publisher sibling records until the sentinel produces a fully validated PDF; this proves that the download limit, not merely the landing-page limit, has reset. If the reset time is unknown, keep the publisher paused and recheck at a conservative user-configured time; do not guess a time zone.

## Ambiguous-button recovery

Use a full-page screenshot first. If a long page must be segmented, collect the first three and last three distinct viewports, or every existing viewport once when fewer exist. A user-confirmed location narrows the DOM search only. The controller must still require fresh exact identity, accessible label or route evidence, visibility, enabled state, hit testing, and hard-negative exclusion before clicking.

After the initial screenshot pack, use DOM/URL/title reclassification during 90-second reviews. Capture another screenshot only after a material page change.

If no unique main-PDF control exists after confirmation, keep `page_confirmation_needed`. Convert it to `access_denied`, `not_found`, or another terminal state only when new bounded evidence proves that state.

After the user identifies a landmark, run `playwright-batch --review-retained-session` on the same target. Proceed only if fresh DOM evidence now yields one exact current-identity control; coordinate-only confirmation never authorizes a click.

## Multi-agent ownership

- Partition work by disjoint record IDs or publisher lanes.
- Assign one owner to each record and CDP target.
- Use one workspace writer, one CPU/page gate, and one retained-page poller.
- Enforce the global HTTP(S) page ceiling across all lanes.
- Reserve every new page atomically under the shared gate; do not use a stale count observed independently by multiple lanes.
- Pause refill, not active work, when task-process CPU reaches the configured ceiling.
- Close only successfully imported pages or persisted terminal pages; never close another owner's retained target.

## Final completion test

Completion requires all of the following:

1. No active import or workspace writer.
2. Exact task controllers, gates, and pollers stopped.
3. Manifest downloaded count equals registry count and valid PDF count.
4. Every downloaded path exists and matches recorded size and SHA-256.
5. Every PDF passes magic, EOF, browser-print-artifact rejection, and exact DOI/title identity checks.
6. Staging/quarantine duplicates are hash-audited; unique files remain untouched.
7. `remaining` is zero, or every remaining record has an explicit lawful-access terminal reason.
