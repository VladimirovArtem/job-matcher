import re
from collections.abc import Callable
from datetime import date
from typing import Literal
from unicodedata import normalize
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, field_validator
from snowballstemmer import stemmer

from app.catalog import Amount, Grade, Role, StoredVacancy, WorkMode
from app.skills import SKILL_LABELS

ROLE_LABELS = {
    "data_analyst": "Аналитик данных",
    "bi_analyst": "BI-аналитик",
    "product_analyst": "Продуктовый аналитик",
}
GRADE_LABELS = {"junior": "Junior", "middle": "Middle"}
WORK_MODE_LABELS = {"remote": "Удалённо", "hybrid": "Гибрид", "on_site": "В офисе"}
CURRENCY_LABELS = {"RUB": "₽", "USD": "$", "EUR": "€"}

ROLE_TERMS = {
    "data_analyst": "анализ данных; data analyst",
    "bi_analyst": "бизнес-аналитика; business intelligence; BI analyst",
    "product_analyst": "продуктовая аналитика; product analyst",
}
SKILL_TERMS = {
    "a_b_testing": "A/B testing, проверка гипотез и эксперименты",
    "datalens": "дашборды и визуализация данных",
    "power_bi": "дашборды и визуализация данных",
    "postgresql": "Postgres",
    "tableau": "дашборды и визуализация данных",
}
QUERY_STOP_WORDS = {
    "без",
    "буду",
    "где",
    "для",
    "есть",
    "задачи",
    "или",
    "интересует",
    "интересно",
    "ищу",
    "как",
    "могу",
    "можно",
    "надо",
    "работа",
    "работать",
    "работу",
    "хочу",
    "чтобы",
    "это",
    "would",
    "want",
    "like",
    "for",
    "with",
    "and",
    "the",
}
VacancyKey = tuple[str, str]
SemanticLookup = Callable[[list[StoredVacancy], str], dict[VacancyKey, float]]
Reranker = Callable[[list[float]], float]
RankingVersion = Literal["rules-v1", "lexical-v1", "hybrid-v2", "feedback-v1"]
RANKING_FEATURES = (
    "baseline",
    "role_match",
    "covered_skills",
    "grade_match",
    "mode_match",
    "region_match",
    "salary_below",
    "lexical_match",
    "semantic_match",
    "saved_skills_match",
    "recency",
)


class SearchCriteria(BaseModel):
    role: Role = "data_analyst"
    intent: str | None = Field(default=None, max_length=240)
    skills: list[str] = Field(default_factory=list, max_length=30)
    region: str | None = Field(default=None, max_length=100)
    strict_region: bool = False
    grade: Grade | None = None
    work_mode: WorkMode | None = None
    strict_work_mode: bool = False
    min_salary: Amount | None = None
    currency: Literal["RUB", "USD", "EUR"] = "RUB"

    @field_validator(
        "intent", "region", "grade", "work_mode", "min_salary", mode="before"
    )
    @classmethod
    def empty_to_null(cls, value: object) -> object:
        return value.strip() or None if isinstance(value, str) else value

    @field_validator("skills")
    @classmethod
    def normalize_skills(cls, values: list[str]) -> list[str]:
        normalized = {value.strip().casefold().replace(" ", "_") for value in values}
        if normalized - SKILL_LABELS.keys():
            raise ValueError("select skills from the available options")
        return [skill for skill in SKILL_LABELS if skill in normalized]


class Match(BaseModel):
    vacancy: StoredVacancy
    position: int = 0
    score: int
    reasons: list[str]
    intent_matches: list[str] = Field(default_factory=list)
    salary_below_expectations: bool
    ranking_features: list[float] = Field(default_factory=list, exclude=True)


class Matches(BaseModel):
    result_id: UUID = Field(default_factory=uuid4)
    ranking_version: RankingVersion = "rules-v1"
    catalog_as_of: date | None = None
    total: int
    items: list[Match]
    active_filters: list[str]


def vacancy_text(vacancy: StoredVacancy) -> str:
    fields = [vacancy.title, ROLE_TERMS[vacancy.role]]
    for skill in sorted(set(vacancy.mentioned_skills)):
        fields.append(SKILL_LABELS.get(skill, skill))
        if skill in SKILL_TERMS:
            fields.append(SKILL_TERMS[skill])
    return "; ".join(fields)


def search_terms(text: str) -> dict[str, str]:
    russian = stemmer("russian")
    english = stemmer("english")
    words = re.findall(r"[^\W_]+", normalize("NFKC", text).casefold().replace("ё", "е"))
    return {
        (english if word.isascii() else russian).stemWord(word): word
        for word in words
        if len(word) >= 2 and not word.isdigit() and word not in QUERY_STOP_WORDS
    }


