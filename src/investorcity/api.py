"""HTTP API: watch and steer the watchdog. Every endpoint except /healthz needs the token (Authorization: Bearer ...):
the image is public, so an open port must never be enough to drive someone's game."""

from __future__ import annotations

import io
import secrets
import threading
from typing import Any

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from . import __version__
from .errors import WatchdogError
from .logs import RECENT, log
from .store import WORKERS_REPORT
from .watchdog import Watchdog
from .workers import KIND_NAMES


class WorkersRequest(BaseModel):
    min_stars: int = Field(6, ge=1, le=9, description="replace everyone below this many stars (never touches anyone at or above)")
    forever: bool = Field(False, description="never finish: one building at a time, round and round the list, until stopped")
    audit: bool = Field(False, description="only check and report, change nothing")
    kinds: list[str] = Field(default_factory=list, description=f"only these kinds of building ({', '.join(KIND_NAMES)})")
    search_min: float | None = Field(None, gt=0, description="minutes of applicants per place (default 15; 30 with forever)")
    no_skip: bool = Field(False, description="search in every building (else a kind is skipped after 2 fruitless searches)")
    resume_after: int = Field(0, ge=0, description="start after building #N")


class PauseRequest(BaseModel):
    minutes: float = Field(20, gt=0, le=60)


class MinimizeRequest(BaseModel):
    name: str = Field(..., description="process name or window title, e.g. TeamViewer")


def create_app(dog: Watchdog, token: str) -> FastAPI:
    app = FastAPI(title="InvestorCity", version=__version__, description="Keeps a Roblox client in Investor City.")
    bearer = HTTPBearer(auto_error=False)

    def auth(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:   # (a default: annotations are strings here)
        if creds is None or not secrets.compare_digest(creds.credentials, token):
            raise HTTPException(status_code=401, detail="missing or wrong token", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    api = APIRouter(dependencies=[Depends(auth)])

    @api.get("/status")
    def status() -> dict[str, Any]:
        return dog.snapshot()

    @api.get("/screenshot", responses={200: {"content": {"image/png": {}}}})
    def screenshot(window: bool = Query(False, description="only the Roblox window")) -> Response:
        img = dog.vm.monitor.screendump()
        win = dog.game.window
        if window and win:
            img = img.crop((max(0, win.left), max(0, win.top), min(img.width, win.right), min(img.height, win.bottom)))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(buf.getvalue(), media_type="image/png")

    @api.get("/log", response_class=PlainTextResponse)
    def recent_log(lines: int = Query(200, ge=1, le=5000)) -> str:
        return "\n".join(list(RECENT)[-lines:]) + "\n"

    @api.get("/workers")
    def workers() -> dict[str, Any]:
        report = dog.store.path(WORKERS_REPORT)
        return {"request": dog.store.read("request-workers.json"),
                "last_report": report.read_text(encoding="utf-8") if report.exists() else None}

    @api.post("/workers")
    def start_workers(req: WorkersRequest) -> dict[str, Any]:
        try:
            return dog.workers.request(req.min_stars, req.audit, req.kinds, req.resume_after, req.search_min, req.no_skip, req.forever)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e

    @api.delete("/workers")
    def stop_workers() -> dict[str, Any]:
        return {"stopped": dog.workers.stop()}

    @api.post("/pause")
    def pause(req: PauseRequest) -> dict[str, Any]:
        until = dog.store.pause(req.minutes)
        log.info("In-game tasks paused until %s UTC (API).", f"{until:%H:%M}")
        return {"paused_until": until.isoformat()}

    @api.delete("/pause")
    def resume() -> dict[str, Any]:
        dog.store.resume()
        log.info("In-game tasks resumed (API).")
        return {"paused_until": None}

    @api.post("/relaunch")
    def relaunch() -> dict[str, Any]:
        dog.relaunch_requested = "asked for through the API"
        return {"relaunch": "within a poll (15 s)"}

    @api.post("/windows/minimize")
    def minimize(req: MinimizeRequest) -> dict[str, Any]:
        try:
            return dog.vm.agent.request("minimize", name=req.name)
        except WatchdogError as e:
            raise HTTPException(status_code=503, detail=str(e)) from e

    app.include_router(api)
    return app


def serve_in_background(dog: Watchdog, port: int, token: str) -> threading.Thread:
    server = uvicorn.Server(uvicorn.Config(create_app(dog, token), host="0.0.0.0", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, name="api", daemon=True)
    thread.start()
    log.info("API listening on port %d.", port)
    return thread
