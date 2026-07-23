# Publisher browser routes

Every browser record starts at its DOI URL. Playwright-visible accessible labels and DOM evidence guide element ranking; signed PDF URLs are not persisted or used as entry routes.

| Publisher | Positive controls | Common detours | Notes |
|---|---|---|---|
| OUP | PDF, Download PDF | sign-in/access | May deliver PDF from Silverchair |
| RSC | Download PDF, PDF | institution/login | Reclassify wrappers |
| Wiley | PDF, ePDF, Download PDF | access/cross-subdomain | Verify session reuse |
| PNAS | PDF, Download PDF | cookie/access | Exclude supporting information |
| ACS | Open PDF, PDF | access/Cloudflare | Exclude citation |
| Springer/Nature | Download PDF, PDF | access wrapper | Confirm article context |
| MDPI/Frontiers | Download PDF, PDF | cookie modal | Ordinary route |
| Taylor & Francis | PDF, Download PDF | access wrapper | Avoid citation |
| IEEE/IOP | PDF, Download PDF | viewer/access | Reclassify viewer |
| Elsevier | View PDF, Download PDF | recommendation/verification/daily limit | Always last; pause Elsevier only on a real daily/bulk limit and continue other publishers |

Never define challenge-click logic. Challenge labels exist only as a highest-priority stop list and must yield an empty candidate set. Exclude citation, supplementary/supporting information, figures, full issue, export, references, permissions, and bulk-download controls from ordinary automation.

A daily/bulk limit is not a challenge control. Preserve it as `daily_limit`, retain at most one already-owned sentinel target per publisher without further PDF actions, suppress new pages for that publisher until retained-session review proves the limit reset, and keep draining unrelated publishers.
