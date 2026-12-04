"""Vector store: where chunks and their embeddings are kept and searched.

The real implementation uses PostgreSQL with the pgvector extension. Postgres
stores each chunk's text and metadata in ordinary columns and its embedding in
a ``vector`` column; pgvector's ``<=>`` operator measures cosine distance, and
an HNSW index (see schema.sql) makes "find the nearest chunks" fast.
"""

import asyncio
from collections.abc import Sequence
from importlib.resources import files
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..config import Settings
from .models import Chunk, EmbeddedChunk, IndexInfo, RetrievedChunk, SourceKind

if TYPE_CHECKING:
    # Only imported for type hints, so importing this module doesn't need a
    # database driver at runtime until a connection is actually made.
    from psycopg import AsyncConnection

# schema.sql sits next to this file inside the package. Reading it through
# importlib.resources works the same in a source checkout and in the
# installed package inside the Docker image.
_SCHEMA_FILE = "schema.sql"
_DIMENSIONS_PLACEHOLDER = "{dimensions}"


def load_schema_sql(dimensions: int) -> str:
    """Return schema.sql with the vector size filled in.

    ``str.replace`` rather than ``str.format`` so a stray brace elsewhere in
    the SQL can never break it.
    """
    if dimensions <= 0:
        raise ValueError(f"embedding dimensions must be positive, got {dimensions}")
    sql = files(__package__).joinpath(_SCHEMA_FILE).read_text(encoding="utf-8")
    return sql.replace(_DIMENSIONS_PLACEHOLDER, str(dimensions))


@runtime_checkable
class VectorStore(Protocol):
    """What the rest of the RAG code needs from storage.

    A Protocol so tests can use an in-memory fake instead of a real database.
    """

    async def ensure_schema(self, info: IndexInfo) -> None:
        """Create the tables and indexes if missing, and record ``info``."""
        ...

    async def get_index_info(self) -> IndexInfo | None:
        """Which embedding model built the index, or None if nothing is ingested."""
        ...

    async def replace_source(self, source_id: str, chunks: Sequence[EmbeddedChunk]) -> None:
        """Replace every stored chunk of one source with ``chunks``.

        Delete-then-insert in a single transaction: re-ingesting a source that
        changed upstream leaves no stale chunks behind, and a failure halfway
        leaves the previous version intact.
        """
        ...

    async def search(
        self,
        query_embedding: Sequence[float],
        top_k: int,
        *,
        dialect: str | None = None,
        kinds: Sequence[SourceKind] | None = None,
    ) -> list[RetrievedChunk]:
        """Return the ``top_k`` chunks closest to ``query_embedding``, best first.

        ``dialect`` and ``kinds`` optionally restrict the search, e.g. to IBM
        Enterprise COBOL documentation only.
        """
        ...

    async def close(self) -> None:
        """Release the database connection."""
        ...


class StoreError(Exception):
    """The database isn't configured, or holds an index we must not touch."""


# Columns written for each chunk, in the order used by INSERT below.
_CHUNK_COLUMNS = (
    "source_id, source_title, url, dialect, kind, division, section, paragraph, "
    "heading, start_line, end_line, content, content_hash, embedding"
)
# Columns read back by search(), in the order _row_to_chunk expects.
_SEARCH_COLUMNS = (
    "source_id, source_title, url, dialect, kind, division, section, paragraph, "
    "heading, start_line, end_line, content"
)


def _row_to_chunk(row: Sequence[Any]) -> Chunk:
    """Turn one search() result row (without its score) back into a Chunk."""
    (source_id, source_title, url, dialect, kind, division, section, paragraph,
     heading, start_line, end_line, content) = row  # fmt: skip
    return Chunk(
        text=content,
        source_id=source_id,
        source_title=source_title,
        url=url,
        dialect=dialect,
        kind=kind,
        division=division,
        section=section,
        paragraph=paragraph,
        heading=heading,
        start_line=start_line,
        end_line=end_line,
    )


