from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

app = FastAPI(title="Local Citation Automation Cloud API", version="0.1.0")
_origins = [value.strip() for value in os.getenv("CLOUD_CORS_ORIGINS", "http://localhost:3000").split(",") if value.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
TOKEN = os.getenv("CLOUD_API_TOKEN", "")
AGENTS: dict[str, dict[str, Any]] = {}
JOBS: dict[str, dict[str, Any]] = {}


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


class JobEvent(BaseModel):
    job_id: str = Field(min_length=3, max_length=120)
    status: str = Field(min_length=1, max_length=40)
    message: str = Field(default="", max_length=2000)
    current: int = Field(default=0, ge=0)
    total: int | None = Field(default=None, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "cloud-api"}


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


@app.post("/api/jobs/events", dependencies=[Depends(require_token)])
def job_event(item: JobEvent) -> dict[str, Any]:
    job = JOBS.setdefault(item.job_id, {"id": item.job_id, "events": []})
    event = item.model_dump()
    job.update(status=item.status, message=item.message, current=item.current, total=item.total, updated_at=datetime.now(timezone.utc).isoformat())
    job["events"].append(event)
    job["events"] = job["events"][-200:]
    return job


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_token)])
def job(job_id: str) -> dict[str, Any]:
    if job_id not in JOBS:
        raise HTTPException(404, "Job not found")
    return JOBS[job_id]
