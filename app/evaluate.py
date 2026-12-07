from argparse import ArgumentParser
from functools import lru_cache
from json import dumps, loads
from math import log2, sqrt
from os import getenv
from pathlib import Path

import psycopg
from pydantic import BaseModel

from app.catalog import CatalogSnapshot, StoredVacancy, database_url
from app.matching import Reranker, SearchCriteria, SemanticLookup, rank, vacancy_text
from app.semantic import MODEL_CACHE_ENV, make_encoder

APP_DIR = Path(__file__).parent
DEFAULT_SNAPSHOT = APP_DIR.parent / "data" / "vacancies.sample.json"
DEFAULT_JUDGMENTS = APP_DIR / "ranking_judgments.json"


class Judgment(BaseModel):
    name: str
    criteria: SearchCriteria
    relevance: dict[str, int]
    expect_empty: bool = False


def ndcg_at_five(ranked_ids: list[str], relevance: dict[str, int]) -> float:
    def dcg(grades: list[int]) -> float:
        return sum(
            (2**grade - 1) / log2(index + 2) for index, grade in enumerate(grades[:5])
        )

    ideal = dcg(sorted(relevance.values(), reverse=True))
    return dcg([relevance.get(key, 0) for key in ranked_ids]) / ideal if ideal else 0.0


def read_benchmark(
    snapshot_file: Path, judgments_file: Path
) -> tuple[list[StoredVacancy], list[Judgment]]:
    snapshot = CatalogSnapshot.model_validate_json(
        snapshot_file.read_text(encoding="utf-8")
    )
    vacancies = [
        StoredVacancy(
            **row.model_dump(), source=snapshot.source, snapshot_on=snapshot.as_of
        )
        for row in snapshot.vacancies
    ]
    judgments = [
        Judgment.model_validate(row)
        for row in loads(judgments_file.read_text(encoding="utf-8"))
    ]
    known = {row.external_id for row in vacancies}
    for case in judgments:
        if case.relevance.keys() - known or any(
            not 0 <= grade <= 3 for grade in case.relevance.values()
        ):
            raise ValueError(f"invalid reference labels for {case.name}")
        if case.expect_empty == any(case.relevance.values()):
            raise ValueError(f"unexpected empty relevance set for {case.name}")
    return vacancies, judgments


def offline_semantics(cache: str, vacancies: list[StoredVacancy]) -> SemanticLookup:
    encoder = make_encoder(cache, download=False)

    def unit_vector(vector) -> list[float]:
        values = [float(value) for value in vector]
        length = sqrt(sum(value * value for value in values))
        return [value / length for value in values]

    vector_by_key = {
        (row.source, row.external_id): unit_vector(vector)
        for row, vector in zip(
            vacancies,
            encoder.embed([vacancy_text(row) for row in vacancies]),
            strict=True,
        )
    }

    @lru_cache(maxsize=128)
    def query_vector(intent: str) -> list[float]:
        return unit_vector(next(encoder.embed([intent])))

    def lookup(items: list[StoredVacancy], intent: str) -> dict[tuple[str, str], float]:
        query = query_vector(intent)
        return {
            key: sum(
                left * right
                for left, right in zip(vector_by_key[key], query, strict=True)
            )
            for key in ((row.source, row.external_id) for row in items)
        }

    return lookup


def evaluate(
    vacancies: list[StoredVacancy],
    judgments: list[Judgment],
    *,
    semantic: SemanticLookup | None = None,
    candidate: Reranker | None = None,
) -> dict:
    versions = ["rules-v1", "lexical-v1"]
    if semantic:
        versions.append("hybrid-v2")
    if candidate:
        versions.append("feedback-v1")
    evaluations: dict[str, dict] = {}
    for version in versions:
        details = []
        for case in judgments:
            criteria = (
                case.criteria.model_copy(update={"intent": None})
                if version == "rules-v1"
                else case.criteria
            )
            result = rank(
                vacancies,
                criteria,
                semantic_lookup=semantic
                if version in {"hybrid-v2", "feedback-v1"}
                else None,
                reranker=candidate if version == "feedback-v1" else None,
            )
            first = [item.vacancy.external_id for item in result.items[:5]]
            details.append(
                {
                    "case": case.name,
                    "ndcg_at_5": None
                    if case.expect_empty
                    else round(ndcg_at_five(first, case.relevance), 6),
                    "empty_ok": (result.total == 0) if case.expect_empty else None,
                }
            )
        scores = [
            item["ndcg_at_5"] for item in details if item["ndcg_at_5"] is not None
        ]
        evaluations[version] = {
            "mean_ndcg_at_5": round(sum(scores) / len(scores), 6),
            "failed_empty_cases": sum(item["empty_ok"] is False for item in details),
            "cases": details,
        }
    return {
        "semantic": semantic is not None,
        "scores": {
            name: result["mean_ndcg_at_5"] for name, result in evaluations.items()
        },
        "evaluations": evaluations,
    }


def evaluate_default(
    candidate: Reranker | None = None,
    *,
    snapshot_file: Path = DEFAULT_SNAPSHOT,
    judgments_file: Path = DEFAULT_JUDGMENTS,
) -> dict:
    vacancies, judgments = read_benchmark(snapshot_file, judgments_file)
    cache = getenv(MODEL_CACHE_ENV)
    semantic = offline_semantics(cache, vacancies) if cache else None
    return evaluate(vacancies, judgments, semantic=semantic, candidate=candidate)


def main() -> None:
    parser = ArgumentParser(description="Evaluate ranking on manually graded queries.")
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--judgments", type=Path, default=DEFAULT_JUDGMENTS)
    parser.add_argument(
        "--candidate",
        action="store_true",
        help="Include the most recently trained model",
    )
    args = parser.parse_args()
    candidate = None
    if args.candidate:
        from app.ranker import LearnedRanker

        with psycopg.connect(database_url(), connect_timeout=2) as connection:
            row = connection.execute(
                "SELECT version, weights FROM ranker_versions ORDER BY trained_at DESC LIMIT 1"
            ).fetchone()
        if not row:
            parser.error("no model has been trained")
        candidate = LearnedRanker(row[0], row[1]["values"])
    print(
        dumps(
            evaluate_default(
                candidate, snapshot_file=args.snapshot, judgments_file=args.judgments
            ),
            indent=2,
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
