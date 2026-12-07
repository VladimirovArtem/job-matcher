from datetime import UTC, datetime
from typing import Annotated

import psycopg
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from app.catalog import CatalogUnavailable
from app.internship_catalog import (
    BRAND_LABELS,
    TRACK_LABELS,
    load_internship_sources,
    load_internships,
)
from app.internship_matching import InternshipCriteria, rank_internships
from app.matching import WORK_MODE_LABELS
from app.skills import INTERNSHIP_SKILL_LABELS
from app.trudvsem import MOSCOW
from app.web import PRIORITIES, check_pilot_origin, templates

router = APIRouter()


def local_date(value: datetime) -> str:
    return value.astimezone(MOSCOW).strftime("%d.%m.%Y, %H:%M МСК")


def render_internships(request: Request, criteria: InternshipCriteria) -> HTMLResponse:
    try:
        rows = load_internships()
        sources = load_internship_sources()
    except (CatalogUnavailable, psycopg.Error):
        matches = None
        city_options = []
        sources = []
    else:
        matches = rank_internships(rows, criteria, now=datetime.now(UTC))
        city_options = sorted(
            {city for row in rows for city in row.cities}
            | ({criteria.city} if criteria.city else set())
        )
    return templates.TemplateResponse(
        request,
        "internships.html",
        {
            "criteria": criteria,
            "skills": INTERNSHIP_SKILL_LABELS,
            "tracks": TRACK_LABELS,
            "brands": BRAND_LABELS,
            "work_modes": WORK_MODE_LABELS,
            "cities": city_options,
            "sources": sources,
            "open_matches": [
                fit for fit in matches or [] if fit.internship.status == "open"
            ],
            "unverified_matches": [
                fit for fit in matches or [] if fit.internship.status == "unverified"
            ],
            "unavailable": matches is None,
            "priorities": PRIORITIES,
            "local_date": local_date,
        },
        status_code=503 if matches is None else 200,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/internships", response_class=HTMLResponse, include_in_schema=False)
def internships_page(request: Request) -> HTMLResponse:
    return render_internships(request, InternshipCriteria())


@router.post("/internships", response_class=HTMLResponse, include_in_schema=False)
def internships_search(
    request: Request, criteria: Annotated[InternshipCriteria, Form()]
) -> HTMLResponse:
    check_pilot_origin(request)
    return render_internships(request, criteria)
