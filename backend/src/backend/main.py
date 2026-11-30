import asyncio
import secrets
from contextlib import asynccontextmanager, suppress
from urllib.parse import urlsplit

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .exercises import ExerciseRegistry
from .runner import RunManager, RunSession
from .settings import get_settings

settings = get_settings()
registry = ExerciseRegistry(settings.exercise_dir)
run_manager = RunManager(
    settings.max_output_bytes,
    settings.disconnect_seconds,
    settings.max_run_seconds,
    settings.completed_retention_seconds,
)
COOKIE = "fakebook_session"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async def cleanup_loop():
        while True:
            await asyncio.sleep(30)
            await run_manager.sweep()

    cleanup_task = asyncio.create_task(cleanup_loop())
    try:
        yield
    finally:
        cleanup_task.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup_task
        await run_manager.shutdown()

app = FastAPI(
    title=settings.app_name,
    docs_url=None,
    redoc_url=None,
    lifespan=lifespan,
)


def school_id_from_host(host: str) -> str | None:
    hostname = host.split(":", 1)[0].lower().rstrip(".")
    for domain in (part.strip().lower() for part in settings.school_domains.split(",")):
        if domain and hostname.endswith("." + domain):
            school_id = hostname[: -(len(domain) + 1)]
            if registry.school(school_id) is not None:
                return school_id
    return None


def request_school(request: Request) -> str:
    school_id = school_id_from_host(request.headers.get("host", ""))
    if school_id is None:
        raise HTTPException(status_code=404, detail="Unknown school")
    return school_id


