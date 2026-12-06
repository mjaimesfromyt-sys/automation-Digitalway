from __future__ import annotations

import logging
import csv
import io
import os
import re
import secrets
import tempfile
import threading
import time
import hashlib
import hmac
from io import BytesIO
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse
from typing import Any

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.concurrency import run_in_threadpool
from starlette.background import BackgroundTask
from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
__version__ = "1.0.0"
app = FastAPI(title="Local Citation Automation Cloud API", version=__version__)
def _validated_origins() -> list[str]:
    origins: list[str] = []
    for raw in os.getenv("CLOUD_CORS_ORIGINS", "http://localhost:3000").split(","):
        origin = raw.strip()
        if not origin:
            continue
        parsed = urlparse(origin)
        if (parsed.scheme not in {"http", "https"} or not parsed.netloc
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in {"", "/"} or parsed.params
                or parsed.query or parsed.fragment or parsed.hostname is None):
            raise RuntimeError("Invalid CLOUD_CORS_ORIGINS configuration")
        canonical = f"{parsed.scheme}://{parsed.netloc}"
        if canonical not in origins:
            origins.append(canonical)
    return origins


_origins = _validated_origins()
TOKEN = os.getenv("CLOUD_API_TOKEN", "")

def _bounded_int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(value, high))


MAX_REQUEST_BODY_MB = _bounded_int_env("MAX_REQUEST_BODY_MB", 8, 1, 64)
MAX_REQUEST_BODY_BYTES = MAX_REQUEST_BODY_MB * 1024 * 1024
RATE_WINDOW_SECONDS = _bounded_int_env("API_RATE_WINDOW_SECONDS", 60, 1, 3600)
AUTH_RATE_LIMIT = _bounded_int_env("API_AUTH_RATE_LIMIT", 60, 1, 10000)
PUBLIC_RATE_LIMIT = _bounded_int_env("API_PUBLIC_RATE_LIMIT", 120, 1, 10000)
MAX_RATE_KEYS = _bounded_int_env("API_MAX_RATE_KEYS", 4096, 128, 20000)
MAX_CONCURRENT_JOBS = _bounded_int_env("MAX_CONCURRENT_JOBS", 4, 1, 32)
MAX_CONCURRENT_WORKERS = _bounded_int_env("MAX_CONCURRENT_WORKERS", 4, 1, 32)
MAX_JOBS_PER_OWNER = _bounded_int_env("MAX_JOBS_PER_OWNER", 2, 1, 16)
MAX_EXPORT_ROWS = _bounded_int_env("MAX_EXPORT_ROWS", 5000, 1, 50000)
MAX_EXPORT_CELL_TEXT = _bounded_int_env("MAX_EXPORT_CELL_TEXT", 32767, 256, 32767)
MAX_EXPORT_CELLS = _bounded_int_env("MAX_EXPORT_CELLS", 250000, 1000, 2000000)
MAX_EXPORT_BYTES = _bounded_int_env("MAX_EXPORT_MB", 200, 1, 512) * 1024 * 1024
LEGACY_AGENTS_ENABLED = os.getenv("LEGACY_AGENTS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
if MAX_JOBS_PER_OWNER > MAX_CONCURRENT_JOBS:
    MAX_JOBS_PER_OWNER = MAX_CONCURRENT_JOBS


class RequestBodyLimitMiddleware:
    def __init__(self, app: ASGIApp, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        limit = MAX_WORKBOOK_BYTES if path == "/api/citations/upload" else self.limit
        content_length = next((value for key, value in scope.get("headers", []) if key.lower() == b"content-length"), None)
        if content_length is not None:
            try:
                if int(content_length) > limit:
                    response = Response("Request body is too large", status_code=413)
                    await response(scope, receive, send)
                    return
            except ValueError:
                response = Response("Invalid Content-Length", status_code=400)
                await response(scope, receive, send)
                return
        total = 0
        exhausted = False

        async def limited_receive() -> Message:
            nonlocal total, exhausted
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body", b"")
                total += len(body)
                if total > limit:
                    exhausted = True
                    raise HTTPException(413, "Request body is too large")
                if not message.get("more_body", False):
                    exhausted = True
            return message

        async def secure_send(message: Message):
            if message.get("type") == "http.response.start":
                owner_cookie = scope.get("state", {}).get("owner_cookie")
                if owner_cookie:
                    headers = list(message.get("headers", []))
                    headers.append((b"set-cookie", owner_cookie.encode("ascii")))
                    message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, limited_receive, secure_send)
        except HTTPException as exc:
            if exc.status_code == 413:
                response = Response("Request body is too large", status_code=413)
                await response(scope, receive, send)
                return
            raise


app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_credentials=True, allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type", "X-Filename"])
app.add_middleware(RequestBodyLimitMiddleware, limit=MAX_REQUEST_BODY_BYTES)

LOCAL_DEVELOPMENT = os.getenv("CLOUD_LOCAL_DEVELOPMENT", "").strip().lower() in {"1", "true", "yes", "on"}
COOKIE_SECURE = not LOCAL_DEVELOPMENT
OWNER_COOKIE = "cw_owner"
OWNER_TTL_SECONDS = 4 * 3600
MAX_OWNER_SESSIONS = max(1, min(int(os.getenv("MAX_OWNER_SESSIONS", "1000")), 10000))
JOB_ID_RE = re.compile(r"^job-[A-Za-z0-9_-]{16,120}$")
UPLOAD_ID_RE = re.compile(r"^wb-[A-Za-z0-9_-]{16,120}$")
AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{2,119}$")
AGENTS: dict[str, dict[str, Any]] = {}
JOBS: dict[str, dict[str, Any]] = {}
_STATE_LOCK = threading.RLock()
_OWNERS: dict[str, dict[str, Any]] = {}
logger = logging.getLogger("local_citation.discovery")



@app.exception_handler(Exception)
async def sanitized_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled API exception on %s", request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"}, headers={"Cache-Control": "no-store"})


