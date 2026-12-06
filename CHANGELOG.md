# Changelog

## [1.0.0] - Local Release Candidate

### New Features

- Citation Audit module: business information input, existing citation discovery,
  NAP consistency comparison, duplicate listing detection, opportunity
  classification (Free / Freemium / Paid / Unclear), evidence and confidence
  levels, recommended actions, result filtering and sorting, incomplete-search
  warnings, and XLSX/CSV export across five worksheets (Audit Summary, Existing
  Citations, NAP Inconsistencies, Possible Duplicates, Proposed Opportunities).
- Clear Workspace feature: owner-isolated clearing of a user's temporary uploads,
  jobs and generated exports with active-job protection and idempotent execution.
- Directory discovery improvements: city-specific, state/region-specific,
  category-registration and citation-directory query generation.
- Free directory detection: four-tier classification (Yes / Freemium / No /
  Unclear) with mandatory payment and subscription requirement detection.
- Duplicate filtering: domain and URL normalisation handling www/non-www,
  HTTP/HTTPS variants, tracking parameters, trailing slashes and canonical
  URLs.

### Security

- SSRF protection for all outbound website fetches via `safe_http.py`: strict URL
  and IP validation, private and reserved IP blocking, DNS rebinding protection,
  bounded DNS workers, pinned-IP connections, TLS verification, secure redirect
  handling, overall request deadlines, response size and completeness controls,
  sensitive header protection and guaranteed resource cleanup.
- API authentication: strict bearer-token parsing, fail-closed validation,
  constant-time comparison, and temporary ownership sessions bound to uploads
  and jobs. Legacy agents are disabled by default and fail closed when disabled.
- Request protection: ASGI-level request-body limits that count actual received
  bytes, workbook-specific upload limits, bounded in-memory rate limiting with
  `Retry-After`, and bounded job admission and worker concurrency.
- Workbook package validation: XLSX structure checks, ZIP entry-count, expanded
  size, compression-ratio and per-entry limits, path-traversal and duplicate
  entry rejection, encrypted-entry rejection, macro/ActiveX detection, external
  relationship rejection, and streaming XML parsing that rejects DTDs and
  entities.
- Workbook processing budgets: worksheet, row, column, cell, cell-text, merged
  range, style and shared-string limits enforced before and during parsing, plus
  bounded concurrent workbook processing.
- Export security: CSV and XLSX formula-injection protection, safe export
  filenames and `Content-Disposition` headers, export row/cell/size limits, and
  internal-field exclusion.
- CORS hardening with validated exact origins, sanitised error responses, and
  `Cache-Control: no-store` on sensitive responses.
- Frontend hardening: DOM-based XSS protection through escaped rendering and
  validated URL/email/filename helpers, no credential persistence in browser
  storage, duplicate-submission guards, and browser security headers with a
  compatible Content Security Policy.

### Fixes

- `read_workbook()` no longer raises `TypeError` for worksheets that declare no
  `<dimension>` element.
- XLSX exports preserve international telephone numbers exactly, storing
  untrusted strings as text cells rather than formulas.
- The CSV export route is registered against the correct handler.
- Dashboard tab switching correctly hides the Citation Audit panel when switching
  to Discover Directories or Find Local Businesses.

### Performance

- Streaming workbook write in `add_directories()`: modified worksheet XML is
  written to the output ZIP in bounded parts so the complete modified sheet is
  never held as one large string. Unchanged ZIP entries are streamed
  chunk-by-chunk, reducing peak RSS by approximately 29% (357 MB → 255 MB for a
  30.6 MB workbook).

### Documentation

- `DEPLOYMENT.md` documents the disabled-by-default legacy agent policy,
  temporary processing and restart-related data loss, and the 200 MB workbook
  upload limit separately from the general API body limit.
- `.env.example` documents all supported configuration variables with their
  defaults and valid ranges.
- Deployment readiness: Docker runtime verification and Render free-tier memory
  against the 200 MB workbook upload limit remain pending for production release.

## [0.1.1]