class PgVectorStore:
    """VectorStore backed by PostgreSQL + pgvector."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Opened lazily on first use, so constructing the store (e.g. at app
        # startup) never fails just because the database isn't up yet.
        self._conn: AsyncConnection[tuple[Any, ...]] | None = None
        # One connection is shared by every request. psycopg serialises
        # queries on a connection internally; this lock additionally makes
        # sure two first requests don't both open a connection.
        self._lock = asyncio.Lock()

    async def _connection(self) -> "AsyncConnection[tuple[Any, ...]]":
        """Open (once) and return the database connection."""
        if self._conn is not None and not self._conn.closed:
            return self._conn
        async with self._lock:
            if self._conn is not None and not self._conn.closed:
                return self._conn
            if self._settings.database_url is None:
                raise StoreError(
                    "COBOLTUTOR_DATABASE_URL is not set; RAG needs a PostgreSQL "
                    "database with the pgvector extension"
                )
            # Imported here so the backend starts (and tests run) even where
            # the driver can't load; only RAG needs it.
            import psycopg
            from pgvector.psycopg import register_vector_async

            # autocommit: each statement commits on its own, and multi-step
            # writes use an explicit `conn.transaction()` block. Without it,
            # every read would leave a transaction open on the shared connection.
            conn = await psycopg.AsyncConnection.connect(
                self._settings.database_url.get_secret_value(),
                autocommit=True,
                # Fail fast when the database is down, instead of hanging a
                # chat request (retrieval then just returns no passages).
                connect_timeout=5,
            )
            # The `vector` type must exist before psycopg can be taught about
            # it, so create the extension first (a no-op if it already exists).
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            # Teach psycopg to send pgvector.Vector values as `vector` columns.
            await register_vector_async(conn)
            self._conn = conn
            return conn

    async def ensure_schema(self, info: IndexInfo) -> None:
        """Create tables and indexes if missing, and record which model built them.

        Refuses if the index was built with a different model or vector size:
        that needs a deliberate rebuild (drop the tables, re-run ingestion),
        never a silent overwrite that would leave incomparable vectors behind.
        """
        conn = await self._connection()
        existing = await self._read_index_info(conn, missing_ok=True)
        if existing is not None and existing != info:
            raise StoreError(
                f"the index was built with {existing.embedding_model} "
                f"({existing.dimensions} dimensions) but ingestion is using "
                f"{info.embedding_model} ({info.dimensions} dimensions). To rebuild, "
                "drop the chunks and index_info tables and run ingestion again."
            )
        async with conn.transaction():
            # schema.sql holds several statements and no parameters, which
            # psycopg allows in a single execute().
            await conn.execute(load_schema_sql(info.dimensions).encode("utf-8"))
            await conn.execute(
                "INSERT INTO index_info (id, embedding_model, dimensions) "
                "VALUES (TRUE, %s, %s) ON CONFLICT (id) DO NOTHING",
                (info.embedding_model, info.dimensions),
            )

    async def _read_index_info(
        self, conn: "AsyncConnection[tuple[Any, ...]]", *, missing_ok: bool
    ) -> IndexInfo | None:
        import psycopg

        try:
            cur = await conn.execute("SELECT embedding_model, dimensions FROM index_info")
        except psycopg.errors.UndefinedTable:
            # Nothing ingested yet: the schema hasn't been created.
            if missing_ok:
                return None
            raise
        row = await cur.fetchone()
        return IndexInfo(row[0], row[1]) if row else None

    async def get_index_info(self) -> IndexInfo | None:
        """Which model built the index, or None if nothing is ingested yet."""
        return await self._read_index_info(await self._connection(), missing_ok=True)

    async def replace_source(self, source_id: str, chunks: Sequence[EmbeddedChunk]) -> None:
        """Delete a source's old chunks and insert the new ones, in one transaction."""
        from pgvector import Vector

        conn = await self._connection()
        rows = [
            (
                ec.chunk.source_id,
                ec.chunk.source_title,
                ec.chunk.url,
                ec.chunk.dialect,
                ec.chunk.kind,
                ec.chunk.division,
                ec.chunk.section,
                ec.chunk.paragraph,
                ec.chunk.heading,
                ec.chunk.start_line,
                ec.chunk.end_line,
                ec.chunk.text,
                ec.chunk.content_hash(),
                Vector(ec.embedding),
            )  # fmt: skip
            for ec in chunks
        ]
        if any(ec.chunk.source_id != source_id for ec in chunks):
            raise StoreError(f"replace_source({source_id!r}) got chunks from another source")
        async with conn.transaction():
            await conn.execute("DELETE FROM chunks WHERE source_id = %s", (source_id,))
            async with conn.cursor() as cur:
                # ON CONFLICT DO NOTHING: identical passages within one source
                # (e.g. a boilerplate paragraph repeated in two files) are
                # stored once instead of violating the UNIQUE constraint.
                await cur.executemany(
                    f"INSERT INTO chunks ({_CHUNK_COLUMNS}) VALUES "
                    "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (source_id, content_hash) DO NOTHING",
                    rows,
                )

    async def search(
        self,
        query_embedding: Sequence[float],
        top_k: int,
        *,
        dialect: str | None = None,
        kinds: Sequence[SourceKind] | None = None,
    ) -> list[RetrievedChunk]:
        """Nearest chunks by cosine similarity, best first.

        ``<=>`` is pgvector's cosine *distance* (0 = same direction), so
        ``1 - distance`` is the similarity we report. ORDER BY the distance
        expression itself (not the score alias) is what lets Postgres use the
        HNSW index. Every value goes in as a query parameter, never by string
        formatting; only fixed SQL fragments are joined.
        """
        from pgvector import Vector

        conn = await self._connection()
        vector = Vector(list(query_embedding))
        where: list[str] = []
        params: list[Any] = [vector]
        if dialect is not None:
            where.append("dialect = %s")
            params.append(dialect)
        if kinds is not None:
            where.append("kind = ANY(%s)")
            params.append(list(kinds))
        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        params.extend([vector, top_k])
        cur = await conn.execute(
            f"SELECT {_SEARCH_COLUMNS}, 1 - (embedding <=> %s) AS score FROM chunks "
            f"{where_sql} ORDER BY embedding <=> %s LIMIT %s",
            params,
        )
        rows = await cur.fetchall()
        return [RetrievedChunk(_row_to_chunk(row[:-1]), float(row[-1])) for row in rows]

    async def close(self) -> None:
        """Close the connection if one is open. Safe to call more than once."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
