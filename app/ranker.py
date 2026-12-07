from argparse import ArgumentParser
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from math import exp
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app import pilot
from app.catalog import database_url
from app.matching import RANKING_FEATURES

MIN_SESSIONS = 8
MIN_TRAIN_PAIRS = 25
MIN_HOLDOUT_PAIRS = 8


@dataclass(frozen=True)
class PreferencePair:
    session: UUID
    positive: list[float]
    negative: list[float]
    position_gap: int


def sigmoid(value: float) -> float:
    return 1 / (1 + exp(-max(-30, min(30, value))))


@dataclass(frozen=True)
class LearnedRanker:
    version: str
    weights: list[float]

    def __call__(self, signals: list[float]) -> float:
        margin = sum(
            weight * value for weight, value in zip(self.weights, signals, strict=True)
        )
        return 100 * (0.65 * signals[0] + 0.35 * sigmoid(margin))


def active_ranker(connection: psycopg.Connection) -> LearnedRanker | None:
    row = connection.execute(
        "SELECT version, weights FROM ranker_versions WHERE activated_at IS NOT NULL"
    ).fetchone()
    if row and tuple(row[1]["features"]) == RANKING_FEATURES:
        return LearnedRanker(row[0], row[1]["values"])
    return None


def load_pairs(connection: psycopg.Connection) -> list[PreferencePair]:
    rows = connection.execute(
        """
        WITH last_reaction AS (
            SELECT DISTINCT ON (event.result_id, event.position)
                event.result_id, event.session_id, event.position, event.action,
                impression.ranking_features AS signals
            FROM vacancy_events AS event
            JOIN search_impressions AS impression USING (result_id, position)
            WHERE event.action <> 'open' AND impression.ranking_features IS NOT NULL
                AND (NOT %s OR EXISTS (
                    SELECT 1 FROM pilot_invites
                    WHERE pilot_invites.session_id = event.session_id
                        AND redeemed_at IS NOT NULL AND NOT verification_only
                ))
            ORDER BY event.result_id, event.position, event.created_at DESC, event.action_id DESC
        )
        SELECT result_id, session_id, position, action, signals
        FROM last_reaction WHERE action IN ('save', 'dismiss') ORDER BY result_id, position
        """,
        (pilot.enabled(),),
    ).fetchall()
    searches = {}
    for result_id, session, position, action, signals in rows:
        if len(signals) == len(RANKING_FEATURES):
            searches.setdefault((session, result_id), []).append(
                (position, action, signals)
            )

    pairs = []
    counts: dict[UUID, int] = {}
    for (session, _), reactions in searches.items():
        if counts.get(session, 0) >= 24:
            continue
        positives = [
            (position, signals)
            for position, action, signals in reactions
            if action == "save"
        ]
        negatives = [
            (position, signals)
            for position, action, signals in reactions
            if action == "dismiss"
        ]
        if not positives or not negatives:
            continue
        gap, _, _, left, right = min(
            (abs(p_pos - n_pos), p_pos, n_pos, p_vec, n_vec)
            for p_pos, p_vec in positives
            for n_pos, n_vec in negatives
        )
        pairs.append(PreferencePair(session, left, right, gap))
        counts[session] = counts.get(session, 0) + 1
    return pairs


