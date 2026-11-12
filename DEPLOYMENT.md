# Online deployment foundation

The project has a deployable FastAPI cloud API in `cloud_server.py`. It stores agent/job metadata only; workbooks, Excel access, Chrome profiles, CAPTCHA handling, and Playwright remain on Windows local agents.

## Deploy on Render with FastAPI

1. In Render, choose New + -> Blueprint and select this repository.
2. Render reads `render.yaml` and creates the FastAPI web service.
3. Set `CLOUD_CORS_ORIGINS` to the exact HTTPS dashboard origin.
4. Keep the generated `CLOUD_API_TOKEN` secret.
5. Open `https://YOUR-RENDER-SERVICE.onrender.com/dashboard` for the hosted dashboard.
6. Verify `https://YOUR-RENDER-SERVICE.onrender.com/health`.

The hosted dashboard can select an online Windows agent, create a local-business discovery job, and poll its Render job status. The local agent must be running with `CLOUD_API_URL` and `CLOUD_API_TOKEN`.

The current API stores state in process memory. Production collaboration needs Render Postgres because memory is lost on restart or deploy.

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
