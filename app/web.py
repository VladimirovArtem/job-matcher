from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import psycopg
from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, StringConstraints, ValidationError

from app import pilot
from app.catalog import (
    CatalogUnavailable,
    StoredVacancy,
    Vacancy,
    load_catalog,
    load_vacancy,
)
from app.digest import (
    digest_xml,
    load_subscription,
    recent_matches,
    subscribe,
    unsubscribe,
)
from app.drafts import Language, LetterDraft, make_letter
from app.engagement import (
    APPLICATION_STAGES,
    DISMISS_REASONS,
    ApplicationUpdate,
    Feedback,
    FeedbackConflict,
    UnknownApplication,
    UnknownImpression,
    list_saved,
    record_feedback,
    record_search,
    set_application_stage,
)
from app.matching import (
    CURRENCY_LABELS,
    GRADE_LABELS,
    ROLE_LABELS,
    WORK_MODE_LABELS,
    Matches,
    SearchCriteria,
)
from app.monitoring import CatalogStatus, read_catalog_status
from app.refresh import ERROR_LABELS
from app.requirements import (
    MAX_FACT_LENGTH,
    MAX_FACTS,
    RequirementMatch,
    extract_requirements,
    match_requirements,
)
from app.skills import SKILL_LABELS
from app.trudvsem import MOSCOW

SESSION_COOKIE = "job_matcher_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 90
SOURCE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,59}$"
PRIORITIES = {
    "required": "Обязательные требования",
    "preferred": "Будет плюсом",
    "unspecified": "Упомянутые навыки",
}

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def salary_text(vacancy: Vacancy) -> str:
    low, high = vacancy.salary_min, vacancy.salary_max
    currency = CURRENCY_LABELS.get(vacancy.currency, vacancy.currency) or ""
    if low is None and high is None:
        return "Зарплата уточняется"
    if low is not None and high is not None:
        amount = f"{low:,}" if low == high else f"{low:,}–{high:,}"
    elif low is not None:
        amount = f"от {low:,}"
    else:
        amount = f"до {high:,}"
    return f"{amount.replace(',', ' ')} {currency}".strip()


def session_from(request: Request) -> UUID | None:
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        try:
            return UUID(cookie)
        except ValueError:
            pass
    return None


def prepare_session_response(
    request: Request, response: Response, session_id: UUID
) -> None:
    response.headers["Cache-Control"] = "no-store"
    if request.cookies.get(SESSION_COOKIE) != str(session_id):
        response.set_cookie(
            SESSION_COOKIE,
            str(session_id),
            max_age=SESSION_MAX_AGE,
            httponly=True,
            secure=pilot.enabled() or request.url.scheme == "https",
            samesite="lax",
        )


def render_search(request: Request, criteria: SearchCriteria) -> HTMLResponse:
    session_id = session_from(request) or uuid4()
    vacancies = []
    try:
        vacancies = load_catalog()
        view = record_search(session_id, vacancies, criteria)
    except (CatalogUnavailable, psycopg.Error):
        view = None

    regions = {vacancy.region for vacancy in vacancies if vacancy.region}
    if criteria.region:
        regions.add(criteria.region)
    response = templates.TemplateResponse(
        request,
        "index.html",
        {
            "criteria": criteria,
            "subscription_filters": criteria.model_dump(
                mode="json", exclude={"intent"}
            ),
            "results": view.results if view else None,
            "saved": view.saved if view else set(),
            "catalog_empty": not vacancies,
            "regions": sorted(regions),
            "roles": ROLE_LABELS,
            "skills": SKILL_LABELS,
            "grades": GRADE_LABELS,
            "work_modes": WORK_MODE_LABELS,
            "currencies": CURRENCY_LABELS,
            "salary_text": salary_text,
            "dismiss_reasons": DISMISS_REASONS,
        },
        status_code=503 if view is None else 200,
    )
    prepare_session_response(request, response, session_id)
    return response


