from argparse import ArgumentParser
from json import dumps

import psycopg
from psycopg.rows import dict_row

from app.catalog import database_url


def report_metrics(*, only_pilot: bool = False) -> dict:
    with psycopg.connect(
        database_url(), connect_timeout=2, row_factory=dict_row
    ) as connection:
        report = connection.execute(
            """
            WITH cohort AS (
                SELECT session_id FROM pilot_invites WHERE redeemed_at IS NOT NULL AND NOT verification_only
            ),
            searches AS (
                SELECT * FROM search_results
                WHERE NOT %s OR session_id IN (SELECT session_id FROM cohort)
            ),
            impressions AS (
                SELECT i.* FROM search_impressions AS i JOIN searches USING (result_id)
            ),
            reactions AS (
                SELECT e.* FROM vacancy_events AS e JOIN searches USING (result_id)
            ),
            first_search AS (
                SELECT session_id, min(created_at) AS first_at FROM searches GROUP BY session_id
            ),
            first_nonempty AS (
                SELECT DISTINCT ON (session_id) session_id, result_id
                FROM searches
                WHERE EXISTS (
                    SELECT 1 FROM impressions WHERE impressions.result_id = searches.result_id
                )
                ORDER BY session_id, created_at, result_id
            ),
            applications AS (
                SELECT DISTINCT session_id, source, external_id
                FROM application_events
                WHERE stage IN ('applied', 'interview')
                    AND (NOT %s OR session_id IN (SELECT session_id FROM cohort))
            )
            SELECT
                (SELECT count(*) FROM pilot_invites WHERE NOT verification_only) AS invites_issued,
                (SELECT count(*) FROM cohort) AS pilot_participants,
                (SELECT count(*) FROM searches) AS searches,
                (SELECT count(*) FROM first_search) AS sessions_with_search,
                (SELECT count(DISTINCT result_id) FROM impressions) AS nonempty_searches,
                (SELECT count(*) FROM (SELECT 1 FROM impressions GROUP BY result_id HAVING count(*) >= 5) AS shortlists) AS searches_with_five,
                (SELECT count(*) FROM impressions) AS shown_vacancies,
                (SELECT count(*) FROM reactions WHERE action = 'open') AS opens,
                (
                    SELECT coalesce(jsonb_object_agg(position, to_jsonb(counts) - 'position'), '{}'::jsonb)
                    FROM (
                        SELECT position, count(*) AS shown, count(*) FILTER (WHERE EXISTS (
                            SELECT 1 FROM reactions WHERE action = 'open'
                                AND reactions.result_id = impressions.result_id
                                AND reactions.position = impressions.position
                        )) AS opened
                        FROM impressions GROUP BY position
                    ) AS counts
                ) AS opens_by_position,
                (
                    SELECT coalesce(jsonb_object_agg(reason, total), '{}'::jsonb)
                    FROM (
                        SELECT reason, count(*) AS total
                        FROM reactions WHERE action = 'dismiss' GROUP BY reason
                    ) AS dismissals
                ) AS dismiss_reasons,
                (SELECT count(*) FROM applications) AS self_reported_applications,
                (SELECT count(DISTINCT session_id) FROM applications) AS sessions_with_application,
                (SELECT count(*) FROM first_search WHERE first_at <= now() - interval '8 days') AS eligible_for_d7,
                (
                    SELECT count(*) FROM first_search AS first
                    WHERE first_at <= now() - interval '8 days' AND EXISTS (
                        SELECT 1 FROM searches
                        WHERE searches.session_id = first.session_id
                            AND searches.created_at >= first.first_at + interval '7 days'
                            AND searches.created_at < first.first_at + interval '8 days'
                    )
                ) AS returned_on_d7,
                count(*) AS sessions_with_nonempty_search,
                count(*) FILTER (WHERE EXISTS (
                    SELECT 1 FROM reactions
                    WHERE reactions.result_id = first_nonempty.result_id AND action = 'save'
                )) AS sessions_with_first_search_save
            FROM first_nonempty
            """,
            (only_pilot, only_pilot),
        ).fetchone()
    for rate, total, base in [
        ("shortlist_coverage", "searches_with_five", "searches"),
        (
            "application_session_rate",
            "sessions_with_application",
            "sessions_with_search",
        ),
        ("d7_return_rate", "returned_on_d7", "eligible_for_d7"),
    ]:
        report[rate] = round(report[total] / report[base], 4) if report[base] else None
    return report


def main() -> None:
    parser = ArgumentParser(description="Report coverage, applications and retention.")
    parser.add_argument(
        "--pilot",
        action="store_true",
        help="Only report browsers that redeemed an invite",
    )
    args = parser.parse_args()
    print(dumps(report_metrics(only_pilot=args.pilot), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