def school_not_found_response(host: str) -> HTMLResponse:
    hostname = host.split(":", 1)[0].lower().rstrip(".")
    parent_domains = {
        domain.strip().lower()
        for domain in settings.school_domains.split(",")
        if domain.strip()
    }
    if not hostname or hostname in parent_domains:
        heading = "No school specified"
        message = (
            "Add your school prefix to the address. For local development, "
            "try miltoncross.localhost:8000."
        )
    else:
        heading = "School not found"
        message = (
            "The school prefix in this address is not configured. "
            "Check the address and try again."
        )

    return HTMLResponse(
        status_code=404,
        content=f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{heading} · Python Exercise Runner</title>
    <link rel="icon" href="/favicon.svg" type="image/svg+xml" />
    <link rel="stylesheet" href="/style.css" />
  </head>
  <body>
    <header class="site-header">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true">&gt;_</span>
        <div>
          <div class="brand-title">Python Exercise Runner</div>
          <div class="brand-subtitle">Interactive classroom exercises</div>
        </div>
      </div>
      <div class="status-pill" data-state="error">404</div>
    </header>
    <main class="page-shell error-shell">
      <section class="error-card">
        <p class="eyebrow">School</p>
        <h1>{heading}</h1>
        <p class="exercise-description">{message}</p>
      </section>
    </main>
  </body>
</html>""",
    )


@app.middleware("http")
async def reject_unknown_school(request: Request, call_next):
    public_paths = {"/api/health", "/style.css", "/favicon.svg"}
    if (
        request.url.path not in public_paths
        and school_id_from_host(request.headers.get("host", "")) is None
    ):
        return school_not_found_response(request.headers.get("host", ""))
    return await call_next(request)


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/exercises")
async def list_exercises(request: Request, response: Response) -> dict[str, object]:
    school_id = request_school(request)
    school = registry.school(school_id)
    assert school is not None
    response.headers["Cache-Control"] = "no-store"
    if not request.cookies.get(COOKIE):
        response.set_cookie(
            COOKIE, secrets.token_urlsafe(32), httponly=True,
            secure=request.url.scheme == "https", samesite="strict", path="/",
        )
    return {
        "school": school.public_dict(),
        "exercises": [exercise.public_dict() for exercise in registry.list(school_id)],
    }


class StartRun(BaseModel):
    exercise_id: str
    request_id: str = Field(min_length=8, max_length=100)


class RunInput(BaseModel):
    value: str = Field(max_length=2048)
    action_id: str = Field(min_length=8, max_length=100)


def require_owner(request: Request) -> str:
    owner = request.cookies.get(COOKIE)
    if not owner:
        raise HTTPException(status_code=401, detail="Reload the exercise page")
    return owner


def origin_matches_host(origin: str, host: str) -> bool:
    parsed = urlsplit(origin)
    return (
        parsed.scheme in {"http", "https"}
        and parsed.username is None
        and parsed.password is None
        and parsed.path in {"", "/"}
        and not parsed.query
        and not parsed.fragment
        and parsed.netloc.lower().rstrip(".") == host.lower().rstrip(".")
    )


def check_write_request(request: Request) -> None:
    if request.headers.get("x-exercise-request") != "1":
        raise HTTPException(status_code=403, detail="Invalid request")
    origin = request.headers.get("origin")
    if origin and not origin_matches_host(origin, request.headers.get("host", "")):
        raise HTTPException(status_code=403, detail="Invalid origin")


def owned_run(request: Request, run_id: str) -> RunSession:
    session = run_manager.get(run_id, request_school(request), require_owner(request))
    if session is None:
        raise HTTPException(status_code=404, detail="Run not found")
    return session


@app.post("/api/runs")
async def start_run(request: Request, body: StartRun, response: Response):
    check_write_request(request)
    school_id = request_school(request)
    owner = require_owner(request)
    exercise = registry.get(school_id, body.exercise_id)
    if exercise is None or not exercise.include:
        raise HTTPException(status_code=404, detail="Unknown exercise")
    try:
        session = await run_manager.start(school_id, owner, exercise, body.request_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    response.headers["Cache-Control"] = "no-store"
    return {"runId": session.id}


@app.get("/api/runs/{run_id}/events")
async def run_events(request: Request, run_id: str, response: Response, after: int = 0):
    session = owned_run(request, run_id)
    if after < 0 or after > len(session.events):
        raise HTTPException(status_code=400, detail="Invalid output cursor")
    response.headers["Cache-Control"] = "no-store"
    return {
        "events": session.events_after(after),
        "cursor": len(session.events),
        "finished": session.completed_at is not None,
    }


@app.post("/api/runs/{run_id}/input")
async def run_input(request: Request, run_id: str, body: RunInput, response: Response):
    check_write_request(request)
    session = owned_run(request, run_id)
    if session.process is None and session.completed_at is None:
        await session.wait_for_events(0, timeout=2)
    if not await session.send_input(body.action_id, body.value):
        raise HTTPException(status_code=409, detail="Exercise is no longer running")
    response.headers["Cache-Control"] = "no-store"
    return {"accepted": True}


@app.post("/api/runs/{run_id}/stop")
async def stop_run(request: Request, run_id: str, response: Response):
    check_write_request(request)
    session = owned_run(request, run_id)
    await session.stop()
    response.headers["Cache-Control"] = "no-store"
    return {"stopping": True}


@app.websocket("/api/runs/{run_id}/stream")
async def stream_run(websocket: WebSocket, run_id: str) -> None:
    school_id = school_id_from_host(websocket.headers.get("host", ""))
    owner = websocket.cookies.get(COOKIE)
    session = run_manager.get(run_id, school_id, owner) if school_id and owner else None
    origin = websocket.headers.get("origin")
    if session is None or (
        origin and not origin_matches_host(origin, websocket.headers.get("host", ""))
    ):
        await websocket.close(code=1008)
        return
    try:
        cursor = int(websocket.query_params.get("after", "0"))
    except ValueError:
        await websocket.close(code=1008)
        return
    if cursor < 0 or cursor > len(session.events):
        await websocket.close(code=1008)
        return
    await websocket.accept()

    async def send_events():
        nonlocal cursor
        while True:
            events = await session.wait_for_events(cursor)
            session.touch()
            if not events:
                await websocket.send_json({"type": "heartbeat"})
            for event in events:
                await websocket.send_json(event)
                cursor = event["seq"]
                if event["type"] == "completed":
                    return

    sender = asyncio.create_task(send_events())
    receiver = asyncio.create_task(websocket.receive_text())
    try:
        await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (sender, receiver):
            task.cancel()
        await asyncio.gather(sender, receiver, return_exceptions=True)


frontend_dir = settings.frontend_dir.resolve()
if not (frontend_dir / "index.html").is_file():
    raise RuntimeError(f"Frontend not found at {frontend_dir}")


@app.get("/", include_in_schema=False)
async def school_home(request: Request) -> FileResponse:
    request_school(request)
    return FileResponse(frontend_dir / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/style.css", include_in_schema=False)
async def stylesheet() -> FileResponse:
    return FileResponse(frontend_dir / "style.css")


@app.get("/app.js", include_in_schema=False)
async def javascript() -> FileResponse:
    return FileResponse(frontend_dir / "app.js", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.svg", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(frontend_dir / "favicon.svg")


@app.get("/{exercise_id}", include_in_schema=False)
async def exercise_page(request: Request, exercise_id: str) -> FileResponse:
    school_id = request_school(request)
    exercise = registry.get(school_id, exercise_id)
    if exercise is None or not exercise.include:
        raise HTTPException(status_code=404, detail="Unknown exercise")
    return FileResponse(frontend_dir / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")


def run() -> None:
    uvicorn.run(
        "backend.main:app",
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )
