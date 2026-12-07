from dataclasses import dataclass
from functools import partial
from typing import Literal, Self
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, model_validator

from app.catalog import StoredVacancy, database_url
from app.matching import Matches, SearchCriteria, rank
from app.ranker import active_ranker
from app.semantic import similarity_scores

DismissReason = Literal["role", "grade", "work_mode", "location", "salary", "other"]
ApplicationStage = Literal["saved", "applied", "interview"]
APPLICATION_STAGES: dict[ApplicationStage, str] = {
    "saved": "Сохранена",
    "applied": "Откликнулся",
    "interview": "Интервью",
}
DISMISS_REASONS: dict[DismissReason, str] = {
    "role": "Другая роль или стек",
    "grade": "Неподходящий грейд",
    "work_mode": "Неподходящий формат",
    "location": "Другой регион",
    "salary": "Зарплата",
    "other": "Другая причина",
}


class UnknownImpression(LookupError):
    pass


class FeedbackConflict(ValueError):
    pass


class UnknownApplication(LookupError):
    pass


class ApplicationUpdate(BaseModel):
    source: str = Field(min_length=1, max_length=60)
    external_id: str = Field(min_length=1, max_length=200)
    stage: ApplicationStage


class Feedback(BaseModel):
    result_id: UUID
    action_id: UUID
    source: str = Field(min_length=1, max_length=60)
    external_id: str = Field(min_length=1, max_length=200)
    action: Literal["save", "unsave", "dismiss", "restore", "open"]
    reason: DismissReason | None = None

    @model_validator(mode="after")
    def verify_reason(self) -> Self:
        if (self.action == "dismiss") != (self.reason is not None):
            raise ValueError("provide a reason only when dismissing a vacancy")
        return self


@dataclass(frozen=True)
class SearchView:
    results: Matches
    saved: set[tuple[str, str]]


@dataclass(frozen=True)
class SavedVacancy:
    vacancy: StoredVacancy
    result_id: UUID
    stage: ApplicationStage = "saved"


def record_search(
    session_id: UUID, vacancies: list[StoredVacancy], criteria: SearchCriteria
) -> SearchView:
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        preferences = connection.execute(
            """
            SELECT source, external_id, state
            FROM vacancy_preferences WHERE session_id = %s
            """,
            (session_id,),
        ).fetchall()
        dismissed = {
            (source, key) for source, key, state in preferences if state == "dismissed"
        }
        saved = {
            (source, key) for source, key, state in preferences if state == "saved"
        }
        saved_skills = frozenset(
            skill
            for row in vacancies
            if (row.source, row.external_id) in saved
            for skill in row.mentioned_skills
        )
        model = active_ranker(connection)
        results = rank(
            [
                row
                for row in vacancies
                if (row.source, row.external_id) not in dismissed
            ],
            criteria,
            semantic_lookup=partial(similarity_scores, connection),
            reranker=model,
            saved_skills=saved_skills,
        )
        results.catalog_as_of = max(
            (row.snapshot_on for row in vacancies), default=None
        )
        connection.execute(
            """
            INSERT INTO search_results (result_id, session_id, ranking_version, ranker_version)
            VALUES (%s, %s, %s, %s)
            """,
            (
                results.result_id,
                session_id,
                results.ranking_version,
                model.version if model else None,
            ),
        )
        with connection.cursor() as cursor:
            cursor.executemany(
                """
                INSERT INTO search_impressions (result_id, position, source, external_id, ranking_features)
                VALUES (%s, %s, %s, %s, %s)
                """,
                [
                    (
                        results.result_id,
                        item.position,
                        item.vacancy.source,
                        item.vacancy.external_id,
                        Jsonb(item.ranking_features),
                    )
                    for item in results.items
                ],
            )
    return SearchView(results, saved)


