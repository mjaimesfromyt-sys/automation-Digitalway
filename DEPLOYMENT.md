# Online deployment foundation

The project has a deployable FastAPI cloud API in `cloud_server.py`. It stores agent/job metadata only; workbooks, Excel access, Chrome profiles, CAPTCHA handling, and Playwright remain on Windows local agents.

All client workbook processing is temporary and in-memory. Uploaded workbooks, generated exports, and job results are deleted after use or when they expire, and are lost on service restart. No persistent client database, job history, or lead history is used.

## Deploy on Render with FastAPI

1. In Render, choose New + -> Blueprint and select this repository.
2. Render reads `render.yaml` and creates the FastAPI web service.
3. Set `CLOUD_CORS_ORIGINS` to the exact HTTPS dashboard origin.
4. Keep the generated `CLOUD_API_TOKEN` secret.
5. Open `https://YOUR-RENDER-SERVICE.onrender.com/dashboard` for the hosted dashboard.
6. Verify `https://YOUR-RENDER-SERVICE.onrender.com/health`.

Legacy agent support is **disabled by default** (`LEGACY_AGENTS_ENABLED=false`). Legacy agent endpoints fail closed when disabled: they cannot create jobs, modify records, or bypass admission limits. Enable only if you are actively using the Windows local-agent workflow and understand the associated ownership limitations. Legacy agent capability authentication is deferred until the editable agent client source is available.

The hosted dashboard can select an online Windows agent, create a local-business discovery job, and poll its Render job status. The local agent must be running with `CLOUD_API_URL` and `CLOUD_API_TOKEN`.

The current API stores state in process memory. Production collaboration needs Render Postgres because memory is lost on restart or deploy.

## Workbook limits

- Maximum raw workbook upload: `MAX_WORKBOOK_MB` (default 200 MB).
- Maximum expanded archive: `MAX_TEMP_STORAGE_MB` (default 1024 MB temporary aggregate).
- The workbook-specific upload limit is separate from the general API request-body limit (`MAX_REQUEST_BODY_MB`, default 8 MB) and does not override it.
- Render free-tier memory and ephemeral-disk capacity have not been verified against the 200 MB upload limit; size limits are provisional, not hosting-capacity guarantees.

## Windows agent

```powershell
[Environment]::SetEnvironmentVariable("CLOUD_API_URL", "https://local-citation-automation-api.onrender.com", "User")
[Environment]::SetEnvironmentVariable("CLOUD_API_TOKEN", "YOUR_RENDER_TOKEN", "User")
```

Start polling from the project directory:

```powershell
python -c "from pathlib import Path; from local_agent import LocalAgent; LocalAgent(Path('.')).run_cloud_polling()"
```

Do not expose the local `web_app.py` directly to the Internet.

## Privacy and data lifecycle

This application processes client workbook data, search results and job metadata temporarily in process memory and in a private temporary directory. No permanent client database, job history or lead history is stored.

### What is temporarily processed

- **Uploaded client workbooks** — streamed to a private temp file, validated and parsed, then deleted when the upload expires (4 hours by default, configurable via `UPLOAD_TTL_SECONDS`), is explicitly cleared, or the server restarts.
- **Citation discovery results** — held in memory per job, trimmed to `MAX_JOB_RESULTS` (default 5 000), removed when the job expires or is cleared.
- **Local business leads** — held in memory per job, removed when the job expires or is cleared.
- **Generated export files** — written to temp storage, deleted after the download completes (via background task) or when the upload expires.
- **Job metadata and search inputs** — in-memory only, lost on restart.
- **Third-party search-provider queries** — sent to the configured provider (Tavily, Brave, Google Places) with the search parameters; retention is governed by that provider's policy and not by this application.

### Retention and cleanup

| Trigger | What is cleaned up |
|---|---|
| Upload TTL expires (`UPLOAD_TTL_SECONDS`) | Temp workbook file removed from disk; entry removed from `CITATION_UPLOADS` |
| Job TTL expires (`JOB_TTL_SECONDS`) | Job entry removed from `JOBS`; admission slot released |
| Owner session expires (`OWNER_TTL_SECONDS`) | Session entry removed from `_OWNERS` (if no live resources remain) |
| Explicit "Clear workspace" action | Inactive uploads and terminal-state jobs removed; active jobs cancelled |
| Temporary storage limit reached | Oldest inactive uploads removed until under `MAX_TEMP_STORAGE_MB` / `MAX_TEMP_UPLOADS` |
| Server restart | All in-memory state (jobs, uploads, sessions) lost; startup scan removes orphaned temp files from disk |

### Limitations

- Cleanup during a **forced process termination** (e.g. `SIGKILL`, Render memory-killer) does not run; orphaned temp files are cleaned up on the next startup.
- Active jobs are preserved during "Clear workspace" and are stopped via the cancellation mechanism; the worker thread removes them from `JOBS` when it finishes.
- No guarantee that a third-party search provider will not retain query data; see the provider's own privacy policy.

### Clear Workspace

The dashboard "Clear workspace" button calls `POST /api/workspace/clear` with the caller's ownership cookie. It:
- Cancels active jobs so they stop and release their admission slots.
- Removes finished (completed / failed / stopped) jobs belonging to the caller.
- Removes inactive uploaded workbooks and their temp files belonging to the caller.
- Does not remove active uploads currently being processed (mapping or citation application).
- Does not affect another authenticated user's workspace.
- Is idempotent: calling it again with no eligible data is safe and returns zero counts.

### Authentication and ownership

- Each API token maps to a stable owner identity derived with HMAC-SHA256.
- Uploads and jobs are owned by the owner; cross-owner access returns 404.
- Ownership sessions are stored in-memory with a TTL; expired sessions are pruned without affecting live resources.
