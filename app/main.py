from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from os import getenv
from pathlib import Path

import psycopg
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app import pilot
from app.catalog import (
    DATABASE_URL_ENV,
    CatalogSnapshot,
    CatalogUnavailable,
    import_snapshot,
    initialize_database,
)
from app.internship_import import seed_internships
from app.internship_web import router as internship_router
from app.profile import router as profile_router
from app.web import router, session_from


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    seed_file = getenv("JOB_MATCHER_SEED_FILE")
    if seed_file:
        snapshot = CatalogSnapshot.model_validate_json(
            Path(seed_file).read_text(encoding="utf-8")
        )
        await run_in_threadpool(import_snapshot, snapshot, only_if_empty=True)
    elif getenv(DATABASE_URL_ENV):
        await run_in_threadpool(initialize_database)
    internship_seed = getenv("JOB_MATCHER_INTERNSHIP_SEED_FILE")
    if internship_seed:
        await run_in_threadpool(seed_internships, internship_seed)
    yield


app = FastAPI(title="Подбор вакансий", version="0.1.0", lifespan=lifespan)
app.mount(
    "/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static"
)
app.include_router(router)
app.include_router(profile_router)
app.include_router(internship_router)


@app.middleware("http")
async def closed_pilot(request: Request, call_next) -> Response:
    if not pilot.enabled():
        return await call_next(request)
    request.state.pilot = True
    path = request.url.path
    if path not in {"/healthz", "/readyz"} and request.url.scheme != "https":
        if request.method in {"GET", "HEAD"}:
            return RedirectResponse(
                str(request.url.replace(scheme="https")), status_code=308
            )
        return JSONResponse({"detail": "Откройте пилот по HTTPS."}, status_code=400)
    public = path in {"/pilot", "/healthz", "/readyz"} or path.startswith(
        ("/static/", "/digest/rss/")
    )
    session_id = session_from(request)
    try:
        enrolled = (
            not public
            and session_id
            and await run_in_threadpool(pilot.invited_session, session_id)
        )
    except (CatalogUnavailable, psycopg.Error):
        return JSONResponse({"detail": "Пилот временно недоступен."}, status_code=503)
    if public or enrolled:
        response = await call_next(request)
    elif request.method in {"GET", "HEAD"} and not path.startswith("/api/"):
        response = RedirectResponse("/pilot", status_code=303)
    else:
        response = JSONResponse({"detail": "Требуется приглашение."}, status_code=403)
    response.headers.update(
        {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Strict-Transport-Security": "max-age=86400",
            "X-Robots-Tag": "noindex, nofollow",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
        }
    )
    return response


@app.get("/healthz", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz", tags=["system"])
def readiness() -> dict[str, str]:
    database_url = getenv(DATABASE_URL_ENV)
    if not database_url:
        raise HTTPException(status_code=503, detail="Database is not configured")

    try:
        with psycopg.connect(database_url, connect_timeout=2) as connection:
            row = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')"
            ).fetchone()
    except psycopg.Error as error:
        raise HTTPException(
            status_code=503, detail="Database is unavailable"
        ) from error

    if not row or not row[0]:
        raise HTTPException(status_code=503, detail="pgvector is not initialized")

    return {"status": "ready"}