def list_saved(session_id: UUID) -> list[SavedVacancy]:
    with psycopg.connect(
        database_url(), connect_timeout=2, row_factory=dict_row
    ) as connection:
        rows = connection.execute(
            """
            SELECT vacancies.*, preference.result_id, preference.application_stage
            FROM vacancy_preferences AS preference
            JOIN vacancies USING (source, external_id)
            WHERE preference.session_id = %s AND preference.state = 'saved'
            ORDER BY preference.changed_at DESC, vacancies.source, vacancies.external_id
            """,
            (session_id,),
        ).fetchall()
    return [
        SavedVacancy(
            StoredVacancy.model_validate(row),
            row["result_id"],
            row["application_stage"],
        )
        for row in rows
    ]


def lock_preferences(connection: psycopg.Connection, session_id: UUID) -> None:
    # Commit state changes in one order for each visitor, including parallel requests.
    connection.execute(
        "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
        (0x4A4D0002, str(session_id)),
    )


def set_application_stage(session_id: UUID, update: ApplicationUpdate) -> None:
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        lock_preferences(connection, session_id)
        key = (session_id, update.source, update.external_id)
        current = connection.execute(
            """
            SELECT application_stage FROM vacancy_preferences
            WHERE session_id = %s AND source = %s AND external_id = %s AND state = 'saved'
            """,
            key,
        ).fetchone()
        if current is None:
            raise UnknownApplication
        if current[0] == update.stage:
            return
        connection.execute(
            """
            UPDATE vacancy_preferences SET application_stage = %s, changed_at = clock_timestamp()
            WHERE session_id = %s AND source = %s AND external_id = %s
            """,
            (update.stage, *key),
        )
        connection.execute(
            """
            INSERT INTO application_events (session_id, source, external_id, stage)
            VALUES (%s, %s, %s, %s)
            """,
            (*key, update.stage),
        )


def record_feedback(session_id: UUID, feedback: Feedback) -> None:
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        lock_preferences(connection, session_id)
        impression = connection.execute(
            """
            SELECT impression.position
            FROM search_impressions AS impression
            JOIN search_results AS result USING (result_id)
            WHERE result.session_id = %s AND result.result_id = %s
              AND impression.source = %s AND impression.external_id = %s
            """,
            (session_id, feedback.result_id, feedback.source, feedback.external_id),
        ).fetchone()
        if impression is None:
            raise UnknownImpression

        position = impression[0]
        event = (feedback.result_id, position, feedback.action, feedback.reason)
        inserted = connection.execute(
            """
            INSERT INTO vacancy_events (session_id, action_id, result_id, position, action, reason)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (session_id, action_id) DO NOTHING
            RETURNING action_id
            """,
            (session_id, feedback.action_id, *event),
        ).fetchone()
        if inserted is None:
            previous = connection.execute(
                """
                SELECT result_id, position, action, reason FROM vacancy_events
                WHERE session_id = %s AND action_id = %s
                """,
                (session_id, feedback.action_id),
            ).fetchone()
            if previous != event:
                raise FeedbackConflict
            return

        key = (session_id, feedback.source, feedback.external_id)
        if feedback.action in {"unsave", "restore"}:
            state = "saved" if feedback.action == "unsave" else "dismissed"
            connection.execute(
                """
                DELETE FROM vacancy_preferences
                WHERE session_id = %s AND source = %s AND external_id = %s
                  AND state = %s
                """,
                (*key, state),
            )
        elif feedback.action in {"save", "dismiss"}:
            state = "saved" if feedback.action == "save" else "dismissed"
            connection.execute(
                """
                INSERT INTO vacancy_preferences (session_id, source, external_id, state, result_id, position)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (session_id, source, external_id) DO UPDATE SET
                    state = EXCLUDED.state, result_id = EXCLUDED.result_id,
                    position = EXCLUDED.position, changed_at = clock_timestamp(),
                    application_stage = CASE
                        WHEN EXCLUDED.state = 'saved' AND vacancy_preferences.state = 'saved'
                        THEN vacancy_preferences.application_stage
                        ELSE 'saved'
                    END
                """,
                (*key, state, feedback.result_id, position),
            )
