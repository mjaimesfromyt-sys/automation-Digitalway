# Online deployment foundation

The project has a deployable FastAPI cloud API in `cloud_server.py`. It stores agent/job metadata only; workbooks, Excel access, Chrome profiles, CAPTCHA handling, and Playwright remain on Windows local agents.

## Deploy on Render with FastAPI

1. In Render, choose New + -> Blueprint and select this repository.
2. Render reads `render.yaml` and creates the FastAPI web service.
3. Set `CLOUD_CORS_ORIGINS` to the exact HTTPS dashboard origin.
4. Keep the generated `CLOUD_API_TOKEN` secret.
5. Verify `https://YOUR-RENDER-SERVICE.onrender.com/health`.

Expected response:

```json
{"status":"ok","service":"cloud-api"}
```

The current API stores state in process memory. Production collaboration needs Render Postgres because memory is lost on restart or deploy.

The local agent still needs a secure outbound client that registers, sends heartbeats, and publishes job events. Do not expose the local `web_app.py` directly to the Internet.