def pilot_form(request: Request, message: str = "", status: int = 200) -> HTMLResponse:
    if not pilot.enabled():
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request,
        "pilot.html",
        {"message": message},
        status_code=status,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/pilot", response_class=HTMLResponse, include_in_schema=False)
def pilot_page(request: Request) -> HTMLResponse:
    return pilot_form(request)


@router.post("/pilot", response_class=HTMLResponse, include_in_schema=False)
async def enter_pilot(request: Request) -> Response:
    if not pilot.enabled():
        raise HTTPException(status_code=404)
    check_pilot_origin(request)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 1024:
            return pilot_form(request, "Проверьте код приглашения.", 413)
        body.extend(chunk)
    try:
        fields = parse_qs(body.decode("utf-8"), max_num_fields=4)
    except ValueError:
        fields = {}
    token = fields.get("code", [""])[0].strip()
    if not pilot.ACCESS_CODE.fullmatch(token):
        return pilot_form(request, "Проверьте код доступа.", 403)
    try:
        session_id = await run_in_threadpool(pilot.redeem, token)
    except (CatalogUnavailable, psycopg.Error):
        return pilot_form(request, "Пилот временно недоступен.", 503)
    if session_id is None:
        return pilot_form(request, "Код уже использован, отозван или истёк.", 403)
    response = RedirectResponse("/pilot/access", status_code=303)
    prepare_session_response(request, response, session_id)
    return response


def check_pilot_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin != str(request.base_url).rstrip("/"):
        raise HTTPException(
            status_code=403, detail="Откройте форму на странице пилота."
        )


@router.get("/pilot/access", response_class=HTMLResponse, include_in_schema=False)
def pilot_access(request: Request) -> HTMLResponse:
    if not pilot.enabled() or session_from(request) is None:
        raise HTTPException(status_code=404)
    return templates.TemplateResponse(
        request, "pilot_access.html", {"recovery_days": pilot.RECOVERY_DAYS}
    )


@router.post("/pilot/access", response_class=HTMLResponse, include_in_schema=False)
def generate_pilot_access(request: Request) -> HTMLResponse:
    session_id = session_from(request)
    if not pilot.enabled() or session_id is None:
        raise HTTPException(status_code=404)
    check_pilot_origin(request)
    try:
        code = pilot.issue_recovery_code(session_id)
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(
            status_code=503, detail="Код временно недоступен."
        ) from error
    if code is None:
        raise HTTPException(status_code=403, detail="Доступ к пилоту закрыт.")
    return templates.TemplateResponse(
        request,
        "pilot_access.html",
        {"code": code, "recovery_days": pilot.RECOVERY_DAYS},
    )


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def home(request: Request) -> HTMLResponse:
    return render_search(request, SearchCriteria())


@router.post("/", response_class=HTMLResponse, include_in_schema=False)
def search_form(
    request: Request, criteria: Annotated[SearchCriteria, Form()]
) -> HTMLResponse:
    return render_search(request, criteria)


@router.get("/saved", response_class=HTMLResponse, include_in_schema=False)
def saved_page(request: Request) -> HTMLResponse:
    session_id = session_from(request) or uuid4()
    try:
        saved = list_saved(session_id)
    except (CatalogUnavailable, psycopg.Error):
        saved = None
    response = templates.TemplateResponse(
        request,
        "saved.html",
        {
            "saved": saved,
            "stages": APPLICATION_STAGES,
            "grades": GRADE_LABELS,
            "work_modes": WORK_MODE_LABELS,
            "salary_text": salary_text,
        },
        status_code=503 if saved is None else 200,
    )
    prepare_session_response(request, response, session_id)
    return response


