"""Embedding: turning text into vectors.

An embedding model maps a piece of text to a fixed-length list of numbers (a
vector) such that texts with similar meaning get vectors that point in similar
directions. We embed every chunk once at ingestion time, then embed each
question at retrieval time and look for the chunks whose vectors are closest.

The embedding server speaks the OpenAI-compatible ``POST /v1/embeddings`` API,
which both Ollama (local) and vLLM (HPC cluster) provide, so we reuse the
``openai`` client the chat code already uses. No requests go to OpenAI itself.
"""

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from openai import AsyncOpenAI

from ..config import Settings


@runtime_checkable
class Embedder(Protocol):
    """What the rest of the RAG code needs from an embedding model.

    A Protocol (structural interface) so tests can pass in a fake with the same
    methods, exactly like ``llm.LLMClient``.
    """

    @property
    def model_name(self) -> str:
        """The embedding model's name, recorded in the index (see IndexInfo)."""
        ...

    @property
    def dimensions(self) -> int:
        """Length of every vector this model returns."""
        ...

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed passages for storage. Returns one vector per text, in order."""
        ...

    async def embed_query(self, text: str) -> list[float]:
        """Embed a search query.

        Separate from embed_documents because some embedding models expect
        queries and passages to be formatted differently (for example, an
        instruction prefix on queries). granite-embedding-english-r2 doesn't,
        but keeping the split means switching models only touches this class.
        """
        ...


class EmbeddingError(Exception):
    """The embedding server returned something unusable (wrong count or size)."""


class OpenAICompatibleEmbedder:
    """Embedder backed by an OpenAI-compatible /v1/embeddings server."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        # Same client as llm.py, pointed at the embedding server instead.
        # Ollama ignores the API key, but the SDK refuses to start without one,
        # so a placeholder is used when none is configured. A real key (for a
        # vLLM server started with --api-key) only ever comes from the
        # environment, and get_secret_value() is called only here.
        api_key = (
            settings.embedding_api_key.get_secret_value()
            if settings.embedding_api_key is not None
            else "not-needed"
        )
        self._client = AsyncOpenAI(
            base_url=settings.embedding_base_url,
            api_key=api_key,
            timeout=settings.llm_timeout_seconds,
            # Embedding requests are idempotent (same input, same output), so
            # unlike streamed chat they are safe to retry on a network blip.
            max_retries=2,
        )

    @property
    def model_name(self) -> str:
        return self._settings.embedding_model

    @property
    def dimensions(self) -> int:
        return self._settings.embedding_dimensions

    async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Embed ``texts`` in batches; returns one vector per text, in input order."""
        vectors: list[list[float]] = []
        batch_size = max(self._settings.embedding_batch_size, 1)
        for offset in range(0, len(texts), batch_size):
            batch = list(texts[offset : offset + batch_size])
            response = await self._client.embeddings.create(
                model=self.model_name,
                input=batch,
                # Ask for plain JSON floats. Without this the SDK requests
                # base64, which not every OpenAI-compatible server supports.
                encoding_format="float",
            )
            if len(response.data) != len(batch):
                raise EmbeddingError(
                    f"embedding server returned {len(response.data)} vectors "
                    f"for {len(batch)} inputs"
                )
            # Each result carries the index of its input; servers may return
            # them in any order, so sort rather than trust the list order.
            for item in sorted(response.data, key=lambda d: d.index):
                vector = [float(x) for x in item.embedding]
                if len(vector) != self.dimensions:
                    # A wrong size means the configured model or
                    # COBOLTUTOR_EMBEDDING_DIMENSIONS is wrong. Storing it would
                    # fail later anyway, so fail loudly now with the fix.
                    raise EmbeddingError(
                        f"model {self.model_name!r} returned {len(vector)}-dimensional "
                        f"vectors, but COBOLTUTOR_EMBEDDING_DIMENSIONS is {self.dimensions}"
                    )
                vectors.append(vector)
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """A single-item embed_documents call (granite-embedding needs no query prefix)."""
        return (await self.embed_documents([text]))[0]