### Security

- SSRF protection for all outbound website fetches (Discover Directories and
  Find Local Businesses) via a new `safe_http.py` module: strict URL and IP
  validation, private and reserved IP blocking, DNS rebinding protection,
  bounded DNS workers, pinned-IP connections, TLS verification, secure redirect
  handling, overall request deadlines, response size and completeness controls,
  sensitive header protection and guaranteed resource cleanup.
- API authentication: strict bearer-token parsing, fail-closed validation,
  constant-time comparison, and temporary ownership sessions bound to uploads
  and jobs. Legacy agents are disabled by default and fail closed when disabled.
- Request protection: ASGI-level request-body limits that count actual
  received bytes, workbook-specific upload limits, bounded in-memory rate
  limiting with `Retry-After`, and bounded job admission and worker concurrency.
- Workbook package validation: XLSX structure checks, ZIP entry-count, expanded
  size, compression-ratio and per-entry limits, path-traversal and duplicate
  entry rejection, encrypted-entry rejection, macro/ActiveX detection, external
  relationship rejection, and streaming XML parsing that rejects DTDs and
  entities.
- Workbook processing budgets: worksheet, row, column, cell, cell-text, merged
  range, style and shared-string limits enforced before and during parsing, plus
  bounded concurrent workbook processing.
- Export security: CSV and XLSX formula-injection protection, safe export
  filenames and `Content-Disposition` headers, export row/cell/size limits, and
  internal-field exclusion.
- CORS hardening with validated exact origins, sanitised error responses, and
  `Cache-Control: no-store` on sensitive responses.
- Frontend hardening: DOM-based XSS protection through escaped rendering and
  validated URL/email/filename helpers, no credential persistence in browser
  storage, duplicate-submission guards, and browser security headers with a
  compatible Content Security Policy.

### Fixes

- `read_workbook()` no longer raises `TypeError` for worksheets that declare no
  `<dimension>` element.
- XLSX exports preserve international telephone numbers exactly, storing
  untrusted strings as text cells rather than formulas.
- The CSV export route is registered against the correct handler.
- Dockerfile now includes `_stream_add.py` so the streaming workbook writer is
  deployed with the application.

### Performance

- Streaming workbook write in `add_directories()`: modified worksheet XML is
  written to the output ZIP in bounded parts so the complete modified sheet is
  never held as one large string. Unchanged ZIP entries are streamed
  chunk-by-chunk, reducing peak RSS by approximately 29% (357 MB → 255 MB for a
  30.6 MB workbook).

### Documentation

- `DEPLOYMENT.md` documents the disabled-by-default legacy agent policy,
  temporary processing and restart-related data loss, and the 200 MB workbook
  upload limit separately from the general API body limit.
- `.env.example` documents all supported configuration variables with their
  defaults and valid ranges.
- Deployment readiness: Docker runtime verification and Render free-tier memory
  against the 200 MB workbook upload limit remain pending for production release.

## [0.1.0]

### Baseline

Existing application functionality identified through source-code inspection:

- Discover Directories module.
- Excel workbook upload and column mapping.
- Directory discovery through supported search providers.
- Free versus paid directory detection.
- Existing directory filtering and competitor exclusion.
- Directory selection and updated workbook download.
- Find Local Businesses module.
- Local business discovery and website SEO analysis.
- Contact information extraction.
- CSV and XLSX export.
- Job progress tracking and cancellation.
- Country, state and town location pickers.
- Agent registration and heartbeat API.
- Render deployment configuration.

### Security

- Token-based API authentication.
- Configurable cross-origin request controls.

### Architecture and Privacy

- Temporary client workbook processing.
- In-memory job management.
- No persistent client database by design.
- Application session data is not intended to survive service restarts.
- Client data loss on service restart is accepted behaviour.

### Scope

- Automated citation submission is excluded.
- Standalone Citation Verification is excluded.

Baseline documentation date: November 30, 2026.

Existing functionality is documented from source-code inspection. Runtime verification remains pending.
