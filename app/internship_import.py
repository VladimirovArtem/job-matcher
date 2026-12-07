from argparse import ArgumentParser
from datetime import UTC, datetime
from json import dumps
from pathlib import Path
from sys import stdin
from typing import Any, TextIO

import psycopg
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)

from app.catalog import CatalogUnavailable, database_url, migrate
from app.internship_catalog import RUN_PREFIX, SOURCES, Internship, publish_internships


class ManualInternship(Internship):
    model_config = ConfigDict(extra="forbid")


class ManualSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    checked_at: AwareDatetime
    complete: StrictBool = False
    internships: list[ManualInternship]

    @model_validator(mode="before")
    @classmethod
    def add_snapshot_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict) or not isinstance(data.get("internships"), list):
            return data
        defaults = {"source": data.get("source"), "checked_at": data.get("checked_at")}
        return data | {
            "internships": [
                defaults | row if isinstance(row, dict) else row
                for row in data["internships"]
            ]
        }

    @model_validator(mode="after")
    def check_scope(self) -> "ManualSnapshot":
        if self.source not in SOURCES:
            raise ValueError("unknown internship source")
        if any(
            row.source != self.source or row.checked_at > self.checked_at
            for row in self.internships
        ):
            raise ValueError("internship source or check time is outside its snapshot")
        ids = {row.external_id for row in self.internships}
        if len(ids) != len(self.internships):
            raise ValueError("duplicate internship ID within the source")
        return self


class ManualImport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshots: list[ManualSnapshot] = Field(min_length=1, max_length=len(SOURCES))

    @model_validator(mode="after")
    def check_sources(self) -> "ManualImport":
        if len({snapshot.source for snapshot in self.snapshots}) != len(self.snapshots):
            raise ValueError("provide at most one snapshot per internship source")
        return self


def read_snapshots(stream: TextIO) -> list[ManualSnapshot]:
    batch = ManualImport.model_validate_json(stream.read())
    if any(snapshot.checked_at > datetime.now(UTC) for snapshot in batch.snapshots):
        raise ValueError("check time cannot be in the future")
    return batch.snapshots


def import_snapshots(
    connection: psycopg.Connection,
    snapshots: list[ManualSnapshot],
    *,
    only_if_unchecked: bool = False,
) -> list[dict]:
    reports = []
    with connection.transaction():
        for snapshot in sorted(snapshots, key=lambda value: value.source):
            if only_if_unchecked:
                # Check under the same lock as ordinary imports and refreshes.
                connection.execute(
                    "SELECT pg_advisory_xact_lock(%s)", (SOURCES[snapshot.source].lock,)
                )
                if connection.execute(
                    "SELECT 1 FROM catalog_sync_runs WHERE source = %s LIMIT 1",
                    (f"{RUN_PREFIX}{snapshot.source}",),
                ).fetchone():
                    continue
            written = publish_internships(
                connection,
                snapshot.source,
                snapshot.internships,
                snapshot.checked_at,
                complete=snapshot.complete,
                method="manual",
            )
            reports.append(
                {
                    "source": snapshot.source,
                    "checked_at": snapshot.checked_at.isoformat(),
                    "complete": snapshot.complete,
                    "checked": len(snapshot.internships),
                    "written": written,
                }
            )
    return reports


def seed_internships(path: str) -> None:
    with Path(path).open(encoding="utf-8-sig") as stream:
        snapshots = read_snapshots(stream)
    with psycopg.connect(database_url(), connect_timeout=3) as connection:
        import_snapshots(connection, snapshots, only_if_unchecked=True)


def main() -> None:
    parser = ArgumentParser(
        description="Загрузить карточки стажировок, проверенные вручную.",
        epilog=(
            "Формат см. в data/internships.manual.example.json. "
            "Для каждого источника укажите checked_at с часовым поясом и internships. "
            "Указывайте complete=true только после проверки всех разделов источника "
            "по двум направлениям и всем его брендам. Пустой полный снимок допустим. "
            "Статус open требует подтверждённого открытого отклика и официальной ссылки. "
            "Для Ozon и Ozon Банка указывайте source=ozon. "
            "Берите external_id из ссылки: числовой ID на career.ozon.ru "
            "или UUID на ozon.tech."
        ),
    )
    parser.add_argument("file", help="JSON-файл или '-' для чтения из stdin")
    args = parser.parse_args()
    try:
        if args.file == "-":
            snapshots = read_snapshots(stdin)
        else:
            with Path(args.file).open(encoding="utf-8-sig") as stream:
                snapshots = read_snapshots(stream)
        with psycopg.connect(database_url(), connect_timeout=3) as connection:
            migrate(connection)
            reports = import_snapshots(connection, snapshots)
    except ValidationError as error:
        details = error.errors(
            include_url=False, include_context=False, include_input=False
        )
        lines = [
            (".".join(map(str, detail["loc"])) or "снимок") + " — " + detail["msg"]
            for detail in details[:5]
        ]
        parser.exit(1, "Некорректный снимок стажировок\n" + "\n".join(lines) + "\n")
    except (ValueError, OSError, CatalogUnavailable) as error:
        parser.exit(1, f"Не удалось импортировать стажировки: {error}\n")
    except psycopg.Error as error:
        parser.exit(1, f"Ошибка базы данных при импорте ({type(error).__name__})\n")
    print(dumps(reports, ensure_ascii=False))


if __name__ == "__main__":
    main()
