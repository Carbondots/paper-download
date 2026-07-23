# Security and privacy

## Network

- Only public HTTP(S) URLs are accepted.
- Localhost, private, loopback, link-local, multicast, reserved, unspecified, `file:`, and other schemes are rejected.
- DNS is rechecked for each request and redirect; browser subresources use a route guard.
- Candidate PDF hosts must match the resolved article host or an explicit publisher CDN.
- `requests` environment proxy inheritance is disabled.

Residual limitation: DNS validation occurs before the underlying client connects and is not full connection-level address pinning. Do not describe it as complete DNS-rebinding prevention. Keep publisher/CDN allowlists narrow and run only in a trusted network environment.

## File integrity

- Target names must be simple `.pdf` basenames under the configured PDF directory.
- Symlink PDFs are not trusted as registry entries.
- Existing conflicting targets are never overwritten.
- Every accepted PDF has size bounds, PDF magic, EOF marker, SHA-256, and size in the manifest/registry.
- Reconcile writes a plan before moves and rolls back completed moves if an apply step fails.

## Logs

Persistent logs remove URL userinfo, query, and fragment and redact fields/text named cookie, authorization, password, secret, or token. Signed material embedded in a URL path cannot be identified generically; avoid persisting such URLs and delete sensitive artifacts promptly.

## Browser/session

- Browser profile and artifact directories must be local, relative, distinct, and under workspace `_private_runtime`.
- Arbitrary executable paths and implicit proxy routing are rejected.
- Do not use Computer Use, Selenium, or automated challenge-solving services. Ordinary clicks use Playwright locators only after revalidating a visible, enabled, non-challenge control; challenge controls are never clicked. Generic agreement labels are treated as Cookie controls only when a bounded ancestor supplies cookie/privacy/consent semantics.
- Challenge, unknown, ambiguous, hidden, moved, or wrong-window candidates fail closed without a click.
- Profile clone refuses UNC/mapped drives, active lock evidence, unmarked targets, and missing per-run authorization.

Windows UNC and mapped drives are detected programmatically. On POSIX systems, network mounts are not reliably distinguishable from local paths by this portable runtime; the operator must choose a local workspace/profile filesystem.

## External registries

Config may name local external PDF roots, but scanning requires `--authorize-external-registry-roots` every invocation. Network drives remain forbidden. External roots are inventory-only; reconcile quarantine moves only files owned by the workspace PDF directory.

## Migration exclusion list

Before packaging, reject any occurrence of:

- `__pycache__`, `.pyc`, `.pyo`;
- `Cookies`, `Local State`, `Login Data`, browser profile directories;
- `_private_runtime`, HTML, screenshots, PDFs;
- manifests, summaries, events, lock files, monitor state, or workspaces;
- hardcoded user-home paths, drive-specific source paths, credentials, API keys, or emails.

Only source, docs, default/sample assets, tests, and agent metadata belong in the portable skill.