@router.get("/digest", response_class=HTMLResponse, include_in_schema=False)
def digest_page(request: Request) -> HTMLResponse:
    session_id = session_from(request) or uuid4()
    try:
        subscription = load_subscription(session_id=session_id)
        vacancies = recent_matches(subscription) if subscription else []
    except (CatalogUnavailable, psycopg.Error):
        subscription = None
        vacancies = None
    response = templates.TemplateResponse(
        request,
        "digest.html",
        {
            "subscription": subscription,
            "rss_url": site_url(request, "digest_feed", token=subscription.rss_token)
            if subscription
            else None,
            "vacancies": vacancies,
            "grades": GRADE_LABELS,
            "work_modes": WORK_MODE_LABELS,
            "roles": ROLE_LABELS,
            "skills": SKILL_LABELS,
            "salary_text": salary_text,
        },
        headers={"Referrer-Policy": "no-referrer"},
        status_code=503 if vacancies is None else 200,
    )
    prepare_session_response(request, response, session_id)
    return response


def site_url(request: Request, name: str, **params) -> str:
    url = request.url_for(name, **params)
    return str(url.replace(scheme="https") if pilot.enabled() else url)


@router.get("/digest/rss/{token}.xml", include_in_schema=False, name="digest_feed")
def digest_feed(request: Request, token: UUID) -> Response:
    try:
        subscription = load_subscription(token=token)
        if subscription is None or (
            pilot.enabled() and not pilot.invited_session(subscription.session_id)
        ):
            raise HTTPException(status_code=404, detail="Подписка не найдена.")
        vacancies = recent_matches(subscription)
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(
            status_code=503, detail="Подборка временно недоступна."
        ) from error
    return Response(
        digest_xml(vacancies, site_url(request, "home")),
        media_type="application/rss+xml; charset=utf-8",
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.post("/api/v1/subscription", status_code=204, tags=["matching"])
def save_subscription(request: Request, criteria: SearchCriteria) -> Response:
    session_id = session_from(request) or uuid4()
    try:
        subscribe(session_id, criteria)
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(
            status_code=503, detail="Подписка временно недоступна."
        ) from error
    response = Response(status_code=204)
    prepare_session_response(request, response, session_id)
    return response


@router.delete("/api/v1/subscription", status_code=204, tags=["matching"])
def remove_subscription(request: Request) -> Response:
    session_id = session_from(request)
    if session_id:
        try:
            unsubscribe(session_id)
        except (CatalogUnavailable, psycopg.Error) as error:
            raise HTTPException(
                status_code=503, detail="Подписка временно недоступна."
            ) from error
    return Response(status_code=204)


@router.post("/api/v1/matches", tags=["matching"])
def get_matches(
    request: Request, response: Response, criteria: SearchCriteria
) -> Matches:
    session_id = session_from(request) or uuid4()
    try:
        view = record_search(session_id, load_catalog(), criteria)
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(status_code=503, detail="Catalog is unavailable") from error
    prepare_session_response(request, response, session_id)
    return view.results


@router.post("/api/v1/feedback", status_code=204, tags=["matching"])
def submit_feedback(request: Request, feedback: Feedback) -> Response:
    session_id = session_from(request)
    if session_id is None:
        raise HTTPException(status_code=404, detail="Vacancy impression was not found")
    try:
        record_feedback(session_id, feedback)
    except UnknownImpression as error:
        raise HTTPException(
            status_code=404, detail="Vacancy impression was not found"
        ) from error
    except FeedbackConflict as error:
        raise HTTPException(
            status_code=409, detail="Action ID is already in use"
        ) from error
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(
            status_code=503, detail="Could not record feedback"
        ) from error
    return Response(status_code=204)


@router.post("/api/v1/applications/status", status_code=204, tags=["matching"])
def update_application(request: Request, update: ApplicationUpdate) -> Response:
    session_id = session_from(request)
    if session_id is None:
        raise HTTPException(status_code=404, detail="Сохранённая вакансия не найдена.")
    try:
        set_application_stage(session_id, update)
    except UnknownApplication as error:
        raise HTTPException(
            status_code=404, detail="Сохранённая вакансия не найдена."
        ) from error
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(
            status_code=503, detail="Не удалось сохранить статус."
        ) from error
    return Response(status_code=204)


def format_time(value: datetime) -> str:
    return value.astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК")


class ReviewInput(BaseModel):
    source: str = Field(pattern=SOURCE_PATTERN)
    vacancy_id: str = Field(min_length=1, max_length=200)
    facts: list[
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True, min_length=1, max_length=MAX_FACT_LENGTH
            ),
        ]
    ] = Field(max_length=MAX_FACTS)
    generate: bool = False
    language: Language = "ru"


