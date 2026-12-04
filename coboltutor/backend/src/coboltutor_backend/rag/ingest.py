"""The ``coboltutor-ingest`` command: build or refresh the knowledge-base index.

Run from coboltutor/backend/:

    uv run coboltutor-ingest                     # ingest every approved source
    uv run coboltutor-ingest --source omp-course # just one (repeatable)
    uv run coboltutor-ingest --dry-run           # chunk only: no model, no database

Needs COBOLTUTOR_DATABASE_URL and a reachable embedding server (see config.py),
except with --dry-run, which is meant for checking chunking (FR-10) quickly.
"""

import argparse
import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..config import Settings, get_settings
from . import loaders
from .chunking import chunk_source, estimate_tokens
from .embedder import Embedder, OpenAICompatibleEmbedder
from .models import Chunk, EmbeddedChunk, IndexInfo, SourceDocument
from .store import PgVectorStore, VectorStore

# The knowledge base lives at coboltutor/knowledge-base/, one level up from
# backend/, which is where the command is normally run from.
DEFAULT_KNOWLEDGE_BASE_DIR = Path("../knowledge-base")


@dataclass
class IngestReport:
    """What an ingestion run did, printed at the end."""

    sources_ingested: int = 0
    chunks_written: int = 0
    # Source IDs skipped, each with the reason (e.g. "file missing").
    skipped: list[str] = field(default_factory=list)


async def ingest(
    knowledge_base_dir: Path,
    settings: Settings,
    *,
    only_sources: Sequence[str] | None = None,
    dry_run: bool = False,
    embedder: Embedder | None = None,
    store: VectorStore | None = None,
) -> IngestReport:
    """Load, chunk, embed, and store the approved sources.

    Steps:
    1. Read the manifest (SOURCES.md). If ``only_sources`` is given, keep just
       those; an unknown ID is an error, not a silent no-op.
    2. For each source, read each of its files and chunk it with the strategy
       for its kind. A source whose files are missing is skipped (and
       reported) rather than aborting the whole run.
    3. ``dry_run``: print per-source chunk counts and sizes, then stop, without
       touching the embedding server or the database.
    4. Otherwise embed every chunk and replace the source's rows in the store,
       one source at a time, so a failure keeps the sources already done.
    5. The store is always closed, even after an error.

    ``embedder`` and ``store`` can be passed in (tests use in-memory fakes);
    by default the real ones are built from ``settings``.
    """
    report = IngestReport()

    # --- 1. Manifest ---------------------------------------------------------
    sources = loaders.load_manifest(knowledge_base_dir)
    if only_sources:
        known = {s.source_id for s in sources}
        unknown = sorted(set(only_sources) - known)
        if unknown:
            raise loaders.ManifestError(
                f"unknown source ID(s): {', '.join(unknown)}; known: {', '.join(sorted(known))}"
            )
        sources = [s for s in sources if s.source_id in only_sources]

    # --- 2. Load and chunk -----------------------------------------------------
    chunked: list[tuple[SourceDocument, list[Chunk]]] = []
    for source in sources:
        try:
            parts = loaders.read_source_parts(source)
        except (loaders.ManifestError, OSError) as exc:
            report.skipped.append(f"{source.source_id}: {exc}")
            continue
        chunks: list[Chunk] = []
        # Chunks fall back to the source-level link, which must never show a
        # raw "{path}" placeholder.
        linked = replace(source, url=loaders.citation_url(source))
        for path, text in parts:
            chunks.extend(
                chunk_source(
                    linked,
                    text,
                    settings.embedding_max_input_tokens,
                    # Link each chunk to its own file (and section or lines).
                    file_url=loaders.file_url(source, path),
                )
            )
        if not chunks:
            report.skipped.append(f"{source.source_id}: no text to index")
            continue
        chunked.append((source, chunks))

    # --- 3. Dry run --------------------------------------------------------------
    if dry_run:
        for source, chunks in chunked:
            sizes = [estimate_tokens(c.text) for c in chunks]
            over = sum(1 for n in sizes if n > settings.embedding_max_input_tokens)
            print(
                f"{source.source_id}: {len(chunks)} chunk(s), ~{min(sizes)}-{max(sizes)} "
                f"tokens (avg ~{sum(sizes) // len(sizes)})"
                + (
                    f", {over} over the {settings.embedding_max_input_tokens}-token limit"
                    if over
                    else ""
                )
            )
            report.sources_ingested += 1
            report.chunks_written += len(chunks)
        return report

    # --- 4. Embed and store --------------------------------------------------------
    embedder = embedder or OpenAICompatibleEmbedder(settings)
    store = store or PgVectorStore(settings)
    try:
        await store.ensure_schema(IndexInfo(embedder.model_name, embedder.dimensions))
        for source, chunks in chunked:
            print(f"{source.source_id}: embedding {len(chunks)} chunk(s)...", flush=True)
            vectors = await embedder.embed_documents([c.text for c in chunks])
            embedded = [EmbeddedChunk(c, v) for c, v in zip(chunks, vectors, strict=True)]
            await store.replace_source(source.source_id, embedded)
            report.sources_ingested += 1
            report.chunks_written += len(embedded)
    finally:
        # --- 5. Always release the database connection ---------------------------
        await store.close()
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    """Command-line options for coboltutor-ingest."""
    parser = argparse.ArgumentParser(
        prog="coboltutor-ingest",
        description="Build or refresh the CobolTutor knowledge-base index.",
    )
    parser.add_argument(
        "--knowledge-base",
        type=Path,
        default=DEFAULT_KNOWLEDGE_BASE_DIR,
        help="folder containing SOURCES.md (default: %(default)s)",
    )
    parser.add_argument(
        "--source",
        action="append",
        dest="sources",
        metavar="SOURCE_ID",
        help="ingest only this source ID; repeat for several",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="load and chunk only; don't call the embedding model or the database",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point for the ``coboltutor-ingest`` script (see pyproject.toml)."""
    args = build_arg_parser().parse_args(argv)
    # Show the RAG modules' warnings (e.g. a COBOL paragraph too long for the
    # embedding model) as plain lines on the console.
    logging.basicConfig(level=logging.WARNING, format="warning: %(message)s")
    try:
        report = asyncio.run(
            ingest(
                args.knowledge_base,
                get_settings(),
                only_sources=args.sources,
                dry_run=args.dry_run,
            )
        )
    except loaders.ManifestError as exc:
        # A bad manifest is a user error: print what's wrong, not a traceback.
        raise SystemExit(f"coboltutor-ingest: {exc}") from None
    print(
        f"Ingested {report.sources_ingested} source(s), "
        f"wrote {report.chunks_written} chunk(s), skipped {len(report.skipped)}."
    )
    for reason in report.skipped:
        print(f"  skipped: {reason}")
