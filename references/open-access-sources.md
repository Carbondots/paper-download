# Initial public/OA fast pass

Run this stage before login or browser interaction. It may:

- resolve each DOI landing page through guarded public HTTP;
- accept a verified PDF response reached without interactive authentication;
- inspect ordinary public article metadata for PDF candidates;
- query enabled public metadata/OA registries such as Crossref and Europe PMC;
- optionally use OpenAlex/Unpaywall only when their dedicated environment variables are configured.

Every request is bounded, redirects are revalidated, private/special network targets are rejected, and candidate hosts are constrained. A response is accepted only after PDF magic/size/end-marker validation.

Do not import cookies or browser authorization into this fast pass. Login, challenge, access-wall, or unresolved rows transition to the visible browser queue.