def split_by_session(
    pairs: list[PreferencePair],
) -> tuple[list[PreferencePair], list[PreferencePair]]:
    users = sorted(
        {pair.session for pair in pairs}, key=lambda key: sha256(key.bytes).digest()
    )
    holdout_users = set(users[: max(2, len(users) // 5)])
    return (
        [pair for pair in pairs if pair.session not in holdout_users],
        [pair for pair in pairs if pair.session in holdout_users],
    )


def fit(pairs: list[PreferencePair]) -> LearnedRanker:
    weighted_differences = [
        (
            [
                left - right
                for left, right in zip(pair.positive, pair.negative, strict=True)
            ],
            1 / (1 + 0.25 * max(0, pair.position_gap - 1)),
        )
        for pair in pairs
    ]
    total_weight = sum(weight for _, weight in weighted_differences)
    weights = [0.0] * len(RANKING_FEATURES)
    for _ in range(160):
        gradient = [0.025 * weight for weight in weights]
        for difference, importance in weighted_differences:
            margin = sum(
                weight * value
                for weight, value in zip(weights, difference, strict=True)
            )
            residual = (1 - sigmoid(margin)) * importance / total_weight
            for column, value in enumerate(difference):
                gradient[column] -= value * residual
        weights = [
            weight - 0.55 * delta
            for weight, delta in zip(weights, gradient, strict=True)
        ]
    digest = sha256(dumps([RANKING_FEATURES, weights]).encode("utf-8")).hexdigest()[:12]
    return LearnedRanker(f"feedback-v1-{digest}", weights)


def pair_accuracy(
    pairs: list[PreferencePair], model: LearnedRanker | None = None
) -> float:
    points = 0.0
    for pair in pairs:
        positive = model(pair.positive) if model else pair.positive[0]
        negative = model(pair.negative) if model else pair.negative[0]
        points += 1.0 if positive > negative else 0.5 if positive == negative else 0.0
    return points / len(pairs)


def train(connection: psycopg.Connection, *, activate: bool) -> dict:
    pairs = load_pairs(connection)
    training, holdout = split_by_session(pairs)
    report = {
        "sessions": len({pair.session for pair in pairs}),
        "training_pairs": len(training),
        "holdout_pairs": len(holdout),
    }
    if (
        report["sessions"] < MIN_SESSIONS
        or len(training) < MIN_TRAIN_PAIRS
        or len(holdout) < MIN_HOLDOUT_PAIRS
    ):
        return {"status": "insufficient_feedback"} | report

    from app.evaluate import evaluate_default

    model = fit(training)
    benchmark = evaluate_default(model)
    baseline = pair_accuracy(holdout)
    candidate = pair_accuracy(holdout, model)
    report |= {
        "version": model.version,
        "holdout_baseline": baseline,
        "holdout_candidate": candidate,
        "benchmark": benchmark["scores"],
    }
    scores = benchmark["scores"]
    accepted = (
        candidate >= baseline
        and benchmark["semantic"]
        and scores["feedback-v1"] >= scores["hybrid-v2"]
        and not benchmark["evaluations"]["feedback-v1"]["failed_empty_cases"]
    )
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(%s)", (0x4A4D0006,))
        connection.execute(
            """
            INSERT INTO ranker_versions (version, weights, evaluation) VALUES (%s, %s, %s)
            ON CONFLICT (version) DO UPDATE SET evaluation = EXCLUDED.evaluation
            """,
            (
                model.version,
                Jsonb({"features": RANKING_FEATURES, "values": model.weights}),
                Jsonb(report),
            ),
        )
        if activate and accepted:
            connection.execute(
                "UPDATE ranker_versions SET activated_at = NULL WHERE activated_at IS NOT NULL"
            )
            connection.execute(
                "UPDATE ranker_versions SET activated_at = clock_timestamp() WHERE version = %s",
                (model.version,),
            )
    return report | {
        "status": "activated" if activate and accepted else "trained",
        "accepted": accepted,
    }


def main() -> None:
    parser = ArgumentParser(
        description="Train and evaluate a reranker on explicit search feedback."
    )
    parser.add_argument(
        "--activate",
        action="store_true",
        help="Activate only after both evaluation gates pass",
    )
    parser.add_argument(
        "--deactivate", action="store_true", help="Return to the baseline"
    )
    args = parser.parse_args()
    if args.activate and args.deactivate:
        parser.error("choose only one activation option")
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        if args.deactivate:
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (0x4A4D0006,))
            connection.execute(
                "UPDATE ranker_versions SET activated_at = NULL WHERE activated_at IS NOT NULL"
            )
            outcome = {"status": "deactivated"}
        else:
            outcome = train(connection, activate=args.activate)
    print(dumps(outcome, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