class ReviewResult(BaseModel):
    requirements: list[RequirementMatch]
    draft: LetterDraft | None


def vacancy_for_review(source: str, vacancy_id: str) -> StoredVacancy:
    try:
        vacancy = load_vacancy(source, vacancy_id)
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(
            status_code=503, detail="Каталог временно недоступен."
        ) from error
    if vacancy is None or vacancy.unavailable_at is not None:
        raise HTTPException(status_code=404, detail="Вакансия снята или не найдена.")
    return vacancy


@router.get("/review", response_class=HTMLResponse, include_in_schema=False)
def vacancy_review_page(
    request: Request,
    source: Annotated[str, Query(pattern=SOURCE_PATTERN)],
    vacancy_id: Annotated[str, Query(min_length=1, max_length=200)],
) -> HTMLResponse:
    vacancy = vacancy_for_review(source, vacancy_id)
    return templates.TemplateResponse(
        request,
        "review.html",
        {
            "vacancy": vacancy,
            "requirements": extract_requirements(vacancy),
            "priorities": PRIORITIES,
            "grades": GRADE_LABELS,
            "work_modes": WORK_MODE_LABELS,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/api/v1/vacancies/review",
    tags=["matching"],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": ReviewInput.model_json_schema()}
            },
        },
    },
)
async def review_vacancy(request: Request, response: Response) -> ReviewResult:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 48_000:
            raise HTTPException(
                status_code=413, detail="Слишком много фрагментов текста."
            )
        body.extend(chunk)
    try:
        payload = ReviewInput.model_validate_json(body)
    except ValidationError:
        raise HTTPException(
            status_code=422, detail="Проверьте выбранные фрагменты."
        ) from None
    response.headers["Cache-Control"] = "no-store"
    facts = [" ".join(fact.split()) for fact in payload.facts]
    if payload.generate and not facts:
        raise HTTPException(
            status_code=422, detail="Подтвердите хотя бы один фрагмент опыта."
        )

    def run() -> ReviewResult:
        vacancy = vacancy_for_review(payload.source, payload.vacancy_id)
        requirements = match_requirements(extract_requirements(vacancy), facts)
        draft = (
            make_letter(vacancy, requirements, facts, payload.language)
            if payload.generate
            else None
        )
        return ReviewResult(requirements=requirements, draft=draft)

    return await run_in_threadpool(run)


@router.get("/status", response_class=HTMLResponse, include_in_schema=False)
def status_page(request: Request) -> HTMLResponse:
    try:
        status = read_catalog_status()
    except (CatalogUnavailable, psycopg.Error):
        status = None
    return templates.TemplateResponse(
        request,
        "status.html",
        {
            "status": status,
            "format_time": format_time,
            "errors": ERROR_LABELS,
            "labels": {
                "waiting": "Ожидаем первое обновление",
                "running": "Идёт обновление",
                "success": "Каталог обновлён",
                "failed": "Ошибка последнего обновления",
                "stale": "Обновление задерживается",
            },
        },
        headers={"Cache-Control": "no-store"},
        status_code=503 if status is None else 200,
    )


@router.get("/api/v1/status", tags=["system"])
def status_data(response: Response) -> CatalogStatus:
    response.headers["Cache-Control"] = "no-store"
    try:
        return read_catalog_status()
    except (CatalogUnavailable, psycopg.Error) as error:
        raise HTTPException(status_code=503, detail="Status is unavailable") from error
