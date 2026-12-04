"""Loading sources: the approved-source manifest and the files it points to.

``knowledge-base/SOURCES.md`` is the single list of what may be ingested. A
source that isn't in it, or has no recorded license/permission, is never
loaded. That enforces requirement C-2 and the AGENTS.md rule ("only index
public or partner-approved COBOL documentation") in code, not just by habit.
"""

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import cast
from urllib.parse import quote

from .models import SourceDocument, SourceKind


class ManifestError(Exception):
    """SOURCES.md is malformed, or a listed source is missing or unapproved."""


# Heading that introduces the table we read. Anything else in SOURCES.md (the
# column documentation, the candidates list) is ignored.
_APPROVED_HEADING = re.compile(r"^#{1,6}\s+Approved sources\s*$", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^#{1,6}\s+")
# The columns we expect, in order, matched case-insensitively.
_COLUMNS = ["id", "title", "kind", "dialect", "path", "url", "license / permission", "approved by"]
_VALID_KINDS: set[str] = {"cobol", "prose"}
# Source IDs appear in citations and database rows: keep them simple.
_SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")

# File types we can read, by extension. Folders are read recursively.
COBOL_EXTENSIONS = {".cbl", ".cob", ".cpy", ".cobol"}
PROSE_EXTENSIONS = {".md", ".markdown", ".txt", ".rst", ".html", ".htm"}


def _split_row(line: str) -> list[str]:
    """Split a Markdown table row into trimmed cells.

    "| a | b |" -> ["a", "b"]. Backticks around a cell (e.g. `path/x.md`) are
    removed, since they are only formatting.
    """
    cells = line.strip().strip("|").split("|")
    return [c.strip().strip("`").strip() for c in cells]


def parse_manifest(markdown: str, knowledge_base_dir: Path) -> list[SourceDocument]:
    """Parse the "Approved sources" table in SOURCES.md into SourceDocuments.

    - Finds the Markdown table under the "Approved sources" heading; its
      columns are documented in SOURCES.md itself.
    - One SourceDocument per row; paths are relative to ``knowledge_base_dir``.
    - Raises ManifestError for: a missing heading or table header, duplicate
      source IDs, an empty license or approval column, an unknown kind, or a
      path that escapes ``knowledge_base_dir`` (e.g. "../../etc/passwd").
    An empty table is valid and gives an empty list.
    """
    lines = markdown.splitlines()

    # 1. Find the heading, then the table lines under it (until the next heading).
    try:
        start = next(i for i, ln in enumerate(lines) if _APPROVED_HEADING.match(ln.strip()))
    except StopIteration:
        raise ManifestError("SOURCES.md has no 'Approved sources' heading") from None
    table: list[str] = []
    for ln in lines[start + 1 :]:
        if _ANY_HEADING.match(ln.strip()):
            break
        if ln.strip().startswith("|"):
            table.append(ln)

    if not table:
        raise ManifestError("SOURCES.md: no table under 'Approved sources'")

    # 2. Check the header row so a reordered table can't put a URL in the
    #    license column without anyone noticing.
    header = [c.lower() for c in _split_row(table[0])]
    if header != _COLUMNS:
        raise ManifestError(
            f"SOURCES.md: approved-sources columns are {header}, expected {_COLUMNS}"
        )

    # 3. Parse each data row (skip the |---|---| separator).
    base = knowledge_base_dir.resolve()
    sources: list[SourceDocument] = []
    seen: set[str] = set()
    for row in table[1:]:
        cells = _split_row(row)
        if all(set(c) <= set("-: ") for c in cells):
            continue  # the separator row
        if len(cells) != len(_COLUMNS):
            raise ManifestError(f"SOURCES.md: row has {len(cells)} cells, expected 8: {row!r}")
        source_id, title, kind, dialect, rel_path, url, license_, approved_by = cells

        if not _SOURCE_ID.match(source_id):
            raise ManifestError(
                f"SOURCES.md: source ID {source_id!r} must be lowercase letters, digits, hyphens"
            )
        if source_id in seen:
            raise ManifestError(f"SOURCES.md: duplicate source ID {source_id!r}")
        seen.add(source_id)
        if not license_:
            raise ManifestError(f"SOURCES.md: {source_id} has no license / permission (C-2)")
        if not approved_by:
            raise ManifestError(f"SOURCES.md: {source_id} has no 'Approved by' entry (C-2)")
        if kind not in _VALID_KINDS:
            raise ManifestError(f"SOURCES.md: {source_id} has unknown kind {kind!r}")
        if not title or not dialect or not rel_path or not url:
            raise ManifestError(f"SOURCES.md: {source_id} has an empty required column")

        # Resolve the path and make sure it stays inside the knowledge base, so
        # a manifest row can never make ingestion read arbitrary files.
        path = (base / rel_path).resolve()
        if not path.is_relative_to(base):
            raise ManifestError(f"SOURCES.md: {source_id} path {rel_path!r} leaves knowledge-base/")

        sources.append(
            SourceDocument(
                source_id=source_id,
                title=title,
                url=url,
                license=license_,
                dialect=dialect,
                kind=cast(SourceKind, kind),
                path=path,
            )
        )
    return sources


def load_manifest(knowledge_base_dir: Path) -> list[SourceDocument]:
    """Read ``knowledge_base_dir / "SOURCES.md"`` and parse it."""
    manifest = knowledge_base_dir / "SOURCES.md"
    try:
        markdown = manifest.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ManifestError(f"{manifest} not found") from None
    return parse_manifest(markdown, knowledge_base_dir)


# --- Reading source files ------------------------------------------------------


class _HTMLToText(HTMLParser):
    """Minimal HTML -> Markdown-ish text converter (standard library only).

    Keeps headings as '#' lines (so chunk_prose can split on them), keeps
    <pre> blocks verbatim inside ``` fences, puts block elements on their own
    lines, and drops <script>/<style>/<nav> content entirely.
    """

    _BLOCK = {"p", "div", "li", "tr", "br", "section", "article", "table", "ul", "ol", "dd", "dt"}
    _SKIP = {"script", "style", "nav", "header", "footer", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._out: list[str] = []
        self._skip_depth = 0
        self._pre_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "pre":
            self._pre_depth += 1
            self._out.append("\n\n```\n")
        elif tag in self._BLOCK:
            self._out.append("\n\n" if tag == "p" else "\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self._skip_depth = max(self._skip_depth - 1, 0)
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._out.append("\n\n")
        elif tag == "pre":
            self._pre_depth = max(self._pre_depth - 1, 0)
            self._out.append("\n```\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        # Outside <pre>, HTML collapses whitespace; do the same.
        self._out.append(data if self._pre_depth else re.sub(r"\s+", " ", data))

    def text(self) -> str:
        raw = "".join(self._out)
        # Tidy: trim trailing spaces and squeeze runs of blank lines.
        raw = "\n".join(line.rstrip() for line in raw.splitlines())
        return re.sub(r"\n{3,}", "\n\n", raw).strip() + "\n"


def html_to_text(html: str) -> str:
    """Convert an HTML page to plain text with Markdown headings."""
    parser = _HTMLToText()
    parser.feed(html)
    parser.close()
    return parser.text()


# Markdown clean-up patterns (see clean_markdown).
_FRONT_MATTER = re.compile(r"\A---\s*\n.*?\n---\s*\n", re.DOTALL)
# A line holding only a LaTeX command such as \newpage or \pagebreak (Markdown
# written for PDF conversion). "\*" (an escaped asterisk in a table) is kept.
_LATEX_LINE = re.compile(r"^\s*\\[A-Za-z]+(\{[^}]*\})?\s*$", re.MULTILINE)
# ![alt text](path) and <img ...> tags: the image itself can't be embedded.
_MD_IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_HTML_IMG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def clean_markdown(text: str) -> str:
    """Remove Markdown parts that mean nothing to an embedding model.

    - YAML front matter (page-layout settings for PDF builds)
    - lines that are only a LaTeX command, e.g. \\newpage
    - images: ``![alt](path)`` keeps its alt text as "[Figure: alt]" (often a
      useful caption); images without alt text and <img> tags are dropped
    """
    text = _FRONT_MATTER.sub("", text, count=1)
    text = _LATEX_LINE.sub("", text)
    text = _MD_IMAGE.sub(lambda m: f"[Figure: {m.group(1)}]" if m.group(1).strip() else "", text)
    text = _HTML_IMG.sub("", text)
    return re.sub(r"\n{3,}", "\n\n", text).lstrip("\n")


def _read_file(path: Path) -> str:
    """Read one file as text, converting HTML and cleaning Markdown.

    Bytes that aren't valid UTF-8 are replaced rather than failing the run.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    suffix = path.suffix.lower()
    if suffix in {".html", ".htm"}:
        return html_to_text(text)
    if suffix in {".md", ".markdown"}:
        return clean_markdown(text)
    return text


def source_files(source: SourceDocument) -> list[Path]:
    """The files that make up a source: the file itself, or a folder's files.

    Folders are searched recursively for the file types that fit the source's
    kind, in sorted order so ingestion is deterministic.
    """
    if source.path.is_file():
        return [source.path]
    if source.path.is_dir():
        wanted = COBOL_EXTENSIONS if source.kind == "cobol" else PROSE_EXTENSIONS
        return sorted(
            p for p in source.path.rglob("*") if p.is_file() and p.suffix.lower() in wanted
        )
    raise ManifestError(f"{source.source_id}: {source.path} does not exist")


def read_source_parts(source: SourceDocument) -> list[tuple[Path, str]]:
    """Return ``(file, text)`` for every file of a source, ready for chunking.

    Ingestion chunks each file separately, so line numbers in a chunk refer to
    one file and a COBOL folder isn't parsed as one giant program. PDFs are not
    supported: convert them to Markdown or HTML before adding them.
    """
    files = source_files(source)
    if not files:
        raise ManifestError(f"{source.source_id}: no readable files in {source.path}")
    return [(f, _read_file(f)) for f in files]


# Placeholder in a SOURCES.md URL that stands for a file's path inside the
# source folder, e.g. "https://github.com/org/repo/blob/<commit>/{path}".
PATH_PLACEHOLDER = "{path}"


def file_url(source: SourceDocument, file: Path) -> str | None:
    """A link to one file of a source, or None if only the source has a link.

    - URL contains ``{path}``: the placeholder is replaced by the file's path
      relative to the source folder, URL-encoded ("#2 - Learning.md" becomes
      "%232%20-%20Learning.md"). This only works when the folder mirrors the
      original site's layout, which is how knowledge-base/ folders are kept.
    - Source is a single file: the URL already points at that file.
    - Otherwise (a folder with a plain URL): None; chunks link to source.url.
    Chunkers add a heading or line-range fragment to a file link.
    """
    if PATH_PLACEHOLDER in source.url:
        base = source.path if source.path.is_dir() else source.path.parent
        relative = file.relative_to(base).as_posix()
        return source.url.replace(PATH_PLACEHOLDER, quote(relative))
    if source.path.is_file():
        return source.url
    return None


def citation_url(source: SourceDocument) -> str:
    """The source-level link: its URL with any ``{path}`` placeholder removed.

    Used where no particular file is meant, so a learner never sees a raw
    "{path}" in a link.
    """
    return source.url.replace(PATH_PLACEHOLDER, "")


def read_source_text(source: SourceDocument) -> str:
    """Return a source's whole text (every file joined by blank lines)."""
    return "\n\n".join(text for _, text in read_source_parts(source))