def rank(
    vacancies: list[StoredVacancy],
    criteria: SearchCriteria,
    *,
    semantic_lookup: SemanticLookup | None = None,
    reranker: Reranker | None = None,
    saved_skills: frozenset[str] = frozenset(),
) -> Matches:
    strict_region = criteria.region if criteria.strict_region else None
    strict_mode = criteria.work_mode if criteria.strict_work_mode else None
    filters = [
        label for label in [strict_region, WORK_MODE_LABELS.get(strict_mode)] if label
    ]
    candidates = [
        vacancy
        for vacancy in vacancies
        if (not strict_region or vacancy.region == strict_region)
        and (not strict_mode or vacancy.work_mode == strict_mode)
    ]
    results = [score_match(vacancy, criteria) for vacancy in candidates]
    intent_signals = {}
    version: RankingVersion = "rules-v1"
    if criteria.intent and candidates:
        vector = semantic_lookup(candidates, criteria.intent) if semantic_lookup else {}
        keys = {(item.source, item.external_id) for item in candidates}
        use_vector = keys == vector.keys()
        version = "hybrid-v2" if use_vector else "lexical-v1"
        query_terms = search_terms(criteria.intent)
        overlaps = []
        for item in results:
            doc_terms = search_terms(vacancy_text(item.vacancy))
            overlaps.append(
                [word for stem, word in query_terms.items() if stem in doc_terms]
            )
        has_lexical_evidence = any(overlaps)
        for item, overlap in zip(results, overlaps, strict=True):
            lexical = len(overlap) / max(len(query_terms), 1)
            item.intent_matches = overlap[:3]
            dense = 0.0
            if use_vector:
                similarity = vector[(item.vacancy.source, item.vacancy.external_id)]
                dense = max(0, min(1, similarity))
                if has_lexical_evidence:
                    item.score = round(0.60 * item.score + 25 * lexical + 15 * dense)
                else:
                    item.score = round(0.75 * item.score + 25 * dense)
            elif has_lexical_evidence:
                item.score = round(0.80 * item.score + 20 * lexical)
            intent_signals[(item.vacancy.source, item.vacancy.external_id)] = (
                lexical,
                dense,
            )

    catalog_date = max((vacancy.snapshot_on for vacancy in vacancies), default=None)
    for item in results:
        vacancy = item.vacancy
        skills = set(vacancy.mentioned_skills)
        lexical, dense = intent_signals.get(
            (vacancy.source, vacancy.external_id), (0.0, 0.0)
        )
        age = max(
            0, ((catalog_date or vacancy.snapshot_on) - vacancy.published_on).days
        )
        item.ranking_features = [
            item.score / 100,
            float(vacancy.role == criteria.role),
            len(skills.intersection(criteria.skills)) / max(1, len(criteria.skills)),
            float(criteria.grade is not None and vacancy.grade == criteria.grade),
            float(
                criteria.work_mode is not None
                and vacancy.work_mode == criteria.work_mode
            ),
            float(criteria.region is not None and vacancy.region == criteria.region),
            float(item.salary_below_expectations),
            lexical,
            dense,
            len(skills & saved_skills) / max(1, len(skills)),
            max(0, 1 - age / 90),
        ]
    if reranker and results:
        version = "feedback-v1"
    results.sort(
        key=lambda match: (
            -(reranker(match.ranking_features) if reranker else match.score),
            -match.vacancy.published_on.toordinal(),
            match.vacancy.source,
            match.vacancy.external_id,
        )
    )
    top = results[:10]
    for position, item in enumerate(top, start=1):
        item.position = position
    return Matches(
        catalog_as_of=catalog_date,
        ranking_version=version,
        total=len(results),
        items=top,
        active_filters=filters,
    )


def score_match(vacancy: StoredVacancy, criteria: SearchCriteria) -> Match:
    role_matches = vacancy.role == criteria.role
    score = 30 if role_matches else 15
    reasons = [
        "Совпадает с выбранной ролью" if role_matches else "Смежная роль в аналитике"
    ]

    mentioned_skills = set(vacancy.mentioned_skills)
    matched = [skill for skill in criteria.skills if skill in mentioned_skills]
    if matched:
        score += round(50 * len(matched) / len(mentioned_skills))
        reasons.append(
            "Совпали навыки · " + ", ".join(SKILL_LABELS[skill] for skill in matched)
        )
    elif criteria.skills:
        reasons.append(
            "В вакансии указаны другие навыки"
            if mentioned_skills
            else "Навыки требуют уточнения"
        )

    conditions = []
    if criteria.grade:
        if vacancy.grade == criteria.grade:
            score += 10
            conditions.append("подходящий грейд")
        elif vacancy.grade is None:
            conditions.append("грейд уточняется")
    if criteria.work_mode:
        if vacancy.work_mode == criteria.work_mode:
            score += 10
            conditions.append("подходящий формат")
        elif vacancy.work_mode is None:
            conditions.append("формат уточняется")
    if criteria.region and vacancy.region != criteria.region:
        conditions.append("другой регион" if vacancy.region else "регион уточняется")
    if conditions:
        reasons.append(", ".join(conditions).capitalize())

    return Match(
        vacancy=vacancy,
        score=score,
        reasons=reasons,
        salary_below_expectations=(
            criteria.min_salary is not None
            and vacancy.salary_max is not None
            and vacancy.currency == criteria.currency
            and vacancy.salary_max < criteria.min_salary
        ),
    )
