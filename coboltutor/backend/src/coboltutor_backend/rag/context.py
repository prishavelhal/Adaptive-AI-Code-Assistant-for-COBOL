"""Turning retrieved chunks into prompt text and citations.

Two outputs per request:
- text added to the prompt: the passages, each labelled [S1], [S2], ... and
  wrapped in the instructions from prompts/retrieved_context.md
- a ``sources`` payload sent to the extension so it can show what the answer
  was based on, with links (FR-3)

The labels are the link between the two: the model cites [S2], and the
extension looks up S2 in the sources payload.
"""

from collections.abc import Sequence
from importlib.resources import files
from typing import Any

from .models import RetrievedChunk

# Prompt wording lives in its own file, not in code (AGENTS.md). The template
# contains a {passages} placeholder that render_context fills in.
_PROMPT_FILE = "retrieved_context.md"
PASSAGES_PLACEHOLDER = "{passages}"


def load_context_prompt() -> str:
    """Return the instruction template from prompts/retrieved_context.md."""
    return files(__package__).joinpath("prompts", _PROMPT_FILE).read_text(encoding="utf-8")


def _label(index: int) -> str:
    """Citation label for the passage at 0-based ``index``: S1, S2, ..."""
    return f"S{index + 1}"


def _fence_for(text: str) -> str:
    """A Markdown fence longer than any run of backticks inside ``text``.

    Documentation passages often contain their own ``` code blocks; a longer
    outer fence keeps them from closing ours early.
    """
    longest = current = 0
    for ch in text:
        current = current + 1 if ch == "`" else 0
        longest = max(longest, current)
    return "`" * max(3, longest + 1)


def _format_passage(index: int, rc: RetrievedChunk) -> str:
    """One passage: label, title, location, then the text in a fenced block."""
    chunk = rc.chunk
    header = f"[{_label(index)}] {chunk.source_title}"
    if chunk.location:
        header += f" - {chunk.location}"
    if chunk.kind == "cobol" and chunk.start_line is not None:
        header += f" (lines {chunk.start_line}-{chunk.end_line})"
    fence = _fence_for(chunk.text)
    # ```cobol for program code, plain ``` for documentation (which is
    # Markdown and may mix prose with examples).
    info = "cobol" if chunk.kind == "cobol" else ""
    return f"{header}\n{fence}{info}\n{chunk.text}\n{fence}"


def fit_chunks(chunks: Sequence[RetrievedChunk], max_chars: int) -> list[RetrievedChunk]:
    """The leading chunks whose formatted passages fit in ``max_chars``.

    Chunks are taken in rank order and the first one that doesn't fit stops
    the list: never cut a chunk in half (half a passage is worse than none),
    and never skip ahead to a smaller, lower-ranked one, which would make the
    labels jump around between similar questions. Call this once and pass the
    result to both render_context and sources_event_payload, so the labels the
    model cites are exactly the labels the extension can look up.
    """
    kept: list[RetrievedChunk] = []
    used = 0
    for i, rc in enumerate(chunks):
        size = len(_format_passage(i, rc)) + 2  # +2 for the blank line between passages
        if used + size > max_chars:
            break
        kept.append(rc)
        used += size
    return kept


def render_context(chunks: Sequence[RetrievedChunk], max_chars: int) -> str:
    """Build the retrieved-passages block that goes into the prompt.

    - chunks are labelled S1, S2, ... in rank order
    - each is formatted as: label, title, location (division/paragraph or
      heading), then the text in a fenced block (```cobol for COBOL sources)
    - chunks stop being added once ``max_chars`` would be exceeded (see
      fit_chunks); ``max_chars`` budgets the passages, not the instructions
    - the result replaces PASSAGES_PLACEHOLDER in prompts/retrieved_context.md
    - returns "" when no chunk fits, so the prompt is unchanged
    """
    kept = fit_chunks(chunks, max_chars)
    if not kept:
        return ""
    passages = "\n\n".join(_format_passage(i, rc) for i, rc in enumerate(kept))
    return load_context_prompt().replace(PASSAGES_PLACEHOLDER, passages).strip()


def sources_event_payload(chunks: Sequence[RetrievedChunk]) -> dict[str, Any]:
    """Build the data for the ``sources`` SSE event.

    Shape (mirrored by the `sources` event type in extension/shared/protocol.ts):
        {"sources": [{"label": "S1", "source_id": ..., "title": ...,
                      "url": ..., "location": ..., "score": ...}, ...]}

    The event must be sent before ``done``: the extension stops reading the
    stream at ``done``, so anything after it is lost.

    Pass the same list given to render_context, i.e. the output of
    fit_chunks, so the labels match and only passages the model actually saw
    are listed.
    """
    return {
        "sources": [
            {
                "label": _label(i),
                "source_id": rc.chunk.source_id,
                "title": rc.chunk.source_title,
                "url": rc.chunk.url,
                "location": rc.chunk.location,
                # Rounded: four decimals is plenty for display and debugging.
                "score": round(rc.score, 4),
            }
            for i, rc in enumerate(chunks)
        ]
    }
