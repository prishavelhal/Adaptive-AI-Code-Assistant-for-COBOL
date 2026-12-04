"""Chunking: splitting sources into passages small enough to embed and cite.

Good chunks are the biggest lever on retrieval quality: a chunk should be one
self-contained idea, small enough that its embedding means one thing, and big
enough to make sense on its own when shown to the model.

FR-10 sets the rules for COBOL: split by division, section, and paragraph, tag
every chunk with its source and dialect, and never split a COBOL paragraph.
"""

import logging
import re
from dataclasses import dataclass

from ..agents.analyzer import analyze
from ..schemas import CodeContext
from .models import Chunk, SourceDocument

logger = logging.getLogger("coboltutor.rag")

# Characters per token used by estimate_tokens. English prose averages about 4
# characters per token; COBOL is denser (short keywords, hyphenated names,
# punctuation), so 3 errs on the high side, which is the safe direction.
_CHARS_PER_TOKEN = 3


def estimate_tokens(text: str) -> int:
    """Rough token count, used to keep chunks within the embedding model's limit.

    A cheap approximation (characters / 3, rounded up) rather than the model's
    real tokenizer: it needs no extra dependency and overestimates slightly,
    which is what we want, since text past ``embedding_max_input_tokens`` is
    silently ignored by the model.
    """
    return -(-len(text) // _CHARS_PER_TOKEN)  # ceiling division


# =============================================================================
# COBOL
# =============================================================================


@dataclass(frozen=True)
class _Boundary:
    """A line where a new COBOL chunk starts, and what that line opens."""

    line: int  # 1-based line number in the source
    kind: str  # "division", "section", or "paragraph"
    name: str


def _cobol_boundaries(text: str) -> list[_Boundary]:
    """Find every division, section, and paragraph header, in line order.

    Reuses the Analyzer agent's scanner (agents/analyzer.py), which already
    understands fixed and free format, comment lines, and Area A, so there is
    only one COBOL parser in the project to fix when it gets something wrong.
    """
    analysis = analyze(
        CodeContext(
            file_name="(knowledge base)",
            language_id="cobol",
            code=text,
            start_line=1,
            end_line=max(len(text.splitlines()), 1),
        )
    )
    found = (
        [_Boundary(d.line, "division", d.name) for d in analysis.divisions]
        + [_Boundary(s.line, "section", s.name) for s in analysis.sections]
        + [_Boundary(p.line, "paragraph", p.name) for p in analysis.paragraphs]
        # Top-level data records (01 and 77 levels) are boundaries too, so a
        # WORKING-STORAGE SECTION too long for one chunk can be split between
        # records instead of in the middle of one. Records that fit together
        # are merged back into one chunk by chunk_cobol.
        + [
            _Boundary(d.line, "record", d.name)
            for d in analysis.data_items
            if d.level in ("01", "77")
        ]
    )
    return sorted(found, key=lambda b: b.line)


def chunk_cobol(
    source: SourceDocument, text: str, max_tokens: int, file_url: str | None = None
) -> list[Chunk]:
    """Split COBOL source code along its structure (FR-10).

    ``file_url`` is a link to this exact file (see loaders.file_url). When
    given, each chunk links to its own lines with a GitHub-style "#L12-L30"
    fragment, so a citation opens on the right paragraph; otherwise every
    chunk links to the source's URL.

    How it works:
    1. Find every division / section / paragraph header (via the Analyzer).
    2. Walk them in order, tracking the current division and section. Each
       header starts a new "unit" that runs until the next header.
    3. Outside the PROCEDURE DIVISION, units belonging to the same division are
       merged while they fit in ``max_tokens``, so a short IDENTIFICATION
       DIVISION becomes one chunk and a long DATA DIVISION is split between
       sections or 01/77-level records (never inside a record).
    4. In the PROCEDURE DIVISION every paragraph is its own chunk, labelled
       with its section and paragraph name. A paragraph is never split, even
       if it is longer than ``max_tokens`` (FR-10). The model then embeds only
       its beginning, but the full text is stored and shown to the chat model.
       We log a warning so such paragraphs can be reviewed.

    Lines before the first header (e.g. comment banners) join the first chunk.
    Copybooks (COPY statements) are not inlined; a copybook can be listed in
    SOURCES.md as its own cobol source and is then chunked on its own.
    """
    lines = text.splitlines()
    if not any(line.strip() for line in lines):
        return []
    boundaries = _cobol_boundaries(text)

    # A unit is (start_line, end_line, division, section, paragraph), 1-based.
    units: list[tuple[int, int, str | None, str | None, str | None]] = []
    division: str | None = None
    section: str | None = None
    starts = [b.line for b in boundaries]
    for i, b in enumerate(boundaries):
        if b.kind == "division":
            division, section = b.name, None
        elif b.kind == "section":
            section = b.name
        # The unit runs to the line before the next header, or the end of file.
        end = (starts[i + 1] - 1) if i + 1 < len(starts) else len(lines)
        start = 1 if i == 0 else b.line  # leading banner joins the first unit
        paragraph = b.name if b.kind == "paragraph" else None
        units.append((start, end, division, section, paragraph))

    if not units:
        # No recognisable structure (e.g. a fragment): one chunk for the file.
        units.append((1, len(lines), None, None, None))

    def make_chunk(
        start: int, end: int, div: str | None, sec: str | None, para: str | None
    ) -> Chunk | None:
        body = "\n".join(lines[start - 1 : end]).strip("\n")
        if not body.strip():
            return None
        return Chunk(
            text=body,
            source_id=source.source_id,
            source_title=source.title,
            url=f"{file_url}#L{start}-L{end}" if file_url else source.url,
            dialect=source.dialect,
            kind="cobol",
            division=div,
            section=sec,
            paragraph=para,
            start_line=start,
            end_line=end,
        )

    def is_header_only(start: int, end: int, headers: int) -> bool:
        """True if lines start..end hold no program text beyond their headers.

        ``headers`` is how many units (each opened by one header line) the
        range covers. Comment lines (fixed-format '*' or '/' in column 7) and
        blank lines don't count, so "DATA DIVISION." + "WORKING-STORAGE
        SECTION." + a comment box is header-only: on its own it would be a
        chunk with nothing to retrieve.
        """
        code_lines = [
            ln
            for ln in lines[start - 1 : end]
            if ln.strip() and not (len(ln) > 6 and ln[6] in "*/")
        ]
        return len(code_lines) <= headers

    # First lines of 01/77 record units (see is_header_only's callers).
    record_starts = {b.line for b in boundaries if b.kind == "record"}

    chunks: list[Chunk] = []
    # Pending merge of non-procedure units: [start, end, division, section].
    pending: list[tuple[int, int, str | None, str | None]] = []

    def flush() -> None:
        if not pending:
            return
        start, end = pending[0][0], pending[-1][1]
        div = pending[0][2]
        # Name the section only if the merged chunk covers exactly one.
        sections = {p[3] for p in pending if p[3]}
        sec = sections.pop() if len(sections) == 1 else None
        if (c := make_chunk(start, end, div, sec, None)) is not None:
            chunks.append(c)
        pending.clear()

    # Start line of PROCEDURE DIVISION text that isn't in a paragraph (the
    # division header, a SECTION header, comment banners) waiting to be glued
    # onto the next paragraph, so it is kept as context instead of becoming a
    # chunk that has no code in it.
    carry_start: int | None = None
    carry_headers = 0  # how many header-opened units the carry holds

    for start, end, div, sec, para in units:
        if div == "PROCEDURE" or para is not None:
            flush()
            if carry_start is not None:
                start, carry_start = carry_start, None
            if para is None:
                carry_start = start
                carry_headers += 1
                continue
            carry_headers = 0
            c = make_chunk(start, end, div, sec, para)
            if c is None:
                continue
            if estimate_tokens(c.text) > max_tokens:
                logger.warning(
                    "%s: paragraph %s (lines %d-%d) is longer than the embedding limit; "
                    "it is kept whole (FR-10) but only its beginning is embedded",
                    source.source_id,
                    para,
                    start,
                    end,
                )
            chunks.append(c)
            continue
        # Non-procedure unit: merge with the pending ones from the same
        # division while the result still fits in max_tokens.
        # A pending run that is only a header ("DATA DIVISION.") always takes
        # the next unit of its division, even past the limit, so it never
        # becomes a chunk of its own.
        if pending:
            same_division = pending[0][2] == div
            merged = "\n".join(lines[pending[0][0] - 1 : end])
            too_big = estimate_tokens(merged) > max_tokens
            # Record units open with a data line, not a header, so only
            # division/section units count as headers here.
            headers = sum(1 for p in pending if p[0] not in record_starts)
            header_only = is_header_only(pending[0][0], pending[-1][1], headers)
            if not same_division or (too_big and not header_only):
                flush()
        pending.append((start, end, div, sec))
    flush()
    # PROCEDURE DIVISION text with no paragraph after it (a program with no
    # paragraphs at all, or trailing comments) is still kept.
    if carry_start is not None and not is_header_only(carry_start, len(lines), carry_headers):
        if c := make_chunk(carry_start, len(lines), "PROCEDURE", None, None):
            chunks.append(c)
    return chunks


# =============================================================================
# Prose (Markdown / plain text)
# =============================================================================

# A Markdown ATX heading: 1-6 '#' characters, a space, then the title.
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
# A fenced code block opens/closes with ``` or ~~~ (3 or more).
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


@dataclass
class _Section:
    """Text under one heading, with the heading path that leads to it."""

    heading: str  # e.g. "Data division > PICTURE clause"
    start_line: int
    lines: list[str]
    anchor: str = ""  # the heading's link fragment, e.g. "picture-clause"


# Inline Markdown that GitHub renders away before building a heading's anchor.
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")  # [text](url) -> text
_HTML_TAG = re.compile(r"<[^>]+>")
# Characters GitHub drops from anchors: anything but letters, digits, '_',
# '-', and spaces (Python's \w is Unicode-aware, like GitHub's rule).
_ANCHOR_DROP = re.compile(r"[^\w\- ]")


def heading_anchor(title: str) -> str:
    """The anchor GitHub gives a Markdown heading (without duplicate suffixes).

    GitHub's rule ("github-slugger"): take the heading's rendered text,
    lower-case it, delete punctuation except '-' and '_', and turn each space
    into '-'. "PERFORM VARYING" -> "perform-varying",
    "What is COMP-3?" -> "what-is-comp-3".
    """
    text = _HTML_TAG.sub("", _MD_LINK.sub(r"\1", title))
    return _ANCHOR_DROP.sub("", text.strip().lower()).replace(" ", "-")


def _split_by_heading(text: str) -> list[_Section]:
    """Group lines under their nearest heading, tracking the heading path.

    Headings inside fenced code blocks are ignored (a '#' there is code, e.g. a
    shell comment, not a heading). Each section also records its heading's
    anchor; repeated headings get "-1", "-2", ... suffixes in document order,
    exactly as GitHub numbers them, so the links land on the right one.
    """
    sections: list[_Section] = []
    path: list[tuple[int, str]] = []  # (level, title) for each open heading
    current = _Section(heading="", start_line=1, lines=[])
    seen_anchors: dict[str, int] = {}
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
        m = None if in_fence else _HEADING.match(line)
        if m:
            sections.append(current)
            level, title = len(m.group(1)), m.group(2).strip()
            # Close headings at this level or deeper, then open this one.
            path = [(lv, t) for lv, t in path if lv < level] + [(level, title)]
            base = heading_anchor(title)
            count = seen_anchors.get(base, 0)
            seen_anchors[base] = count + 1
            anchor = base if count == 0 else f"{base}-{count}"
            current = _Section(" > ".join(t for _, t in path), number, [line], anchor)
        else:
            current.lines.append(line)
    sections.append(current)
    # Drop sections that are only whitespace (e.g. nothing before the first heading).
    return [s for s in sections if any(ln.strip() for ln in s.lines)]


def _paragraph_blocks(lines: list[str], first_line: int) -> list[tuple[int, int, str]]:
    """Split a section into blocks at blank lines, never inside a code fence.

    Returns (start_line, end_line, text) per block. Keeping a fenced code block
    whole means a code example always stays next to the text explaining it.
    """
    blocks: list[tuple[int, int, str]] = []
    buf: list[str] = []
    start = first_line
    in_fence = False
    for offset, line in enumerate(lines):
        number = first_line + offset
        if _FENCE.match(line):
            in_fence = not in_fence
        if not line.strip() and not in_fence:
            if buf:
                blocks.append((start, number - 1, "\n".join(buf)))
                buf = []
            start = number + 1
            continue
        if not buf:
            start = number
        buf.append(line)
    if buf:
        blocks.append((start, first_line + len(lines) - 1, "\n".join(buf)))
    return blocks


def chunk_prose(
    source: SourceDocument, text: str, max_tokens: int, file_url: str | None = None
) -> list[Chunk]:
    """Split documentation (IBM docs, the Open Mainframe Project course) by heading.

    ``file_url`` is a link to this exact file (see loaders.file_url). When
    given, each chunk links to its heading's anchor ("...#perform-varying"),
    so a citation opens on the right section; otherwise every chunk links to
    the source's URL.

    How it works:
    - One chunk per section under a Markdown heading, with the heading path
      recorded (e.g. "Data division > PICTURE clause") so a chunk makes sense
      on its own. The path is also prefixed to the chunk text, so the
      embedding "knows" the topic even when the section body never names it.
    - Sections longer than ``max_tokens`` are split at blank-line paragraph
      boundaries, repeating the last paragraph of one piece at the start of
      the next (overlap) so a thought cut at the boundary still appears whole.
    - Fenced code blocks are never split, so examples stay with their text. A
      single block bigger than ``max_tokens`` becomes its own oversized chunk
      (only its beginning gets embedded, but the whole text is stored).
    Plain text with no headings is treated as one section.
    """

    def make(sec: _Section, start: int, end: int, body: str) -> Chunk:
        heading = sec.heading
        prefix = f"{heading}\n\n" if heading and not body.lstrip().startswith("#") else ""
        if file_url:
            url = f"{file_url}#{sec.anchor}" if sec.anchor else file_url
        else:
            url = source.url
        return Chunk(
            text=f"{prefix}{body}".strip(),
            source_id=source.source_id,
            source_title=source.title,
            url=url,
            dialect=source.dialect,
            kind="prose",
            heading=heading or None,
            start_line=start,
            end_line=end,
        )

    chunks: list[Chunk] = []
    for sec in _split_by_heading(text):
        body = "\n".join(sec.lines).strip()
        end_line = sec.start_line + len(sec.lines) - 1
        # Budget for the body, leaving room for the heading prefix.
        budget = max(max_tokens - estimate_tokens(sec.heading) - 2, 1)
        if estimate_tokens(body) <= budget:
            chunks.append(make(sec, sec.start_line, end_line, body))
            continue

        # Too long: pack paragraph blocks into pieces that fit the budget.
        blocks = _paragraph_blocks(sec.lines, sec.start_line)
        piece: list[tuple[int, int, str]] = []
        for block in blocks:
            candidate = "\n\n".join(b[2] for b in [*piece, block])
            if piece and estimate_tokens(candidate) > budget:
                chunks.append(
                    make(sec, piece[0][0], piece[-1][1], "\n\n".join(b[2] for b in piece))
                )
                # Overlap: carry the last block over if it leaves room for the new one.
                last = piece[-1]
                overlap_fits = estimate_tokens(f"{last[2]}\n\n{block[2]}") <= budget
                piece = [last] if overlap_fits else []
            piece.append(block)
        if piece:
            chunks.append(make(sec, piece[0][0], piece[-1][1], "\n\n".join(b[2] for b in piece)))
    return chunks


def chunk_source(
    source: SourceDocument, text: str, max_tokens: int, file_url: str | None = None
) -> list[Chunk]:
    """Chunk one file of a source with the strategy for its kind.

    ``file_url``: link to this exact file, if known (see loaders.file_url).
    """
    if source.kind == "cobol":
        return chunk_cobol(source, text, max_tokens, file_url)
    return chunk_prose(source, text, max_tokens, file_url)