def _parse_bearer(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(401, "Authentication required")
    try:
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise ValueError
        token = parts[1]
        token.encode("ascii")
    except (UnicodeEncodeError, ValueError):
        raise HTTPException(401, "Invalid authorization header")
    return token


def _token_owner(token: str) -> str:
    return hmac.new(TOKEN.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def _owner_has_live_resources(owner: str) -> bool:
    return any(
        item.get("owner") == owner and (
            item.get("status") in {"queued", "running"} or item.get("results")
        )
        for item in JOBS.values()
    ) or any(item.get("owner") == owner for item in CITATION_UPLOADS.values())


def _prune_owners(now: float | None = None) -> None:
    now = now or time.time()
    with _STATE_LOCK:
        for key, value in list(_OWNERS.items()):
            if now - value["last_seen"] > OWNER_TTL_SECONDS and not _owner_has_live_resources(key):
                _OWNERS.pop(key, None)


def _get_owner(token: str, cookie: str | None, response: Response) -> str:
    if not TOKEN:
        raise HTTPException(503, "Authentication is unavailable")
    if not hmac.compare_digest(token, TOKEN):
        raise HTTPException(401, "Invalid API token")
    with _STATE_LOCK:
        now = time.time()
        _prune_owners(now)
        owner = cookie if cookie and re.fullmatch(r"[A-Fa-f0-9]{64}", cookie) else None
        entry = _OWNERS.get(owner) if owner else None
        if entry and hmac.compare_digest(entry["token_owner"], _token_owner(token)):
            entry["last_seen"] = now
            return owner
        removable = [(key, value) for key, value in _OWNERS.items() if not _owner_has_live_resources(key)]
        if len(_OWNERS) >= MAX_OWNER_SESSIONS:
            if not removable:
                raise HTTPException(503, "Authentication capacity is temporarily unavailable")
            oldest = min(removable, key=lambda item: item[1].get("last_seen", item[1]["created"]))
            _OWNERS.pop(oldest[0], None)
        owner = secrets.token_hex(32)
        _OWNERS[owner] = {"created": now, "last_seen": now, "token_owner": _token_owner(token)}
        cookie_response = Response()
        cookie_response.set_cookie(OWNER_COOKIE, owner, max_age=OWNER_TTL_SECONDS, httponly=True,
                                   samesite="strict", secure=COOKIE_SECURE)
        response.headers["set-cookie"] = cookie_response.headers["set-cookie"]
        return owner


def require_token(
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
    owner_cookie: str | None = Cookie(default=None, alias=OWNER_COOKIE),
) -> str:
    existing = getattr(request.state, "owner", None)
    if existing:
        return existing
    token = _parse_bearer(authorization)
    _rate_limit(request, "auth", AUTH_RATE_LIMIT)
    owner = _get_owner(token, owner_cookie, response)
    request.state.owner = owner
    cookie = response.headers.get("set-cookie")
    if cookie:
        request.state.owner_cookie = cookie
    return owner


def _require_job_id(job_id: str) -> str:
    if not JOB_ID_RE.fullmatch(job_id):
        raise HTTPException(422, "Invalid job identifier")
    return job_id


def _require_upload_id(upload_id: str) -> str:
    if not UPLOAD_ID_RE.fullmatch(upload_id):
        raise HTTPException(422, "Invalid upload identifier")
    return upload_id


def _owned_upload(upload_id: str, owner: str) -> dict[str, Any]:
    _require_upload_id(upload_id)
    with _STATE_LOCK:
        upload = CITATION_UPLOADS.get(upload_id)
        if not upload or upload.get("owner") != owner:
            raise HTTPException(404, "Workbook not found or expired.")
        return upload


def _owned_job(job_id: str, owner: str) -> dict[str, Any]:
    _require_job_id(job_id)
    with _STATE_LOCK:
        job = JOBS.get(job_id)
        if not job or job.get("owner") != owner:
            raise HTTPException(404, "Job not found")
        return job


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: scrub(v) for k, v in value.items() if k not in {"owner", "token_owner", "agent_capability", "_admission_reserved", "_worker_reserved"}}
        if isinstance(value, list):
            return [scrub(v) for v in value]
        return value
    return scrub(job)


_RATE_LIMITS: dict[str, tuple[float, int]] = {}
_JOB_ADMISSION = threading.BoundedSemaphore(MAX_CONCURRENT_JOBS)
_JOB_WORKERS = threading.BoundedSemaphore(min(MAX_CONCURRENT_WORKERS, MAX_CONCURRENT_JOBS))


def _peer_key(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _rate_limit(request: Request, bucket: str, limit: int) -> None:
    now = time.monotonic()
    key = f"{bucket}:{_peer_key(request)}"
    with _STATE_LOCK:
        if len(_RATE_LIMITS) >= MAX_RATE_KEYS and key not in _RATE_LIMITS:
            oldest = min(_RATE_LIMITS, key=lambda item: _RATE_LIMITS[item][0])
            _RATE_LIMITS.pop(oldest, None)
        start, count = _RATE_LIMITS.get(key, (now, 0))
        if now - start >= RATE_WINDOW_SECONDS:
            start, count = now, 0
        if count >= limit:
            retry = max(1, int(RATE_WINDOW_SECONDS - (now - start) + 0.999))
            raise HTTPException(429, "Rate limit exceeded", headers={"Retry-After": str(retry)})
        _RATE_LIMITS[key] = (start, count + 1)


def _reserve_job(owner: str) -> None:
    if not _JOB_ADMISSION.acquire(blocking=False):
        raise HTTPException(429, "Job capacity is temporarily full", headers={"Retry-After": "15"})
    with _STATE_LOCK:
        count = sum(1 for job in JOBS.values() if job.get("owner") == owner and job.get("_admission_reserved"))
        if count >= MAX_JOBS_PER_OWNER:
            _JOB_ADMISSION.release()
            raise HTTPException(429, "Your job capacity is temporarily full", headers={"Retry-After": "15"})


def _release_job(job: dict[str, Any]) -> None:
    with _STATE_LOCK:
        if job.pop("_admission_reserved", False):
            _JOB_ADMISSION.release()


def _run_bounded_worker(job_id: str, worker, item) -> None:
    if not _JOB_WORKERS.acquire(blocking=False):
        with _STATE_LOCK:
            job = JOBS.get(job_id)
            if job:
                job.update(status="failed", message="Worker capacity unavailable")
                _release_job(job)
        return
    try:
        worker(job_id, item)
    except Exception:
        with _STATE_LOCK:
            job = JOBS.get(job_id)
            if job:
                job.update(status="failed", message="Job failed")
    finally:
        _JOB_WORKERS.release()
        with _STATE_LOCK:
            job = JOBS.get(job_id)
            if job:
                _release_job(job)


class AgentRegistration(BaseModel):
    agent_id: str = Field(min_length=3, max_length=120)
    name: str = Field(min_length=1, max_length=120)
    version: str = Field(default="0.1.0", max_length=40)


class NearbyPlace(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    km: float = Field(ge=0, le=500)


class OnlineBusinessSearch(BaseModel):
    category: str = Field(min_length=1, max_length=200)
    town: str = Field(min_length=1, max_length=120)
    state: str = Field(min_length=1, max_length=80)
    country: str = Field(min_length=1, max_length=80)
    provider: str = Field(default="Tavily", pattern=r"^(Google Places|Tavily|Brave)$")
    target: int = Field(default=25, ge=1, le=200)
    mode: str = Field(default="standard", pattern=r"^(quick|standard|deep)$")
    radius_km: int = Field(default=10, ge=5, le=50)
    expand_suburbs: bool = False
    osm_center: list[float] | None = Field(default=None, min_length=2, max_length=2)
    osm_elements: list[dict[str, Any]] | None = Field(default=None, max_length=1000)
    nearby: list[NearbyPlace] | None = Field(default=None, max_length=300)


class JobCreate(BaseModel):
    agent_id: str = Field(min_length=3, max_length=120)
    kind: str = Field(pattern=r"^(local_businesses|directories)$")
    parameters: dict[str, Any] = Field(default_factory=dict)


class JobEvent(BaseModel):
    job_id: str = Field(min_length=3, max_length=120)
    status: str = Field(min_length=1, max_length=40)
    message: str = Field(default="", max_length=2000)
    current: int = Field(default=0, ge=0)
    total: int | None = Field(default=None, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)


@app.get("/dashboard", include_in_schema=False)
def dashboard() -> Any:
    from fastapi.responses import HTMLResponse
    return HTMLResponse((ROOT / "dashboard.html").read_text(encoding="utf-8"), headers={
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; connect-src 'self' https://nominatim.openstreetmap.org https://overpass-api.de https://overpass.kumi.systems; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    })


@app.get("/dashboard.js", include_in_schema=False)
def dashboard_js() -> Any:
    return Response((ROOT / "dashboard.js").read_bytes(), media_type="application/javascript", headers={
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; connect-src 'self' https://nominatim.openstreetmap.org https://overpass-api.de https://overpass.kumi.systems; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    })


ASSETS = {"digitalway-logo.png", "digitalway-icon.png", "digitalway-favicon.png"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Any:
    return Response((ROOT / "assets" / "favicon.ico").read_bytes(), media_type="image/x-icon", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/assets/{name}", include_in_schema=False)
def asset(name: str) -> Any:
    if name not in ASSETS: raise HTTPException(404, "Not found")
    return Response((ROOT / "assets" / name).read_bytes(), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


_OSM_STATUS: tuple[bool, float, dict[str, str]] = (False, 0.0, {})


# ---- Directory discovery for uploaded client workbooks ---------------------------------------------------------
# Uploaded workbooks are streamed to private temporary files (not kept in RAM, so large files cannot exhaust
# the server's memory) and deleted after a few hours or when the server restarts.
CITATION_UPLOADS: dict[str, dict[str, Any]] = {}
MAX_WORKBOOK_MB = int(os.getenv("MAX_WORKBOOK_MB", "200"))
MAX_WORKBOOK_BYTES = MAX_WORKBOOK_MB * 1024 * 1024
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "citation_uploads")
UPLOAD_TTL_SECONDS = 4 * 3600
MAX_TEMP_UPLOADS = _bounded_int_env("MAX_TEMP_UPLOADS", 40, 4, 200)
MAX_TEMP_BYTES = _bounded_int_env("MAX_TEMP_STORAGE_MB", 1024, 256, 4096) * 1024 * 1024
MAX_JOBS = _bounded_int_env("MAX_JOBS", 200, 8, 2000)
JOB_TTL_SECONDS = _bounded_int_env("JOB_TTL_SECONDS", 4 * 3600, 600, 86400)
MAX_JOB_RESULTS = _bounded_int_env("MAX_JOB_RESULTS", 5000, 50, 50000)
CANCELLED_JOBS: set[str] = set()


def _discard_upload(key: str) -> None:
    entry = CITATION_UPLOADS.pop(key, None)
    if entry:
        try: os.remove(entry["path"])
        except OSError: pass


def _temp_bytes() -> int:
    return sum(int(item.get("size", 0)) for item in CITATION_UPLOADS.values())


def _prune_jobs() -> None:
    now = time.time()
    with _STATE_LOCK:
        for key, item in list(JOBS.items()):
            updated = item.get("updated_at") or item.get("created") or 0
            try:
                updated = float(updated)
            except (TypeError, ValueError):
                updated = 0
            if item.get("status") in {"queued", "running"}:
                continue
            if now - updated > JOB_TTL_SECONDS:
                JOBS.pop(key, None)
                CANCELLED_JOBS.discard(key)
        if len(JOBS) > MAX_JOBS:
            removable = [k for k, v in JOBS.items() if v.get("status") not in {"queued", "running"}]
            while len(JOBS) > MAX_JOBS and removable:
                JOBS.pop(min(removable, key=lambda k: JOBS[k].get("updated_at", 0)), None)
                removable = [k for k, v in JOBS.items() if v.get("status") not in {"queued", "running"}]


def _trim_job_results(job: dict[str, Any]) -> None:
    for key in ("results", "export_rows"):
        value = job.get(key)
        if isinstance(value, list) and len(value) > MAX_JOB_RESULTS:
            job[key] = value[:MAX_JOB_RESULTS]
            job["results_truncated"] = True
    if job.get("results_truncated"):
        job["message"] = (job.get("message") or "") + " · Results truncated to the first " + str(MAX_JOB_RESULTS) + " records"


def _prune_uploads() -> None:
    now = time.time()
    with _STATE_LOCK:
        expired = [k for k, v in CITATION_UPLOADS.items() if now - v["created"] > UPLOAD_TTL_SECONDS and not v.get("active")]
        for key in expired: _discard_upload(key)
        inactive = [k for k, v in CITATION_UPLOADS.items() if not v.get("active")]
        while (len(CITATION_UPLOADS) > MAX_TEMP_UPLOADS or _temp_bytes() > MAX_TEMP_BYTES) and inactive:
            key = min(inactive, key=lambda k: CITATION_UPLOADS[k]["created"])
            inactive.remove(key); _discard_upload(key)


class DirectoryDiscovery(BaseModel):
    upload_id: str = Field(min_length=3, max_length=120)
    category: str = Field(min_length=1, max_length=200)
    city: str = Field(default="", max_length=120)
    state: str = Field(default="", max_length=80)
    country: str = Field(min_length=1, max_length=80)
    competitors: str = Field(default="", max_length=5000)
    provider: str = Field(default="Tavily", pattern=r"^(Tavily|Brave)$")
    target: int = Field(default=20, ge=1, le=100)


class DirectoryApproval(BaseModel):
    job_id: str = Field(min_length=3, max_length=120)
    indexes: list[int] = Field(min_length=1, max_length=200)
    month_label: str | None = Field(default=None, max_length=60)


class WorkbookMapping(BaseModel):
    sheet: str = Field(min_length=1, max_length=120)
    header_row: int = Field(ge=1, le=1000)
    columns: dict[str, str] = Field(min_length=1, max_length=10)


def _workbook_result(upload_id: str) -> dict[str, Any]:
    upload = CITATION_UPLOADS[upload_id]; info = upload["info"]
    client = {k: info["client"].get(k, "") for k in ("name", "website", "category", "phone", "address")}
    return {"upload_id": upload_id, "sheet": info["sheet"], "existing_count": len(info["existing"]), "client": client,
            "town": info["town"], "state": info["state"], "size_mb": round(upload["size"] / 1048576, 1)}


@app.post("/api/citations/upload", dependencies=[Depends(require_token)], include_in_schema=False)
async def upload_workbook(request: Request, x_filename: str = Header(default="workbook.xlsx"), owner: str = Depends(require_token)) -> dict[str, Any]:
    _rate_limit(request, "upload", AUTH_RATE_LIMIT)
    filename = unquote(x_filename or "workbook.xlsx")
    if not re.search(r"\.xlsx$", filename, re.I) or any(ord(char) < 32 for char in filename) or os.path.basename(filename) != filename:
        raise HTTPException(422, "Only safe .xlsx filenames are supported.")
    """Upload a client workbook (raw .xlsx body), streamed to a private temp file. Returns what its Local Citations sheet holds."""
    _rate_limit(request, "upload", AUTH_RATE_LIMIT)
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > MAX_WORKBOOK_BYTES:
                raise HTTPException(413, "The workbook is too large")
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length")
    _prune_uploads()
    os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
    upload_id = f"wb-{secrets.token_urlsafe(12)}"
    path = os.path.join(UPLOAD_DIR, upload_id + ".xlsx"); size = 0; head = b""
    try:
        with open(path, "wb") as handle:
            async for chunk in request.stream():
                size += len(chunk)
                if size > MAX_WORKBOOK_BYTES: raise HTTPException(413, f"The workbook is larger than {MAX_WORKBOOK_MB} MB.")
                if len(head) < 4: head += chunk[:4]
                handle.write(chunk)
        if not size: raise HTTPException(400, "The file is empty.")
        if not head.startswith(b"PK"): raise HTTPException(400, "Please upload an Excel .xlsx file.")
        from citation_discovery import read_workbook
        try: info = await run_in_threadpool(read_workbook, path)
        except ValueError as exc: info = None; mapping_error = str(exc)
        except Exception as exc: raise HTTPException(422, f"Could not read this workbook: {type(exc).__name__}")
    except BaseException:
        try: os.remove(path)
        except OSError: pass
        raise
    with _STATE_LOCK:
        if _temp_bytes() + size > MAX_TEMP_BYTES:
            try: os.remove(path)
            except OSError: pass
            raise HTTPException(413, "Temporary workbook storage capacity is full.")
        CITATION_UPLOADS[upload_id] = {"path": path, "size": size, "info": info, "owner": owner, "filename": filename[:150] or "workbook.xlsx", "created": time.time(), "active": False}
    if info is None:
        from openpyxl import load_workbook
        book = await run_in_threadpool(load_workbook, path, read_only=True)
        sheets = book.sheetnames; book.close()
        return {"upload_id": upload_id, "needs_mapping": True, "sheets": sheets, "detail": mapping_error}
    return _workbook_result(upload_id)


@app.post("/api/citations/{upload_id}/map", dependencies=[Depends(require_token)], include_in_schema=False)
async def map_workbook(upload_id: str, item: WorkbookMapping, owner: str = Depends(require_token)) -> dict[str, Any]:
    upload = _owned_upload(upload_id, owner)
    from citation_discovery import read_workbook
    with _STATE_LOCK: upload["active"] = True
    try:
        upload["info"] = await run_in_threadpool(read_workbook, upload["path"], item.sheet, item.header_row, item.columns)
    except ValueError as exc: raise HTTPException(422, str(exc))
    finally:
        with _STATE_LOCK: upload["active"] = False
    return _workbook_result(upload_id)


def run_directory_discovery(job_id: str, item: DirectoryDiscovery) -> None:
    job = JOBS[job_id]; upload = CITATION_UPLOADS.get(item.upload_id)
    job.update(status="running", message="Searching for directories", current=0, total=item.target)
    try:
        from citation_discovery import discover_directories
        competitors = [line.strip() for line in item.competitors.splitlines() if line.strip()]
        def progress(message: str, count: int, metrics: dict[str, Any] | None = None) -> None:
            job.update(message=message, current=count)
            if metrics: job["metrics"] = metrics
        results, errors = discover_directories(upload["info"], item.category, item.city, item.state, item.country, competitors,
                                               os.getenv("SEARCH_API_KEY", ""), item.provider, item.target, progress, lambda: job_id in CANCELLED_JOBS)
        stopped = job_id in CANCELLED_JOBS
        job.update(status="stopped" if stopped else "completed", results=results, errors=errors, current=len(results), updated_at=datetime.now(timezone.utc).isoformat(),
                   message=("Stopped. " if stopped else "") + f"Found {len(results)} new director{'y' if len(results) == 1 else 'ies'} the client is not listed on"
                           + (f" · {sum(r['free'] in ('Yes', 'Freemium') for r in results)} free/freemium" if results else "")
                           + (f" · {job.get('metrics', {}).get('paid_skipped', 0)} paid skipped" if job.get('metrics', {}).get('paid_skipped') else ""))
    except Exception:
        job.update(status="failed", message="Directory discovery failed")


@app.post("/api/citations/discover", dependencies=[Depends(require_token)], include_in_schema=False)
def discover_citations(item: DirectoryDiscovery, request: Request, owner: str = Depends(require_token)) -> dict[str, Any]:
    _prune_jobs()
    with _STATE_LOCK:
        active = sum(1 for item in JOBS.values() if item.get("status") in {"queued", "running"})
        if active >= MAX_CONCURRENT_JOBS:
            raise HTTPException(429, "Job capacity is temporarily full", headers={"Retry-After": "15"})
    upload = _owned_upload(item.upload_id, owner)
    if upload["info"] is None: raise HTTPException(409, "Map the workbook columns first.")
    if not os.getenv("SEARCH_API_KEY"): raise HTTPException(503, "SEARCH_API_KEY is not configured on Render")
    _rate_limit(request, "discovery", AUTH_RATE_LIMIT)
    _reserve_job(owner)
    job_id = f"job-{secrets.token_urlsafe(12)}"
    with _STATE_LOCK:
        JOBS[job_id] = {"id": job_id, "owner": owner, "kind": "directories", "upload_id": item.upload_id, "status": "queued", "message": "Queued", "current": 0, "total": item.target, "events": [], "_admission_reserved": True}
        result = _public_job(JOBS[job_id])
    try:
        threading.Thread(target=lambda: _run_bounded_worker(job_id, run_directory_discovery, item), daemon=True).start()
    except Exception:
        with _STATE_LOCK:
            job = JOBS.pop(job_id, None)
            if job: _release_job(job)
        raise HTTPException(503, "Could not start job")
    return result


@app.post("/api/jobs/{job_id}/stop", dependencies=[Depends(require_token)], include_in_schema=False)
def stop_job(job_id: str, owner: str = Depends(require_token)) -> dict[str, Any]:
    job = _owned_job(job_id, owner)
    with _STATE_LOCK:
        CANCELLED_JOBS.add(job_id); job["message"] = "Stopping…"
        return _public_job(job)


@app.post("/api/citations/{upload_id}/apply", dependencies=[Depends(require_token)], include_in_schema=False)
def apply_citations(upload_id: str, item: DirectoryApproval, owner: str = Depends(require_token)) -> Any:
    """Download the uploaded workbook with the selected directories added to its Local Citations sheet."""
    upload = _owned_upload(upload_id, owner); job = _owned_job(item.job_id, owner)
    if job.get("upload_id") != upload_id: raise HTTPException(409, "Run the discovery for this workbook first.")
    with _STATE_LOCK: upload["active"] = True
    if upload["info"] is None: raise HTTPException(409, "Map the workbook columns first.")
    if not job or job.get("upload_id") != upload_id or not job.get("results"): raise HTTPException(409, "Run the discovery for this workbook first.")
    results = job["results"]
    chosen = [results[i] for i in dict.fromkeys(item.indexes) if 0 <= i < len(results)]
    from citation_discovery import add_directories
    out_path = os.path.join(UPLOAD_DIR, f"out-{secrets.token_urlsafe(8)}.xlsx")
    try:
        add_directories(upload["path"], upload["info"], chosen, item.month_label, out_path=out_path)
    except ValueError as exc:
        try: os.remove(out_path)
        except OSError: pass
        raise HTTPException(422, str(exc))
    base = re.sub(r"\.xlsx$", "", upload["filename"], flags=re.I)
    name = re.sub(r"[^\w .()-]", "_", f"{base} - updated.xlsx")
    def cleanup_output():
        try: os.remove(out_path)
        except OSError: pass
        with _STATE_LOCK: upload["active"] = False
    return FileResponse(out_path, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=name,
                        headers={"Cache-Control": "no-store"}, background=BackgroundTask(cleanup_output))


@app.get("/api/osm-query", dependencies=[Depends(require_token)], include_in_schema=False)
def osm_query(category: str, lat: float, lon: float, radius_km: float = 10) -> dict[str, Any]:
    """Overpass query for the browser to run (public Overpass servers throttle shared cloud IPs)."""
    from local_business_discovery import OVERPASS_SERVERS, _osm_query
    radius = min(50.0, max(1.0, radius_km) * 4)
    suburbs = f'[out:json][timeout:20];node(around:{int(radius * 1000)},{lat},{lon})[place~"^(suburb|town|village|city|neighbourhood|hamlet)$"][name];out;'
    return {"query": _osm_query(category, (lat, lon), radius), "suburbs_query": suburbs, "radius_km": radius, "servers": list(OVERPASS_SERVERS)}


# ---- Location pickers (country -> state/region -> town), from the bundled place data -------------------------
_PLACE_LISTS: dict[str, Any] = {}


@app.get("/api/categories", include_in_schema=False)
def business_categories() -> Any:
    """Business categories for the Lead Finder category picker (users can still type their own)."""
    if "categories" not in _PLACE_LISTS:
        lines = (ROOT / "assets" / "business_categories.txt").read_text(encoding="utf-8").splitlines()
        _PLACE_LISTS["categories"] = sorted({line.strip() for line in lines if line.strip() and not line.startswith("#")}, key=str.lower)
    return JSONResponse(_PLACE_LISTS["categories"], headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/places/countries", include_in_schema=False)
def place_countries() -> Any:
    from local_business_discovery import list_countries
    if "countries" not in _PLACE_LISTS: _PLACE_LISTS["countries"] = list_countries()
    return JSONResponse(_PLACE_LISTS["countries"], headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/places/regions", include_in_schema=False)
def place_regions(country: str) -> Any:
    from local_business_discovery import list_regions
    key = "r:" + country.strip().lower()
    if key not in _PLACE_LISTS: _PLACE_LISTS[key] = list_regions(country)
    return JSONResponse(_PLACE_LISTS[key], headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/places/towns", include_in_schema=False)
def place_towns(country: str, region: str) -> Any:
    from local_business_discovery import list_towns
    key = f"t:{country.strip().lower()}:{region.strip().lower()}"
    if key not in _PLACE_LISTS:
        if len(_PLACE_LISTS) > 400: _PLACE_LISTS.clear()
        _PLACE_LISTS[key] = list_towns(country, region)
    return JSONResponse(_PLACE_LISTS[key], headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/providers", include_in_schema=False)
def providers() -> dict[str, Any]:
    """Which search providers are configured (never returns the keys themselves)."""
    global _OSM_STATUS
    ok, checked, detail = _OSM_STATUS
    if time.time() - checked > (600 if ok else 60):
        from local_business_discovery import osm_status
        detail = osm_status(); ok = "ok" in detail.values(); _OSM_STATUS = (ok, time.time(), detail)
    return {"google_places": bool(os.getenv("GOOGLE_PLACES_API_KEY")), "web_search": bool(os.getenv("SEARCH_API_KEY")), "openstreetmap": ok, "openstreetmap_servers": detail}


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "cloud-api", "version": __version__}


def run_online_business_search(job_id: str, item: OnlineBusinessSearch) -> None:
    job = JOBS[job_id]
    job.update(status="running", message="Searching for local businesses", current=0, total=item.target, diagnostics={"search_id": job_id, "mode": item.mode, "target": item.target, "radius_km": item.radius_km, "expand_suburbs": item.expand_suburbs, "queries": [], "provider_requests": 0, "candidates": 0, "rejected": 0, "qualified": 0})
    logger.info("search_id=%s mode=%s target=%s radius_km=%s expand_suburbs=%s provider=%s", job_id, item.mode, item.target, item.radius_km, item.expand_suburbs, item.provider)
    try:
        from local_business_discovery import discover_local_businesses, LEAD_COLUMNS
        def progress(message: str, count: int, metrics: dict[str, Any] | None = None) -> None:
            job.update(message=message, current=count)
            if metrics:
                job["metrics"] = metrics; job["diagnostics"].update(metrics)
        suburbs: list[str] = []
        known = sorted(((p.name, p.km) for p in item.nearby), key=lambda x: x[1]) if item.nearby else None   # [] / missing = unknown
        if known is None:
            from local_business_discovery import place_locate, place_nearby
            centre = tuple(item.osm_center) if item.osm_center else place_locate(item.town, item.state, item.country)
            if centre: known = [(n, km) for n, km in place_nearby(centre, min(50.0, item.radius_km * 4), item.country) if n.lower() != item.town.strip().lower()] or None
        job["diagnostics"]["nearby_source"] = "browser" if item.nearby else ("built-in" if known else "none")
        if item.expand_suburbs and item.mode != "quick":
            limit = 15 if item.mode == "deep" else 5
            if known is not None: suburbs = [n for n, km in known if km <= item.radius_km][:limit]
            elif _OSM_STATUS[0]:
                from local_business_discovery import nearby_suburbs
                job.update(message="Finding nearby suburbs")
                suburbs = nearby_suburbs(item.town, item.state, item.country, item.radius_km, limit=limit)
            job["diagnostics"]["suburbs"] = suburbs
        leads, errors = discover_local_businesses(item.category, item.town, item.state, item.country, os.getenv("SEARCH_API_KEY", ""), item.provider, item.target, progress, mode=item.mode, radius_km=item.radius_km, suburbs=suburbs, places_key=os.getenv("GOOGLE_PLACES_API_KEY", ""), use_osm=_OSM_STATUS[0], osm_data={"elements": item.osm_elements} if item.osm_elements is not None else None, osm_center=item.osm_center, known_suburbs=known)
        job["diagnostics"]["qualified"] = len(leads)
        message = f"Found all {len(leads)} local business leads" if len(leads) >= item.target else f"Found {len(leads)} of {item.target} leads. {errors[-1].split(':')[0] if errors else 'No more matching businesses were found'}."
        job.update(status="completed", message=message, current=len(leads), results=[dict(zip(LEAD_COLUMNS, lead.row(index))) for index, lead in enumerate(leads, 1)], errors=errors)
        job["export_rows"] = job["results"]
        _trim_job_results(job)
    except Exception:
        job.update(status="failed", message="Online business discovery failed", error="job_failed")


@app.post("/api/online/local-businesses", dependencies=[Depends(require_token)])
def online_businesses(item: OnlineBusinessSearch, request: Request, owner: str = Depends(require_token)) -> dict[str, Any]:
    _prune_jobs()
    with _STATE_LOCK:
        active = sum(1 for item in JOBS.values() if item.get("status") in {"queued", "running"})
        if active >= MAX_CONCURRENT_JOBS:
            raise HTTPException(429, "Job capacity is temporarily full", headers={"Retry-After": "15"})
    if item.provider == "Google Places" and not os.getenv("GOOGLE_PLACES_API_KEY"):
        raise HTTPException(503, "GOOGLE_PLACES_API_KEY is not configured on Render")
    if item.provider != "Google Places" and not os.getenv("SEARCH_API_KEY"):
        raise HTTPException(503, "SEARCH_API_KEY is not configured on Render")
    _rate_limit(request, "discovery", AUTH_RATE_LIMIT)
    _reserve_job(owner)
    job_id = f"job-{secrets.token_urlsafe(12)}"
    with _STATE_LOCK:
        JOBS[job_id] = {"id": job_id, "owner": owner, "kind": "local_businesses", "status": "queued", "message": "Queued", "current": 0, "total": item.target, "events": [], "_admission_reserved": True}
        result = _public_job(JOBS[job_id])
    try:
        threading.Thread(target=lambda: _run_bounded_worker(job_id, run_online_business_search, item), daemon=True).start()
    except Exception:
        with _STATE_LOCK:
            job = JOBS.pop(job_id, None)
            if job: _release_job(job)
        raise HTTPException(503, "Could not start job")
    return result


def _safe_export_filename(name: str, extension: str, fallback: str) -> str:
    value = unquote(str(name or "")).replace("\\", "_").replace("/", "_")
    value = "".join(char if ord(char) >= 32 else "_" for char in value)
    value = re.sub(r"[^\w .()-]", "_", value, flags=re.UNICODE).strip(" .")
    value = re.sub(r"\.(?:csv|xlsx)$", "", value, flags=re.I)
    return (value[:120] or fallback) + extension


def _sanitize_export_text(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.replace("\x00", "").replace("\r", " ").replace("\n", " ")
    stripped = text.lstrip(" \t\f\v")
    if stripped.startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _validated_export_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) > MAX_EXPORT_ROWS:
        raise HTTPException(413, "Export contains too many rows")
    total = 0
    output = []
    for row in rows:
        clean = {}
        for key, value in row.items():
            total += 1
            if total > MAX_EXPORT_CELLS:
                raise HTTPException(413, "Export contains too many cells")
            if not isinstance(key, str) or not isinstance(value, (str, int, float, bool)) and value is not None:
                raise HTTPException(422, "Export contains an unsupported value")
            if isinstance(value, str) and len(value) > MAX_EXPORT_CELL_TEXT:
                raise HTTPException(413, "Export contains an oversized cell")
            clean[key] = value
        output.append(clean)
    return output

@app.get("/api/jobs/{job_id}/export.csv", dependencies=[Depends(require_token)], include_in_schema=False)
def export_csv(job_id: str, owner: str = Depends(require_token)) -> Any:
    from local_business_discovery import LEAD_COLUMNS
    job = _owned_job(job_id, owner)
    if job.get("status") != "completed": raise HTTPException(409, "Job is not completed")
    rows = _validated_export_rows(job.get("export_rows", job.get("results", [])))
    csv_rows = [{key: _sanitize_export_text(value) for key, value in row.items()} for row in rows]
    output=io.StringIO(); writer=csv.DictWriter(output, fieldnames=LEAD_COLUMNS, extrasaction="ignore"); writer.writeheader(); writer.writerows(csv_rows)
    text = output.getvalue()
    if len(text.encode("utf-8")) > MAX_EXPORT_BYTES: raise HTTPException(413, "Export is too large")
    return Response(text, media_type="text/csv", headers={"Cache-Control": "no-store", "Content-Disposition": f"attachment; filename={_safe_export_filename(job_id, '.csv', 'local-business-leads')}"})


def _xlsx_response(rows: list[dict[str, Any]], name: str) -> Response:
    from local_business_discovery import LEAD_COLUMNS
    rows = _validated_export_rows(rows)
    columns = list(LEAD_COLUMNS) + [key for row in rows for key in row if key not in LEAD_COLUMNS]
    columns = list(dict.fromkeys(columns))
    if len(rows) * max(1, len(columns)) > MAX_EXPORT_CELLS:
        raise HTTPException(413, "Export contains too many cells")
    book = Workbook(); sheet = book.active; sheet.title = "Leads"; sheet.append(columns)
    for row in rows:
        values = []
        text_columns = []
        for index, column in enumerate(columns):
            value = row.get(column, "")
            if isinstance(value, str):
                value = value.replace("\x00", "").replace("\r", " ").replace("\n", " ")
                text_columns.append(index + 1)
            values.append(value)
        sheet.append(values)
        for column_index in text_columns:
            sheet.cell(sheet.max_row, column_index).data_type = "s"
    for cell in sheet[1]: cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"; sheet.auto_filter.ref = sheet.dimensions; buffer = BytesIO(); book.save(buffer)
    return Response(buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Cache-Control": "no-store", "Content-Disposition": f"attachment; filename={name}"})


class ExportRequest(BaseModel):
    rows: list[dict[str, Any]] = Field(max_length=5000)


@app.post("/api/export.xlsx", dependencies=[Depends(require_token)], include_in_schema=False)
def export_rows_xlsx(item: ExportRequest, owner: str = Depends(require_token)) -> Any:
    if not item.rows: raise HTTPException(400, "No rows to export")
    return _xlsx_response(item.rows, _safe_export_filename("local-business-leads", ".xlsx", "local-business-leads"))


@app.get("/api/jobs/{job_id}/export.xlsx", dependencies=[Depends(require_token)], include_in_schema=False)
def export_xlsx(job_id: str, owner: str = Depends(require_token)) -> Any:
    job = _owned_job(job_id, owner)
    if job.get("status") != "completed": raise HTTPException(409, "Job is not completed")
    return _xlsx_response(job.get("export_rows", job.get("results", [])), f"local-business-leads-{job_id}.xlsx")


@app.post("/api/agents/register", dependencies=[Depends(require_token)])
def register_agent(item: AgentRegistration) -> dict[str, Any]:
    if not LEGACY_AGENTS_ENABLED:
        raise HTTPException(503, "Legacy agent integration is disabled")
    now = datetime.now(timezone.utc).isoformat()
    AGENTS[item.agent_id] = {**item.model_dump(), "status": "online", "last_seen": now}
    return AGENTS[item.agent_id]


@app.post("/api/agents/{agent_id}/heartbeat", dependencies=[Depends(require_token)])
def heartbeat(agent_id: str) -> dict[str, Any]:
    if not LEGACY_AGENTS_ENABLED:
        raise HTTPException(503, "Legacy agent integration is disabled")
    if agent_id not in AGENTS:
        raise HTTPException(404, "Agent is not registered")
    AGENTS[agent_id].update(status="online", last_seen=datetime.now(timezone.utc).isoformat())
    return AGENTS[agent_id]


@app.get("/api/agents", dependencies=[Depends(require_token)])
def agents() -> list[dict[str, Any]]:
    if not LEGACY_AGENTS_ENABLED:
        raise HTTPException(503, "Legacy agent integration is disabled")
    with _STATE_LOCK:
        return [_public_job(agent) for agent in AGENTS.values()]


@app.post("/api/jobs/create", dependencies=[Depends(require_token)])
def create_job(item: JobCreate) -> dict[str, Any]:
    if not LEGACY_AGENTS_ENABLED:
        raise HTTPException(503, "Legacy agent integration is disabled")
    if item.agent_id not in AGENTS: raise HTTPException(404, "Agent is not registered")
    job_id = f"job-{secrets.token_urlsafe(12)}"
    JOBS[job_id] = {"id": job_id, "agent_id": item.agent_id, "kind": item.kind, "parameters": item.parameters, "status": "queued", "message": "Queued", "current": 0, "total": item.parameters.get("target"), "events": []}
    return JOBS[job_id]


@app.get("/api/agents/{agent_id}/commands", dependencies=[Depends(require_token)])
def agent_commands(agent_id: str) -> list[dict[str, Any]]:
    if not LEGACY_AGENTS_ENABLED:
        raise HTTPException(503, "Legacy agent integration is disabled")
    if agent_id not in AGENTS: raise HTTPException(404, "Agent is not registered")
    with _STATE_LOCK:
        return [_public_job(job) for job in JOBS.values() if job.get("agent_id") == agent_id and job.get("status") == "queued"]


@app.post("/api/jobs/events", dependencies=[Depends(require_token)])
def job_event(item: JobEvent, owner: str = Depends(require_token)) -> dict[str, Any]:
    job = _owned_job(item.job_id, owner); event = item.model_dump()
    with _STATE_LOCK:
        job.update(status=item.status, message=item.message, current=item.current, total=item.total, updated_at=datetime.now(timezone.utc).isoformat())
        if item.payload: job["payload"] = item.payload
        job["events"].append(event); job["events"] = job["events"][-200:]
        return _public_job(job)


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
def job(job_id: str, owner: str = Depends(require_token)) -> dict[str, Any]:
    return JSONResponse(_public_job(_owned_job(job_id, owner)), headers={"Cache-Control": "no-store"})


@app.on_event("startup")
async def _startup_orphan_cleanup() -> None:
    """Remove orphaned temporary files left in UPLOAD_DIR by a previous run.

    At startup CITATION_UPLOADS is empty, so any matching file in UPLOAD_DIR
    that is not registered in the in-memory dict is an orphan from a prior
    process and can be safely deleted.  Only files matching the naming
    patterns used by this application are touched.
    """
    os.makedirs(UPLOAD_DIR, mode=0o700, exist_ok=True)
    for name in os.listdir(UPLOAD_DIR):
        if not (name.startswith("wb-") or name.startswith("out-")):
            continue
        if not name.endswith(".xlsx"):
            continue
        full_path = os.path.join(UPLOAD_DIR, name)
        try:
            os.remove(full_path)
            logger.info("Startup cleanup: removed orphaned temp file %s", name)
        except OSError:
            pass


@app.post("/api/workspace/clear", dependencies=[Depends(require_token)], include_in_schema=False)
def clear_workspace(request: Request, owner: str = Depends(require_token)) -> dict[str, Any]:
    """Clear the authenticated user's temporary workspace.

    - Cancels active jobs so the worker threads stop and release their
      admission slots; the worker's ``finally`` block removes them from JOBS.
    - Removes terminal-state (completed / failed / stopped) jobs and releases
      their admission slots immediately.
    - Removes inactive uploaded workbooks and their temp files.

    Idempotent and safe to call repeatedly.  Never touches another user's data.
    """
    _rate_limit(request, "clear", AUTH_RATE_LIMIT)
    with _STATE_LOCK:
        # 1. Cancel active jobs — the worker's CANCELLED_JOBS check will stop them.
        jobs_cancelled = 0
        for job in JOBS.values():
            if job.get("owner") == owner and job.get("status") in {"queued", "running"}:
                CANCELLED_JOBS.add(job["id"])
                jobs_cancelled += 1

        # 2. Remove terminal-state jobs (worker already released admission slot via _run_bounded_worker finally).
        jobs_removed = 0
        for job_key in list(JOBS.keys()):
            job = JOBS.get(job_key)
            if not job or job.get("owner") != owner:
                continue
            if job.get("status") in {"queued", "running"}:
                continue  # being cancelled above; worker will clean up
            _release_job(job)
            JOBS.pop(job_key, None)
            CANCELLED_JOBS.discard(job_key)
            jobs_removed += 1

        # 3. Remove inactive uploads (preserve uploads currently being processed).
        uploads_removed = 0
        for up_key in list(CITATION_UPLOADS.keys()):
            up = CITATION_UPLOADS.get(up_key)
            if not up or up.get("owner") != owner:
                continue
            if up.get("active"):
                continue  # being processed; don't delete the file mid-operation
            _discard_upload(up_key)
            uploads_removed += 1

    message = (f"Cleared {uploads_removed} upload(s) and {jobs_removed} finished job(s)"
               + (f"; {jobs_cancelled} active job(s) will stop shortly" if jobs_cancelled else ""))
    return JSONResponse({"status": "ok", "uploads_removed": uploads_removed,
                         "jobs_removed": jobs_removed, "jobs_cancelled": jobs_cancelled,
                         "message": message}, headers={"Cache-Control": "no-store"})


# ---- Citation Audit -------------------------------------------------------------------------

class AuditRequest(BaseModel):
    name: str = Field(default="", max_length=200)
    website: str = Field(default="", max_length=500)
    address: str = Field(default="", max_length=500)
    phone: str = Field(default="", max_length=50)
    country: str = Field(default="", max_length=80)
    state: str = Field(default="", max_length=120)
    city: str = Field(default="", max_length=120)
    category: str = Field(default="", max_length=200)
    alt_names: list[str] = Field(default_factory=list, max_length=10)
    prev_address: str = Field(default="", max_length=500)
    prev_phone: str = Field(default="", max_length=50)
    provider: str = Field(default="Tavily", pattern=r"^(Tavily|Brave)$")


def run_citation_audit(job_id: str, item: AuditRequest) -> None:
    from citation_audit import run_audit
    job = JOBS[job_id]
    job.update(status="running", message="Starting citation audit…", current=0, total=50)
    supplied = {
        "name": item.name, "website": item.website, "address": item.address,
        "phone": item.phone, "country": item.country, "state": item.state,
        "city": item.city, "category": item.category,
        "alt_names": item.alt_names, "prev_address": item.prev_address, "prev_phone": item.prev_phone,
    }
    try:
        if not item.name and not item.website:
            raise ValueError("Business name or website is required.")
        result = run_audit(
            supplied, os.getenv("SEARCH_API_KEY", ""), item.provider,
            progress=lambda msg, n: job.update(message=msg, current=n),
            cancelled=lambda: job_id in CANCELLED_JOBS,
        )
        try:
            from citation_audit import build_all_worksheets
            job["worksheets"] = build_all_worksheets(
                result["supplied"], result.get("listings", []),
                result.get("opportunities", []), result.get("duplicates", []),
                result.get("errors", []),
            )
        except Exception:
            job["worksheets"] = {}
        export_listings = []
        for lst in result.get("listings", []):
            clean = {k: v for k, v in lst.items() if not isinstance(v, (dict, list))}
            export_listings.append(clean)
        job.update(
            status="stopped" if job_id in CANCELLED_JOBS else "completed",
            results=result.get("listings", []),
            opportunities=result.get("opportunities", []),
            duplicates=[list(d) for d in result.get("duplicates", [])],
            errors=result.get("errors", []),
            audits={"searches_run": result.get("searches_run", 0), "candidates_checked": result.get("candidates_checked", 0)},
            message=(f"Found {len(result.get('listings', []))} existing listings, "
                     f"{len(result.get('opportunities', []))} opportunities"
                     + (f" · stopped" if job_id in CANCELLED_JOBS else "")),
            updated_at=datetime.now(timezone.utc).isoformat(),
            export_rows=export_listings,
        )
        _trim_job_results(job)
    except ValueError as exc:
        job.update(status="failed", message=str(exc), error="validation")
    except Exception:
        job.update(status="failed", message="Citation audit failed", error="job_failed")

@app.post("/api/audit/run", dependencies=[Depends(require_token)], include_in_schema=False)
def start_audit(item: AuditRequest, request: Request, owner: str = Depends(require_token)) -> dict[str, Any]:
    _prune_jobs()
    with _STATE_LOCK:
        active = sum(1 for j in JOBS.values() if j.get("status") in {"queued", "running"})
        if active >= MAX_CONCURRENT_JOBS:
            raise HTTPException(429, "Job capacity is temporarily full", headers={"Retry-After": "15"})
    if not os.getenv("SEARCH_API_KEY"):
        raise HTTPException(503, "SEARCH_API_KEY is not configured")
    _rate_limit(request, "audit", AUTH_RATE_LIMIT)
    _reserve_job(owner)
    job_id = f"job-{secrets.token_urlsafe(12)}"
    with _STATE_LOCK:
        JOBS[job_id] = {"id": job_id, "owner": owner, "kind": "audit", "status": "queued",
                        "message": "Queued", "current": 0, "total": 50, "events": [],
                        "_admission_reserved": True}
        result = _public_job(JOBS[job_id])
    try:
        threading.Thread(target=lambda: _run_bounded_worker(job_id, run_citation_audit, item), daemon=True).start()
    except Exception:
        with _STATE_LOCK:
            job = JOBS.pop(job_id, None)
            if job:
                _release_job(job)
        raise HTTPException(503, "Could not start audit job")
    return result


@app.get("/api/audit/{job_id}", dependencies=[Depends(require_token)], include_in_schema=False)
def audit_job(job_id: str, owner: str = Depends(require_token)) -> Any:
    job = _owned_job(job_id, owner)
    out = _public_job(job)
    with _STATE_LOCK:
        out["opportunities"] = job.get("opportunities", [])
        out["duplicates"] = job.get("duplicates", [])
    return JSONResponse(out, headers={"Cache-Control": "no-store"})


@app.get("/api/audit/{job_id}/export.csv", dependencies=[Depends(require_token)], include_in_schema=False)
def audit_export_csv(job_id: str, owner: str = Depends(require_token)) -> Any:
    job = _owned_job(job_id, owner)
    if job.get("status") != "completed":
        raise HTTPException(409, "Audit is not completed")
    rows = _validated_export_rows(job.get("export_rows", job.get("results", [])))
    cols = ["site", "domain", "name", "address", "phone", "website", "nap_status", "duplicate", "evidence"]
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=cols, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _sanitize_export_text(v) for k, v in row.items()})
    text = out.getvalue()
    if len(text.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise HTTPException(413, "Export is too large")
    return Response(text, media_type="text/csv", headers={"Cache-Control": "no-store",
                                                          "Content-Disposition": "attachment; filename=citation-audit.csv"})


@app.post("/api/audit/{job_id}/export.xlsx", dependencies=[Depends(require_token)], include_in_schema=False)
@app.post("/api/audit/{job_id}/export.xlsx", dependencies=[Depends(require_token)], include_in_schema=False)
def audit_export_xlsx(job_id: str, owner: str = Depends(require_token)) -> Any:
    job = _owned_job(job_id, owner)
    if job.get("status") != "completed":
        raise HTTPException(409, "Audit is not completed")
    from openpyxl import Workbook
    from citation_audit import build_all_worksheets
    rows = _validated_export_rows(job.get("export_rows", job.get("results", [])))
    worksheets = job.get("worksheets", {}) or build_all_worksheets(
        job.get("audits", {}), rows, job.get("opportunities", []),
        job.get("duplicates", []), job.get("errors", []),
    )
    book = Workbook()
    first = True
    for sheet_name, sheet_rows in worksheets.items():
        ws = book.active if first else book.create_sheet(sheet_name)
        first = False
        ws.title = str(sheet_name)[:31]
        if sheet_rows:
            cols = sheet_rows[0]
            ws.append([_sanitize_export_text(c) for c in cols])
            for cell in ws[1]:
                cell.font = Font(bold=True)
            for row in sheet_rows[1:]:
                ws.append([_sanitize_export_text(v) for v in row])
    buffer = io.BytesIO()
    book.save(buffer)
    return Response(buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Cache-Control": "no-store", "Content-Disposition": "attachment; filename=citation-audit.xlsx"})

