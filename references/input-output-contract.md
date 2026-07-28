# Input and output contract

## Input

Supported extensions: CSV, TSV, TXT, LIST, XLSX, XLSM. Text decoding tries UTF-8 with/without BOM, then GB18030. Empty files are valid empty inputs.

For predictable memory use, an input file is limited to 100 MiB and 500,000 data rows. A run may combine the table with repeatable `--doi`, `--dois`, `--title`, `--topic`, and `--pdf-url` values. Exact titles require one unique normalized Crossref match; topic results are bounded to 1–100 per query. PMID is not supported by this intake resolver.

Normalized fields:

- DOI: `doi`, `di`, `digital object identifier`, Chinese DOI aliases.
- Title: title/article title/document title/TI and Chinese aliases.
- Journal: journal/source title/publication name/SO and Chinese aliases.
- URL: URL/article URL/source URL/link and Chinese aliases.
- Source ID: ID/record ID/UT/WoS ID and Chinese aliases.
- Direct PDF URL: direct PDF URL/PDF URL/known PDF URL and Chinese aliases.
- Input provenance: input kind and original query where applicable.

DOIs are lowercased and stripped of DOI URL wrappers and external punctuation while preserving balanced legacy suffix characters such as SICI angle brackets.

## Stable identity

For DOI rows, `record_key` is the normalized DOI. For direct-PDF rows, it is `urlsha256:` plus SHA-256 of the canonical public query-free URL; fragments are removed. Query-bearing/signed, credential-bearing, non-HTTP(S), and hostless URLs are rejected rather than persisted.

`record_id` is `pd_` plus the first 12 hexadecimal characters of SHA-1 over `record_key`. It is stable across CSV/TSV/TXT/LIST/XLSX/XLSM and inline copies. `source_id` remains separate.

## Workspace files

- `config.json`: copied default configuration.
- `download_manifest.csv`: authoritative row state.
- `rejected_rows.csv`: invalid/duplicate input rows.
- `input_provenance.json`: input filename, SHA-256, and row count; not a raw input copy.
- `input_request_links.csv`: redacted inline request-to-record mappings, including duplicates.
- `download_summary.json`: status counts and remaining total.
- `browser_action_required.json`: rows needing human decision/action plus publisher pauses; `requires_user` excludes `daily_limit`, while `pause_required` reports it separately.
- `download_progress.json`: current stage.
- `download_events.jsonl`: redacted event log.
- `downloaded_pdf_registry.csv`: verified PDF inventory with path, size, and SHA-256.
- `pdfs/`: verified output PDFs.
- `manual_inbox/<record_id>/`: isolated import staging for exactly one current DOI PDF; automatic visible downloads are copied here before validation.
- `quarantine/manual_inbox/`: conflicting or duplicate manual files; never silent deletion.
- `quarantine/`: other reconcile moves; never silent deletion.

CSV output neutralizes cells beginning with formula characters so opening state files in spreadsheet software does not execute user-supplied formulas.

## Key statuses

- `pending`: not attempted or safely reset.
- `downloaded`: registry-confirmed verified PDF.
- `browser_needed`: queued for visible recognition/clicks in the currently authorized browser worker; this status does not choose Edge versus private Chromium.
- `login`, `cookie_auth_missing`: human credential/access action required; ordinary clicks resume afterward.
- `challenge`: CAPTCHA/Turnstile/request-verification action required; automated article/PDF candidates are empty. A separate bounded verification candidate may exist only under the simple-control rules in the page protocol.
- `daily_limit`: publisher daily/bulk limit detected; pause that publisher, retain at most one exact sentinel page per limited publisher, continue unrelated publishers, and do not treat it as human verification or manual button confirmation.
- `page_confirmation_needed`: DOM/page evidence, control candidate, or download result was ambiguous; no blind click is allowed.
- `registry_ambiguous`: name/hash conflict; do not overwrite.
- `retry_exhausted`: eligible for explicit visible-click retry after the cause is reviewed.
- `not_found`, `skipped`: terminal by policy/state.
- `access_denied`: terminal except while Elsevier entitlement recovery is
  queued as `browser_needed` with
  `state_detail=elsevier_permission_retry_pending_N_of_3`. After reopened
  round 3, the terminal detail starts with
  `elsevier_manual_download_required_after_permission_retry_3_of_3`.
  `import-visible` accepts that terminal record so a lawfully obtained exact
  PDF can still pass normal validation and registry import.
- `failed`: retryable operational error within configured ceilings.

## Reconciliation

Manifest SHA-256 is a trust anchor. When multiple same-name registry files exist, a unique expected-hash match wins; the expected hash is not erased merely because another file differs. Two distinct manifest targets with identical bytes are both retained.
