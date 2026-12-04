"""Retrieval: from a learner's question to the most relevant chunks.

This is the piece /api/chat (and later the agent orchestrator's `retrieve`
stage) will call. It ties the embedder and the store together and guards
against searching an index built with a different embedding model.
"""

import re

from ..config import Settings
from .embedder import Embedder
from .models import RetrievedChunk
from .store import VectorStore


class IndexMismatchError(Exception):
    """The index was built with a different embedding model or vector size.

    Searching anyway would compare incompatible vectors and silently return
    irrelevant passages, so we refuse and say how to fix it (re-run ingestion
    with the current model, or point the embedder at the original one).
    """


class IndexNotBuiltError(Exception):
    """Nothing has been ingested yet (no index_info row)."""


# COBOL constructs worth searching the documentation for when the question
# itself is vague ("explain this"). Matching these in the learner's code turns
# "what does this do?" into "what does this do? COMPUTE REDEFINES COMP-3 ...",
# which an embedding can actually match against documentation. Ordinary verbs
# (MOVE, DISPLAY) are left out on purpose: almost every program has them, so
# they'd pull in the same generic passages for every question.
_NOTABLE_CONSTRUCTS = [
    "COMP-3", "COMP-1", "COMP-2", "COMP-5", "COMP", "BINARY", "PACKED-DECIMAL",
    "REDEFINES", "OCCURS", "DEPENDING ON", "INDEXED BY", "VALUE", "88",
    "EVALUATE", "PERFORM VARYING", "PERFORM UNTIL", "PERFORM THRU", "GO TO",
    "COMPUTE", "ROUNDED", "ON SIZE ERROR", "STRING", "UNSTRING", "INSPECT",
    "SEARCH ALL", "SEARCH", "SET", "INITIALIZE", "CALL", "LINKAGE SECTION",
    "USING", "COPY", "EXEC SQL", "EXEC CICS", "FD", "SELECT", "OPEN", "READ",
    "WRITE", "REWRITE", "CLOSE", "AT END", "INVALID KEY", "FILE STATUS",
    "SORT", "MERGE", "RELEASE", "RETURN", "FUNCTION", "SIGN", "JUSTIFIED",
    "SYNCHRONIZED", "LOCAL-STORAGE", "INTRINSIC",
]  # fmt: skip
# Questions at most this many words long are treated as vague, so the code's
# constructs are added to the search text. A detailed question ("what does
# COMP-3 do to storage size?") already says what to look for.
_SHORT_QUESTION_WORDS = 12


def _code_constructs(code: str) -> list[str]:
    """Notable COBOL constructs that appear in ``code``, in the order listed above."""
    # Drop comment lines (fixed-format '*' in column 7, free-format '*>'),
    # and compare upper-cased with whitespace squeezed.
    kept = []
    for line in code.splitlines():
        if len(line) > 6 and line[6] in "*/":
            continue
        kept.append(line.split("*>", 1)[0])
    text = " " + re.sub(r"\s+", " ", " ".join(kept).upper()) + " "
    found = []
    for construct in _NOTABLE_CONSTRUCTS:
        # Word boundaries that understand hyphens: "COMP" must not match "COMP-3"
        # or "COMPUTE".
        if re.search(rf"(?<![A-Z0-9-]){re.escape(construct)}(?![A-Z0-9-])", text):
            found.append(construct)
    return found


def build_search_query(question: str, code: str | None, max_chars: int) -> str:
    """Decide what text to embed for the search.

    The question alone, when it is specific. Short questions ("explain this",
    "what does line 40 do?") carry little meaning without the code, so for
    those we append the notable COBOL constructs the code uses, rather than
    the raw code: raw code is mostly data names, which match nothing in the
    documentation. The result is trimmed to ``max_chars``.

    Worth measuring both ways against the evaluation set (FR-11).
    """
    query = question.strip()
    if code and len(query.split()) <= _SHORT_QUESTION_WORDS:
        constructs = _code_constructs(code)
        if constructs:
            query = f"{query}\nCOBOL constructs used: {', '.join(constructs)}"
    return query[:max_chars]


class Retriever:
    """Embeds a question and returns the closest chunks from the store."""

    def __init__(self, embedder: Embedder, store: VectorStore, settings: Settings) -> None:
        self._embedder = embedder
        self._store = store
        self._settings = settings
        # check_index runs once per process: the index doesn't change under a
        # running backend except by re-ingestion with the same model.
        self._index_checked = False

    async def check_index(self) -> None:
        """Make sure the stored index matches the configured embedder.

        Raises IndexNotBuiltError if nothing was ingested, IndexMismatchError
        if the index was built with another model or vector size. Remembers
        success, so calling it before every question costs nothing after the
        first time.
        """
        if self._index_checked:
            return
        info = await self._store.get_index_info()
        if info is None:
            raise IndexNotBuiltError(
                "the knowledge-base index is empty; run `coboltutor-ingest` to build it"
            )
        if (
            info.embedding_model != self._embedder.model_name
            or info.dimensions != self._embedder.dimensions
        ):
            raise IndexMismatchError(
                f"the index was built with {info.embedding_model} ({info.dimensions} "
                f"dimensions), but the backend is configured for "
                f"{self._embedder.model_name} ({self._embedder.dimensions} dimensions). "
                "Re-run ingestion with the current model, or point "
                "COBOLTUTOR_EMBEDDING_MODEL back at the original one."
            )
        self._index_checked = True

    async def retrieve(self, question: str, code: str | None = None) -> list[RetrievedChunk]:
        """Return up to ``settings.rag_top_k`` relevant chunks, best first."""
        await self.check_index()
        # The query has to fit the embedding model too (same ~3 chars/token
        # estimate the chunker uses).
        max_chars = self._settings.embedding_max_input_tokens * 3
        query = build_search_query(question, code, max_chars)
        if not query:
            return []
        vector = await self._embedder.embed_query(query)
        results = await self._store.search(vector, self._settings.rag_top_k)
        # Drop weak matches, so an off-topic question ("hi!") doesn't get
        # irrelevant "sources" attached to its answer.
        return [r for r in results if r.score >= self._settings.rag_min_score]
