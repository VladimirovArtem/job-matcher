from argparse import ArgumentParser
from hashlib import sha256
from os import getenv
from re import compile
from secrets import token_urlsafe
from uuid import UUID, uuid4

import psycopg

from app.catalog import database_url

RECOVERY_PREFIX = "r-"
RECOVERY_DAYS = 30
ACCESS_CODE = compile(r"(?:r-)?[A-Za-z0-9_-]{32}")


def enabled() -> bool:
    return getenv("JOB_MATCHER_PILOT_ENABLED") == "1"


def invited_session(session_id: UUID) -> bool:
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        return (
            connection.execute(
                "SELECT 1 FROM pilot_invites WHERE session_id = %s AND revoked_at IS NULL",
                (session_id,),
            ).fetchone()
            is not None
        )


def redeem(token: str) -> UUID | None:
    session_id = uuid4()
    digest = sha256(token.encode("utf-8")).hexdigest()
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        if len(token) == 34 and token.startswith(RECOVERY_PREFIX):
            row = connection.execute(
                """
                SELECT session_id FROM pilot_invites
                WHERE recovery_token_hash = %s AND session_id IS NOT NULL
                    AND revoked_at IS NULL AND recovery_expires_at > clock_timestamp()
                """,
                (digest,),
            ).fetchone()
            return row[0] if row else None
        row = connection.execute(
            """
            UPDATE pilot_invites SET session_id = %s, redeemed_at = clock_timestamp()
            WHERE token_hash = %s AND session_id IS NULL AND revoked_at IS NULL
                AND expires_at > clock_timestamp()
            RETURNING session_id
            """,
            (session_id, digest),
        ).fetchone()
        return row[0] if row else None


def issue_recovery_code(session_id: UUID) -> str | None:
    token = RECOVERY_PREFIX + token_urlsafe(24)
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        changed = connection.execute(
            """
            UPDATE pilot_invites SET recovery_token_hash = %s,
                recovery_expires_at = clock_timestamp() + make_interval(days => %s)
            WHERE session_id = %s AND revoked_at IS NULL
            """,
            (sha256(token.encode("utf-8")).hexdigest(), RECOVERY_DAYS, session_id),
        ).rowcount
    return token if changed == 1 else None


def issue_invites(count: int, days: int, *, verification: bool = False) -> list[str]:
    codes = [token_urlsafe(24) for _ in range(count)]
    with (
        psycopg.connect(database_url(), connect_timeout=2) as connection,
        connection.cursor() as cursor,
    ):
        cursor.executemany(
            """
            INSERT INTO pilot_invites (token_hash, expires_at, verification_only)
            VALUES (%s, clock_timestamp() + make_interval(days => %s), %s)
            """,
            [
                (sha256(code.encode("utf-8")).hexdigest(), days, verification)
                for code in codes
            ],
        )
    return codes


def revoke_invite(token: str) -> bool:
    with psycopg.connect(database_url(), connect_timeout=2) as connection:
        return (
            connection.execute(
                """
                UPDATE pilot_invites SET revoked_at = clock_timestamp(),
                    recovery_token_hash = NULL, recovery_expires_at = NULL
            WHERE token_hash = %s AND revoked_at IS NULL
            """,
                (sha256(token.encode("utf-8")).hexdigest(),),
            ).rowcount
            == 1
        )


def main() -> None:
    from getpass import getpass
    from urllib.parse import urlsplit

    parser = ArgumentParser(description="Manage closed-pilot invitations.")
    actions = parser.add_subparsers(dest="action", required=True)
    issue = actions.add_parser("issue", help="Issue new one-use invitations")
    issue.add_argument(
        "--count", type=int, default=5, choices=range(1, 21), metavar="1–20"
    )
    issue.add_argument(
        "--days", type=int, default=14, choices=range(1, 91), metavar="1–90"
    )
    issue.add_argument("--url", help="Public HTTPS base URL")
    issue.add_argument(
        "--verification",
        action="store_true",
        help="Exclude browser from pilot metrics and training",
    )
    actions.add_parser(
        "revoke", help="Revoke an invitation, including an enrolled browser"
    )
    args = parser.parse_args()
    if args.action == "revoke":
        code = getpass("Invitation code: ").strip().split("#")[-1]
        print(
            "Invitation revoked." if revoke_invite(code) else "No matching invitation."
        )
        return
    if args.url:
        parts = urlsplit(args.url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            parser.error("--url must be the HTTPS base URL of the pilot")
    for code in issue_invites(args.count, args.days, verification=args.verification):
        print(f"{args.url.rstrip('/')}/pilot#{code}" if args.url else code)


if __name__ == "__main__":
    main()
