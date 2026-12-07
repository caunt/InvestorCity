"""HTTP API inside the container. Every endpoint but /healthz needs the token: Authorization: Bearer <API_TOKEN>."""

import io
import secrets
import threading
from datetime import timedelta
from typing import Annotated, Any

import uvicorn
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Response
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .game import now
from .logs import log, recent
from .watchdog import Watchdog

Credentials = Annotated[HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))]


def create_app(dog: Watchdog, token: str) -> FastAPI:
    def authorized(credentials: Credentials) -> None:
        if not credentials or not secrets.compare_digest(credentials.credentials, token):
            raise HTTPException(401, "missing or wrong token")

    app, api = FastAPI(title="InvestorCity"), APIRouter(dependencies=[Depends(authorized)])

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, bool]:
        return {"ok": True}

    @api.get("/status")
    def status() -> dict[str, Any]:
        st = dog.state
        return {
            "state": st.name,
            "since": st.since,
            "reason": st.reason,
            "launch_attempts": st.attempts,
            "tasks_paused_until": dog.tasks_paused_until,
            "clicks_locked_until": dog.game.clicks_locked_until,
            "window": dog.placement,
            "hunt": dog.hunter.hunt,
        }

    @api.get("/screenshot")
    def screenshot(window: Annotated[bool, Query()] = False) -> Response:
        image, box = dog.game.vnc.screenshot(), dog.game.window
        if window and box:
            image = image.crop((max(0, int(box.x)), max(0, int(box.y)), int(box.right), int(box.bottom)))
        png = io.BytesIO()
        image.save(png, "PNG")
        return Response(png.getvalue(), media_type="image/png")

    @api.get("/log", response_class=PlainTextResponse)
    def recent_log(lines: Annotated[int, Query(ge=1, le=10_000)] = 200) -> str:
        return "\n".join(list(recent)[-lines:])

    @api.get("/hunt")
    def hunt() -> dict[str, Any] | None:
        return dog.hunter.hunt

    @api.post("/hunt")
    def start_hunt(
        stars: Annotated[int, Query(ge=1, le=9)] = 6, minutes: Annotated[float, Query(gt=0)] = 30
    ) -> dict[str, Any]:
        return dog.hunter.start(stars, minutes)

    @api.delete("/hunt")
    def stop_hunt() -> None:
        dog.hunter.stop()

    @api.post("/pause")
    def pause(minutes: Annotated[float, Query(gt=0, le=60)] = 20) -> dict[str, Any]:
        dog.tasks_paused_until = now() + timedelta(minutes=minutes)
        log.info("In-game tasks paused for %g min.", minutes)
        return {"paused_until": dog.tasks_paused_until}

    @api.delete("/pause")
    def resume() -> None:
        dog.tasks_paused_until = None
        log.info("In-game tasks resumed.")

    @api.post("/relaunch")
    def relaunch() -> None:
        dog.relaunch = "asked for through the API"

    app.include_router(api)
    return app


def serve(dog: Watchdog, port: int, token: str) -> None:
    config = uvicorn.Config(create_app(dog, token), host="0.0.0.0", port=port, log_level="warning")  # noqa: S104
    threading.Thread(target=uvicorn.Server(config).run, name="api", daemon=True).start()
