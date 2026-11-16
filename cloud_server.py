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
from io import BytesIO
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import unquote
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.concurrency import run_in_threadpool
from starlette.background import BackgroundTask
from openpyxl import Workbook
from openpyxl.styles import Font
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent
app = FastAPI(title="Local Citation Automation Cloud API", version="0.1.0")
_origins = [value.strip() for value in os.getenv("CLOUD_CORS_ORIGINS", "http://localhost:3000").split(",") if value.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
TOKEN = os.getenv("CLOUD_API_TOKEN", "")
AGENTS: dict[str, dict[str, Any]] = {}
JOBS: dict[str, dict[str, Any]] = {}
logger = logging.getLogger("local_citation.discovery")


def require_token(authorization: str | None = Header(default=None)) -> None:
    if not TOKEN:
        raise HTTPException(503, "CLOUD_API_TOKEN is not configured")
    supplied = authorization.removeprefix("Bearer ").strip() if authorization else ""
    if not secrets.compare_digest(supplied, TOKEN):
        raise HTTPException(401, "Invalid API token")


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
    return HTMLResponse((ROOT / "dashboard.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/dashboard.js", include_in_schema=False)
def dashboard_js() -> Any:
    return Response((ROOT / "dashboard.js").read_bytes(), media_type="application/javascript", headers={"Cache-Control": "no-store"})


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
CANCELLED_JOBS: set[str] = set()


def _discard_upload(key: str) -> None:
    entry = CITATION_UPLOADS.pop(key, None)
    if entry:
        try: os.remove(entry["path"])
        except OSError: pass


def _prune_uploads() -> None:
    now = time.time()
    for key in [k for k, v in CITATION_UPLOADS.items() if now - v["created"] > UPLOAD_TTL_SECONDS]: _discard_upload(key)
    while len(CITATION_UPLOADS) > 40: _discard_upload(min(CITATION_UPLOADS, key=lambda k: CITATION_UPLOADS[k]["created"]))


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
async def upload_workbook(request: Request, x_filename: str = Header(default="workbook.xlsx")) -> dict[str, Any]:
    """Upload a client workbook (raw .xlsx body), streamed to a private temp file. Returns what its Local Citations sheet holds."""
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
    CITATION_UPLOADS[upload_id] = {"path": path, "size": size, "info": info, "filename": os.path.basename(unquote(x_filename))[:150] or "workbook.xlsx", "created": time.time()}
    if info is None:
        from openpyxl import load_workbook
        book = await run_in_threadpool(load_workbook, path, read_only=True)
        sheets = book.sheetnames; book.close()
        return {"upload_id": upload_id, "needs_mapping": True, "sheets": sheets, "detail": mapping_error}
    return _workbook_result(upload_id)


@app.post("/api/citations/{upload_id}/map", dependencies=[Depends(require_token)], include_in_schema=False)
async def map_workbook(upload_id: str, item: WorkbookMapping) -> dict[str, Any]:
    upload = CITATION_UPLOADS.get(upload_id)
    if not upload: raise HTTPException(404, "Workbook not found or expired. Please upload it again.")
    from citation_discovery import read_workbook
    try: upload["info"] = await run_in_threadpool(read_workbook, upload["path"], item.sheet, item.header_row, item.columns)
    except ValueError as exc: raise HTTPException(422, str(exc))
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
        job.update(status="stopped" if stopped else "completed", results=results, errors=errors, current=len(results),
                   message=("Stopped. " if stopped else "") + f"Found {len(results)} new director{'y' if len(results) == 1 else 'ies'} the client is not listed on"
                           + (f" · {sum(r['free'] == 'Yes' for r in results)} confirmed free" if results else "")
                           + (f" · {job.get('metrics', {}).get('paid_skipped', 0)} paid skipped" if job.get('metrics', {}).get('paid_skipped') else ""))
    except Exception as exc:
        job.update(status="failed", message=f"Directory discovery failed: {type(exc).__name__}: {exc}")


@app.post("/api/citations/discover", dependencies=[Depends(require_token)], include_in_schema=False)
def discover_citations(item: DirectoryDiscovery) -> dict[str, Any]:
    if item.upload_id not in CITATION_UPLOADS: raise HTTPException(404, "Workbook not found or expired. Please upload it again.")
    if CITATION_UPLOADS[item.upload_id]["info"] is None: raise HTTPException(409, "Map the workbook columns first.")
    if not os.getenv("SEARCH_API_KEY"): raise HTTPException(503, "SEARCH_API_KEY is not configured on Render")
    job_id = f"job-{secrets.token_urlsafe(12)}"
    JOBS[job_id] = {"id": job_id, "kind": "directories", "upload_id": item.upload_id, "status": "queued", "message": "Queued", "current": 0, "total": item.target, "events": []}
    threading.Thread(target=run_directory_discovery, args=(job_id, item), daemon=True).start()
    return JOBS[job_id]


@app.post("/api/jobs/{job_id}/stop", dependencies=[Depends(require_token)], include_in_schema=False)
def stop_job(job_id: str) -> dict[str, Any]:
    if job_id not in JOBS: raise HTTPException(404, "Job not found")
    CANCELLED_JOBS.add(job_id); JOBS[job_id]["message"] = "Stopping…"
    return JOBS[job_id]


@app.post("/api/citations/{upload_id}/apply", dependencies=[Depends(require_token)], include_in_schema=False)
def apply_citations(upload_id: str, item: DirectoryApproval) -> Any:
    """Download the uploaded workbook with the selected directories added to its Local Citations sheet."""
    upload = CITATION_UPLOADS.get(upload_id); job = JOBS.get(item.job_id)
    if not upload: raise HTTPException(404, "Workbook not found or expired. Please upload it again.")
    if upload["info"] is None: raise HTTPException(409, "Map the workbook columns first.")
    if not job or job.get("upload_id") != upload_id or not job.get("results"): raise HTTPException(409, "Run the discovery for this workbook first.")
    results = job["results"]
    chosen = [results[i] for i in dict.fromkeys(item.indexes) if 0 <= i < len(results)]
    from citation_discovery import add_directories
    out_path = os.path.join(UPLOAD_DIR, f"out-{secrets.token_urlsafe(8)}.xlsx")
    try: add_directories(upload["path"], upload["info"], chosen, item.month_label, out_path=out_path)
    except ValueError as exc:
        try: os.remove(out_path)
        except OSError: pass
        raise HTTPException(422, str(exc))
    base = re.sub(r"\.xlsx$", "", upload["filename"], flags=re.I)
    name = re.sub(r"[^\w .()-]", "_", f"{base} - updated.xlsx")
    return FileResponse(out_path, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=name,
                        background=BackgroundTask(os.remove, out_path))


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
    return {"status": "ok", "service": "cloud-api"}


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
    except Exception as exc:
        job.update(status="failed", message=f"Online business discovery failed: {type(exc).__name__}: {exc}", error=f"{type(exc).__name__}: {exc}")


@app.post("/api/online/local-businesses", dependencies=[Depends(require_token)])
def online_businesses(item: OnlineBusinessSearch) -> dict[str, Any]:
    if item.provider == "Google Places" and not os.getenv("GOOGLE_PLACES_API_KEY"):
        raise HTTPException(503, "GOOGLE_PLACES_API_KEY is not configured on Render")
    if item.provider != "Google Places" and not os.getenv("SEARCH_API_KEY"):
        raise HTTPException(503, "SEARCH_API_KEY is not configured on Render")
    job_id = f"job-{secrets.token_urlsafe(12)}"
    JOBS[job_id] = {"id": job_id, "kind": "local_businesses", "status": "queued", "message": "Queued", "current": 0, "total": item.target, "events": []}
    threading.Thread(target=run_online_business_search, args=(job_id, item), daemon=True).start()
    return JOBS[job_id]


@app.get("/api/jobs/{job_id}/export.csv", dependencies=[Depends(require_token)], include_in_schema=False)
def export_csv(job_id: str) -> Any:
    from local_business_discovery import LEAD_COLUMNS
    job = JOBS.get(job_id)
    if not job or job.get("status") != "completed": raise HTTPException(409, "Job is not completed")
    output=io.StringIO(); writer=csv.DictWriter(output, fieldnames=LEAD_COLUMNS); writer.writeheader(); writer.writerows(job.get("export_rows", job.get("results", [])))
    return Response(output.getvalue(), media_type="text/csv", headers={"Content-Disposition": f"attachment; filename=local-business-leads-{job_id}.csv"})


def _xlsx_response(rows: list[dict[str, Any]], name: str) -> Response:
    from local_business_discovery import LEAD_COLUMNS
    columns = list(LEAD_COLUMNS) + [key for row in rows for key in row if key not in LEAD_COLUMNS]
    columns = list(dict.fromkeys(columns))
    book = Workbook(); sheet = book.active; sheet.title = "Leads"; sheet.append(columns)
    for row in rows: sheet.append([row.get(column, "") if isinstance(row.get(column, ""), (str, int, float, bool)) or row.get(column) is None else str(row.get(column)) for column in columns])
    for cell in sheet[1]: cell.font = Font(bold=True)
    sheet.freeze_panes = "A2"; sheet.auto_filter.ref = sheet.dimensions; buffer = BytesIO(); book.save(buffer)
    return Response(buffer.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f"attachment; filename={name}"})


class ExportRequest(BaseModel):
    rows: list[dict[str, Any]] = Field(max_length=5000)


@app.post("/api/export.xlsx", dependencies=[Depends(require_token)], include_in_schema=False)
def export_rows_xlsx(item: ExportRequest) -> Any:
    if not item.rows: raise HTTPException(400, "No rows to export")
    return _xlsx_response(item.rows, "local-business-leads.xlsx")


@app.get("/api/jobs/{job_id}/export.xlsx", dependencies=[Depends(require_token)], include_in_schema=False)
def export_xlsx(job_id: str) -> Any:
    job = JOBS.get(job_id)
    if not job or job.get("status") != "completed": raise HTTPException(409, "Job is not completed")
    return _xlsx_response(job.get("export_rows", job.get("results", [])), f"local-business-leads-{job_id}.xlsx")


@app.post("/api/agents/register", dependencies=[Depends(require_token)])
def register_agent(item: AgentRegistration) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    AGENTS[item.agent_id] = {**item.model_dump(), "status": "online", "last_seen": now}
    return AGENTS[item.agent_id]


@app.post("/api/agents/{agent_id}/heartbeat", dependencies=[Depends(require_token)])
def heartbeat(agent_id: str) -> dict[str, Any]:
    if agent_id not in AGENTS:
        raise HTTPException(404, "Agent is not registered")
    AGENTS[agent_id].update(status="online", last_seen=datetime.now(timezone.utc).isoformat())
    return AGENTS[agent_id]


@app.get("/api/agents", dependencies=[Depends(require_token)])
def agents() -> list[dict[str, Any]]:
    return list(AGENTS.values())


@app.post("/api/jobs/create", dependencies=[Depends(require_token)])
def create_job(item: JobCreate) -> dict[str, Any]:
    if item.agent_id not in AGENTS: raise HTTPException(404, "Agent is not registered")
    job_id = f"job-{secrets.token_urlsafe(12)}"
    JOBS[job_id] = {"id": job_id, "agent_id": item.agent_id, "kind": item.kind, "parameters": item.parameters, "status": "queued", "message": "Queued", "current": 0, "total": item.parameters.get("target"), "events": []}
    return JOBS[job_id]


@app.get("/api/agents/{agent_id}/commands", dependencies=[Depends(require_token)])
def agent_commands(agent_id: str) -> list[dict[str, Any]]:
    if agent_id not in AGENTS: raise HTTPException(404, "Agent is not registered")
    return [job for job in JOBS.values() if job.get("agent_id") == agent_id and job.get("status") == "queued"]


@app.post("/api/jobs/events", dependencies=[Depends(require_token)])
def job_event(item: JobEvent) -> dict[str, Any]:
    job = JOBS.setdefault(item.job_id, {"id": item.job_id, "events": []}); event = item.model_dump()
    job.update(status=item.status, message=item.message, current=item.current, total=item.total, updated_at=datetime.now(timezone.utc).isoformat())
    if item.payload: job["payload"] = item.payload
    job["events"].append(event); job["events"] = job["events"][-200:]
    return job


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
def job(job_id: str) -> dict[str, Any]:
    if job_id not in JOBS: raise HTTPException(404, "Job not found")
    return JOBS[job_id]
