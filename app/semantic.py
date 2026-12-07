import logging
from collections.abc import Iterable
from functools import lru_cache
from hashlib import sha256
from json import dumps
from math import isfinite
from os import getenv
from threading import Lock
from typing import TYPE_CHECKING

import psycopg

from app.catalog import CatalogUnavailable, StoredVacancy, database_url, load_catalog
from app.matching import VacancyKey, vacancy_text

if TYPE_CHECKING:
    from fastembed import TextEmbedding

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MODEL_VERSION = "minilm-l12-v2-q-v1"
MODEL_CACHE_ENV = "JOB_MATCHER_MODEL_CACHE"
INDEX_LOCK = 0x4A4D0004
VECTOR_DIMENSIONS = 384

logger = logging.getLogger(__name__)
inference_lock = Lock()

CURRENT_DOCUMENTS = """
    FROM vacancy_embeddings AS indexed
    JOIN unnest(%s::text[], %s::text[], %s::text[]) AS requested(source, external_id, document_hash)
      USING (source, external_id, document_hash)
    WHERE indexed.model_version = %s
"""

UPSERT = """
    INSERT INTO vacancy_embeddings (source, external_id, model_version, document_hash, embedding)
    VALUES (%s, %s, %s, %s, %s::vector)
    ON CONFLICT (source, external_id) DO UPDATE SET
        model_version = EXCLUDED.model_version,
        document_hash = EXCLUDED.document_hash,
        embedding = EXCLUDED.embedding
"""


def fingerprint(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def vector_literal(numbers: Iterable[float]) -> str:
    values = [float(number) for number in numbers]
    if (
        len(values) != VECTOR_DIMENSIONS
        or not all(map(isfinite, values))
        or not any(values)
    ):
        raise ValueError("Invalid embedding")
    return "[" + ",".join(format(value, ".9g") for value in values) + "]"


def make_encoder(cache: str, *, download: bool) -> "TextEmbedding":
    from fastembed import TextEmbedding

    return TextEmbedding(
        model_name=MODEL_NAME,
        cache_dir=cache,
        providers=["CPUExecutionProvider"],
        threads=2,
        lazy_load=True,
        local_files_only=not download,
    )


@lru_cache(maxsize=1)
def query_encoder(cache: str) -> "TextEmbedding":
    return make_encoder(cache, download=False)


def similarity_scores(
    connection: psycopg.Connection, vacancies: list[StoredVacancy], intent: str
) -> dict[VacancyKey, float]:
    cache = getenv(MODEL_CACHE_ENV)
    if not cache or not vacancies:
        return {}

    sources = [vacancy.source for vacancy in vacancies]
    ids = [vacancy.external_id for vacancy in vacancies]
    hashes = [fingerprint(vacancy_text(vacancy)) for vacancy in vacancies]
    params = (sources, ids, hashes, MODEL_VERSION)
    count = connection.execute(
        "SELECT count(*) " + CURRENT_DOCUMENTS, params
    ).fetchone()[0]
    if count != len(vacancies):
        return {}

    try:
        with inference_lock:
            query_vector = vector_literal(next(query_encoder(cache).embed([intent])))
    except (ValueError, RuntimeError, OSError, ImportError) as error:
        logger.warning(
            "Local embedding inference unavailable (%s)", type(error).__name__
        )
        return {}

    rows = connection.execute(
        "SELECT indexed.source, indexed.external_id, 1 - (indexed.embedding <=> %s::vector) "
        + CURRENT_DOCUMENTS,
        (query_vector, *params),
    ).fetchall()
    return {
        (source, external_id): float(similarity)
        for source, external_id, similarity in rows
    }


def build_index(cache: str) -> int:
    with psycopg.connect(
        database_url(), autocommit=True, connect_timeout=5
    ) as connection:
        locked = connection.execute(
            "SELECT pg_try_advisory_lock(%s)", (INDEX_LOCK,)
        ).fetchone()[0]
        if not locked:
            return 0
        vacancies = load_catalog()
        existing = {
            (source, external_id): document_hash
            for source, external_id, document_hash in connection.execute(
                "SELECT source, external_id, document_hash FROM vacancy_embeddings WHERE model_version = %s",
                (MODEL_VERSION,),
            )
        }
        obsolete = []
        for vacancy in vacancies:
            text = vacancy_text(vacancy)
            document_hash = fingerprint(text)
            if existing.get((vacancy.source, vacancy.external_id)) != document_hash:
                obsolete.append((vacancy, text, document_hash))

        encoder = make_encoder(cache, download=True)
        # With lazy loading, ensuring the cache alone does not start an ONNX session.
        if not obsolete:
            return 0

        vectors = encoder.embed([text for _, text, _ in obsolete], batch_size=16)
        rows = [
            (
                vacancy.source,
                vacancy.external_id,
                MODEL_VERSION,
                document_hash,
                vector_literal(vector),
            )
            for (vacancy, _, document_hash), vector in zip(
                obsolete, vectors, strict=True
            )
        ]
        with connection.transaction(), connection.cursor() as cursor:
            cursor.executemany(UPSERT, rows)
        return len(rows)


def main() -> None:
    cache = getenv(MODEL_CACHE_ENV)
    if not cache:
        raise SystemExit(f"Set {MODEL_CACHE_ENV} to a model cache directory")
    try:
        count = build_index(cache)
    except (
        CatalogUnavailable,
        psycopg.Error,
        OSError,
        RuntimeError,
        ValueError,
        ImportError,
    ) as error:
        raise SystemExit(
            f"Could not update the semantic index ({type(error).__name__})"
        ) from None
    print(dumps({"indexed": count, "model": MODEL_VERSION}))


if __name__ == "__main__":
    main()
