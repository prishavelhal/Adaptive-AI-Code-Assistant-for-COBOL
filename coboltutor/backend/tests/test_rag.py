"""Tests for the RAG pipeline: chunking, manifest loading, embedding, retrieval,
prompt context, ingestion, and the `retrieve` stage of /api/agent-chat.

No database or model server is used (AGENTS.md: no real calls in CI): the
embedder and vector store are the in-memory fakes from test_rag_skeleton.py,
and the OpenAI client inside the real embedder is replaced by a stub. All
documents here are synthetic.
"""

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

# pytest puts tests/ on sys.path, so sibling test modules import directly.
from test_api import FakeLLM, client, parse_sse, use_llm
from test_rag_skeleton import FakeEmbedder, FakeVectorStore

from coboltutor_backend.agents.routes import get_retriever
from coboltutor_backend.config import Settings
from coboltutor_backend.main import app
from coboltutor_backend.rag.chunking import (
    chunk_cobol,
    chunk_prose,
    estimate_tokens,
    heading_anchor,
)
from coboltutor_backend.rag.context import (
    fit_chunks,
    render_context,
    sources_event_payload,
)
from coboltutor_backend.rag.embedder import EmbeddingError, OpenAICompatibleEmbedder
from coboltutor_backend.rag.ingest import ingest
from coboltutor_backend.rag.loaders import (
    ManifestError,
    citation_url,
    clean_markdown,
    file_url,
    html_to_text,
    load_manifest,
    parse_manifest,
    read_source_parts,
)
from coboltutor_backend.rag.models import Chunk, IndexInfo, RetrievedChunk, SourceDocument
from coboltutor_backend.rag.retriever import (
    IndexMismatchError,
    IndexNotBuiltError,
    Retriever,
    build_search_query,
)

__all__ = ["client"]  # re-exported pytest fixture

# --- Helpers ---------------------------------------------------------------------------------

COBOL_SOURCE = SourceDocument(
    source_id="sample-programs",
    title="Sample programs",
    url="https://example.org/samples",
    license="Apache-2.0",
    dialect="ibm-enterprise",
    kind="cobol",
    path=Path("unused"),
)
PROSE_SOURCE = SourceDocument(
    source_id="course",
    title="COBOL course",
    url="https://example.org/course",
    license="CC-BY-4.0",
    dialect="ibm-enterprise",
    kind="prose",
    path=Path("unused"),
)

# A small synthetic program in fixed format (columns matter: 7 = indicator,
# 8-11 = Area A for headers, 12+ = Area B for statements).
PROGRAM = """\
      * Synthetic sample program for tests.
       IDENTIFICATION DIVISION.
       PROGRAM-ID. DEMO.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01  WS-COUNT        PIC 9(3) VALUE 0.
       01  WS-TOTAL        PIC 9(5)V99 COMP-3.
       PROCEDURE DIVISION.
       0000-MAIN.
           PERFORM 1000-ADD 3 TIMES
           STOP RUN.
       1000-ADD.
           ADD 1 TO WS-COUNT
           COMPUTE WS-TOTAL = WS-TOTAL + 1.5.
"""


def chunk(text: str, source_id: str = "course", **kw: Any) -> Chunk:
    return Chunk(
        text=text,
        source_id=source_id,
        source_title=kw.pop("source_title", "COBOL course"),
        url=kw.pop("url", "https://example.org/course"),
        dialect="ibm-enterprise",
        kind=kw.pop("kind", "prose"),
        **kw,
    )


# --- models ----------------------------------------------------------------------------------


def test_content_hash_is_stable_and_depends_on_source_and_text() -> None:
    a = chunk("COMP-3 is packed decimal.")
    assert a.content_hash() == chunk("COMP-3 is packed decimal.").content_hash()
    assert len(a.content_hash()) == 64  # sha256 hex
    assert a.content_hash() != chunk("COMP-3 is packed decimal!").content_hash()
    assert a.content_hash() != chunk("COMP-3 is packed decimal.", "other").content_hash()


def test_location_for_cobol_and_prose() -> None:
    c = chunk("x", kind="cobol", division="PROCEDURE", section="MAIN", paragraph="CALC")
    assert c.location == "PROCEDURE DIVISION > MAIN SECTION > CALC"
    assert chunk("x", heading="Data > PIC").location == "Data > PIC"
    assert chunk("x").location == ""


# --- chunking: COBOL -------------------------------------------------------------------------


def test_estimate_tokens_rounds_up() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("abc") == 1
    assert estimate_tokens("abcd") == 2


def test_cobol_chunks_follow_divisions_and_paragraphs() -> None:
    chunks = chunk_cobol(COBOL_SOURCE, PROGRAM, max_tokens=8192)
    locations = [c.location for c in chunks]
    assert locations == [
        "IDENTIFICATION DIVISION",
        "DATA DIVISION > WORKING-STORAGE SECTION",
        "PROCEDURE DIVISION > 0000-MAIN",
        "PROCEDURE DIVISION > 1000-ADD",
    ]
    # The leading comment banner joins the first chunk.
    assert chunks[0].start_line == 1 and "Synthetic sample" in chunks[0].text
    # The bare PROCEDURE DIVISION header is glued onto the first paragraph.
    assert chunks[2].text.splitlines()[0].strip() == "PROCEDURE DIVISION."
    # Every chunk is tagged with its source and dialect (FR-10).
    assert all(c.source_id == "sample-programs" for c in chunks)
    assert all(c.dialect == "ibm-enterprise" and c.kind == "cobol" for c in chunks)
    # Line ranges cover the whole program without overlapping.
    assert (chunks[-1].start_line, chunks[-1].end_line) == (12, 14)


def test_cobol_paragraph_is_never_split_even_when_too_long() -> None:
    long_para = "\n".join(f"           DISPLAY 'LINE {i}'" for i in range(200))
    program = f"       PROCEDURE DIVISION.\n       BIG-PARA.\n{long_para}.\n"
    chunks = chunk_cobol(COBOL_SOURCE, program, max_tokens=50)
    assert len(chunks) == 1
    assert chunks[0].paragraph == "BIG-PARA"
    assert "LINE 199" in chunks[0].text


def test_cobol_long_data_division_splits_between_records() -> None:
    chunks = chunk_cobol(COBOL_SOURCE, PROGRAM, max_tokens=30)
    data = [c for c in chunks if c.division == "DATA"]
    assert len(data) == 2
    # The header-only "DATA DIVISION." line is never a chunk on its own.
    assert data[0].text.splitlines()[0].strip() == "DATA DIVISION."
    assert "WS-COUNT" in data[0].text and "WS-TOTAL" in data[1].text


def test_cobol_without_structure_is_one_chunk() -> None:
    chunks = chunk_cobol(COBOL_SOURCE, "           MOVE 1 TO X.\n", max_tokens=100)
    assert len(chunks) == 1 and "MOVE 1 TO X" in chunks[0].text
    assert chunk_cobol(COBOL_SOURCE, "\n  \n", max_tokens=100) == []


# --- chunking: prose -------------------------------------------------------------------------


DOC = """\
# Data division

Intro to the data division.

## PICTURE clause

PIC describes a field.

```cobol
       01  WS-AMOUNT  PIC 9(5)V99.
# not a heading, this is inside a fence
```

## USAGE clause

COMP-3 is packed decimal.
"""


def test_prose_chunks_by_heading_with_heading_path() -> None:
    chunks = chunk_prose(PROSE_SOURCE, DOC, max_tokens=8192)
    assert [c.heading for c in chunks] == [
        "Data division",
        "Data division > PICTURE clause",
        "Data division > USAGE clause",
    ]
    # The code example stays with its explanation; the '#' inside the fence
    # didn't start a new section.
    assert "WS-AMOUNT" in chunks[1].text and "not a heading" in chunks[1].text
    assert chunks[1].kind == "prose" and chunks[1].source_id == "course"


def test_long_prose_section_splits_at_paragraphs_with_overlap() -> None:
    paragraphs = [f"Paragraph {i} " + "word " * 20 for i in range(6)]
    doc = "# Topic\n\n" + "\n\n".join(paragraphs)
    chunks = chunk_prose(PROSE_SOURCE, doc, max_tokens=80)
    assert len(chunks) > 1
    assert all(c.heading == "Topic" for c in chunks)
    # Nothing is lost, and consecutive pieces share a paragraph (overlap).
    joined = "\n".join(c.text for c in chunks)
    assert all(f"Paragraph {i} " in joined for i in range(6))
    first_last_para = chunks[0].text.split("\n\n")[-1]
    assert first_last_para in chunks[1].text


def test_prose_without_headings_is_one_section() -> None:
    chunks = chunk_prose(PROSE_SOURCE, "Just some text.\n\nMore text.", max_tokens=100)
    assert len(chunks) == 1 and chunks[0].heading is None


# --- loaders ---------------------------------------------------------------------------------

MANIFEST_HEAD = """\
# Knowledge-base sources

## Approved sources

| ID | Title | Kind | Dialect | Path | URL | License / permission | Approved by |
|---|---|---|---|---|---|---|---|
"""


def write_kb(tmp_path: Path, rows: str) -> Path:
    (tmp_path / "SOURCES.md").write_text(
        MANIFEST_HEAD + rows + "\n## Candidates\n\n- something\n", encoding="utf-8"
    )
    return tmp_path


def test_parse_manifest_reads_rows(tmp_path: Path) -> None:
    rows = (
        "| course | COBOL course | prose | ibm-enterprise | `course/` | https://e.org/c "
        "| CC-BY-4.0 | advisor, 2026-11-20 |\n"
    )
    [src] = load_manifest(write_kb(tmp_path, rows))
    assert src.source_id == "course" and src.kind == "prose"
    assert src.path == (tmp_path / "course").resolve()
    assert src.license == "CC-BY-4.0"


def test_empty_manifest_table_is_valid(tmp_path: Path) -> None:
    assert load_manifest(write_kb(tmp_path, "")) == []


@pytest.mark.parametrize(
    ("row", "message"),
    [
        ("| a | A | prose | d | a.md | https://x | | someone |", "license"),
        ("| a | A | prose | d | a.md | https://x | MIT | |", "Approved by"),
        ("| a | A | video | d | a.md | https://x | MIT | someone |", "unknown kind"),
        ("| a | A | prose | d | ../../etc/passwd | https://x | MIT | someone |", "leaves"),
        ("| A B | A | prose | d | a.md | https://x | MIT | someone |", "source ID"),
    ],
)
def test_manifest_rejects_bad_rows(tmp_path: Path, row: str, message: str) -> None:
    with pytest.raises(ManifestError, match=message):
        load_manifest(write_kb(tmp_path, row + "\n"))


def test_manifest_rejects_duplicates_and_wrong_columns(tmp_path: Path) -> None:
    row = "| a | A | prose | d | a.md | https://x | MIT | someone |\n"
    with pytest.raises(ManifestError, match="duplicate"):
        load_manifest(write_kb(tmp_path, row + row))
    bad = "## Approved sources\n\n| ID | Title |\n|---|---|\n"
    with pytest.raises(ManifestError, match="columns"):
        parse_manifest(bad, tmp_path)
    with pytest.raises(ManifestError, match="not found"):
        load_manifest(tmp_path / "nowhere")


def test_read_source_parts_reads_folders_and_converts_html(tmp_path: Path) -> None:
    folder = tmp_path / "docs"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.md").write_text("# A\n\ntext a", encoding="utf-8")
    (folder / "sub" / "b.html").write_text(
        "<html><script>skip()</script><h2>B</h2><p>text&nbsp;b</p></html>", encoding="utf-8"
    )
    (folder / "ignored.png").write_bytes(b"\x89PNG")
    src = SourceDocument("d", "D", "https://x", "MIT", "ibm", "prose", folder)
    parts = read_source_parts(src)
    assert [p.name for p, _ in parts] == ["a.md", "b.html"]
    assert "## B" in parts[1][1] and "text b" in parts[1][1] and "skip" not in parts[1][1]


def test_clean_markdown_drops_layout_noise() -> None:
    raw = (
        "---\ngeometry:\n- margin=1in\n---\n\\newpage\n\n# Title\n\n"
        "![Figure 1. The editor](Images/a.png)\n![](Images/b.png)\n"
        '<img src="Images/c.png">\n| \\* | Multiplication |\n'
    )
    text = clean_markdown(raw)
    assert text.startswith("# Title")
    assert "[Figure: Figure 1. The editor]" in text
    assert "Images/" not in text and "geometry" not in text and "newpage" not in text
    assert "| \\* | Multiplication |" in text  # an escaped '*' is not a LaTeX command


def test_html_to_text_keeps_pre_blocks() -> None:
    text = html_to_text("<h1>T</h1><pre>       01  X  PIC 9.\n</pre>")
    assert "# T" in text and "```\n       01  X  PIC 9." in text


# --- embedder --------------------------------------------------------------------------------


class StubEmbeddingsAPI:
    """Stands in for ``AsyncOpenAI().embeddings``; records each request."""

    def __init__(self, dims: int, reverse: bool = False) -> None:
        self.dims, self.reverse = dims, reverse
        self.calls: list[list[str]] = []

    async def create(self, *, model: str, input: list[str], encoding_format: str) -> Any:
        assert encoding_format == "float"
        self.calls.append(input)
        data = [
            SimpleNamespace(index=i, embedding=[float(len(t))] * self.dims)
            for i, t in enumerate(input)
        ]
        # Some servers return results out of order; the embedder must re-sort.
        return SimpleNamespace(data=list(reversed(data)) if self.reverse else data)


def stub_embedder(dims: int = 3, batch: int = 2, reverse: bool = False) -> Any:
    settings = Settings(embedding_dimensions=3, embedding_batch_size=batch)
    embedder = OpenAICompatibleEmbedder(settings)
    api = StubEmbeddingsAPI(dims, reverse)
    embedder._client = SimpleNamespace(embeddings=api)  # type: ignore[assignment]
    return embedder, api


async def test_embedder_batches_and_keeps_input_order() -> None:
    embedder, api = stub_embedder(reverse=True)
    vectors = await embedder.embed_documents(["a", "bb", "ccc", "dddd", "eeeee"])
    assert api.calls == [["a", "bb"], ["ccc", "dddd"], ["eeeee"]]
    assert [v[0] for v in vectors] == [1.0, 2.0, 3.0, 4.0, 5.0]
    assert await embedder.embed_query("xy") == [2.0, 2.0, 2.0]


async def test_embedder_rejects_wrong_dimensions() -> None:
    embedder, _ = stub_embedder(dims=5)
    with pytest.raises(EmbeddingError, match="DIMENSIONS"):
        await embedder.embed_documents(["a"])


# --- retriever -------------------------------------------------------------------------------


def test_search_query_adds_code_constructs_only_for_short_questions() -> None:
    code = "       01 X PIC 9 COMP-3.\n      * COMPUTE in a comment\n           EVALUATE X"
    query = build_search_query("Explain this", code, max_chars=1000)
    assert "COMP-3" in query and "EVALUATE" in query
    assert "COMPUTE" not in query  # comment lines are ignored
    assert "COMP," not in query  # "COMP" must not match inside "COMP-3"
    long_q = "What exactly happens to storage when a field is declared with packed decimal usage?"
    assert build_search_query(long_q, code, max_chars=1000) == long_q
    assert build_search_query("Explain this", None, max_chars=7) == "Explain"


async def indexed_retriever(min_score: float = 0.0) -> tuple[Retriever, FakeVectorStore]:
    embedder, store = FakeEmbedder(), FakeVectorStore()
    await ingest_into(store, embedder, ["COMP-3 packed decimal", "PERFORM loops", "zzzz"])
    settings = Settings(rag_top_k=2, rag_min_score=min_score)
    return Retriever(embedder, store, settings), store


async def ingest_into(store: FakeVectorStore, embedder: FakeEmbedder, texts: list[str]) -> None:
    from coboltutor_backend.rag.models import EmbeddedChunk

    await store.ensure_schema(IndexInfo(embedder.model_name, embedder.dimensions))
    vectors = await embedder.embed_documents(texts)
    await store.replace_source(
        "course", [EmbeddedChunk(chunk(t), v) for t, v in zip(texts, vectors, strict=True)]
    )


async def test_retriever_returns_best_matches_first() -> None:
    retriever, _ = await indexed_retriever()
    results = await retriever.retrieve("COMP-3 packed decimal")
    assert len(results) == 2
    assert results[0].chunk.text == "COMP-3 packed decimal"
    assert results[0].score >= results[1].score


async def test_retriever_drops_weak_matches() -> None:
    retriever, _ = await indexed_retriever(min_score=0.9999)
    results = await retriever.retrieve("COMP-3 packed decimal")
    assert [r.chunk.text for r in results] == ["COMP-3 packed decimal"]


async def test_retriever_refuses_missing_or_mismatched_index() -> None:
    store = FakeVectorStore()
    with pytest.raises(IndexNotBuiltError):
        await Retriever(FakeEmbedder(), store, Settings()).retrieve("q")
    store.info = IndexInfo("another-model", 4)
    with pytest.raises(IndexMismatchError, match="another-model"):
        await Retriever(FakeEmbedder(), store, Settings()).retrieve("q")


# --- context ---------------------------------------------------------------------------------


def retrieved(*texts: str) -> list[RetrievedChunk]:
    return [RetrievedChunk(chunk(t, heading=f"H{i}"), 0.9 - i / 10) for i, t in enumerate(texts)]


def test_render_context_labels_passages_in_rank_order() -> None:
    cobol = RetrievedChunk(
        chunk("       MOVE 1 TO X.", kind="cobol", division="PROCEDURE", paragraph="P1",
              start_line=3, end_line=3, source_title="Samples"),
        0.5,
    )  # fmt: skip
    text = render_context([*retrieved("First passage"), cobol], max_chars=10_000)
    assert "{passages}" not in text
    assert "Never invent a label" in text  # the instructions from the prompt file
    assert text.index("[S1] COBOL course - H0") < text.index("[S2] Samples")
    assert "PROCEDURE DIVISION > P1 (lines 3-3)\n```cobol\n       MOVE 1 TO X." in text


def test_render_context_never_cuts_a_passage() -> None:
    chunks = retrieved("a" * 100, "b" * 100, "c" * 10)
    kept = fit_chunks(chunks, max_chars=260)
    # The second passage doesn't fit; the smaller third one is not used out of
    # order either, so labels stay stable.
    assert [k.chunk.text[0] for k in kept] == ["a"]
    text = render_context(chunks, max_chars=260)
    assert "a" * 100 in text and "b" * 100 not in text
    assert render_context([], max_chars=1000) == ""
    assert render_context(chunks, max_chars=10) == ""


def test_render_context_fence_survives_backticks_in_passage() -> None:
    text = render_context(retrieved("Example:\n```cobol\nMOVE\n```"), max_chars=10_000)
    assert "````\nExample:" in text


def test_sources_payload_matches_labels() -> None:
    payload = sources_event_payload(retrieved("one", "two"))
    assert payload == {
        "sources": [
            {"label": "S1", "source_id": "course", "title": "COBOL course",
             "url": "https://example.org/course", "location": "H0", "score": 0.9},
            {"label": "S2", "source_id": "course", "title": "COBOL course",
             "url": "https://example.org/course", "location": "H1", "score": 0.8},
        ]
    }  # fmt: skip


# --- ingest ----------------------------------------------------------------------------------


def make_kb(tmp_path: Path) -> Path:
    (tmp_path / "course").mkdir()
    (tmp_path / "course" / "data.md").write_text(DOC, encoding="utf-8")
    (tmp_path / "demo.cbl").write_text(PROGRAM, encoding="utf-8")
    rows = (
        "| course | COBOL course | prose | ibm-enterprise | course | https://e.org/c "
        "| CC-BY-4.0 | advisor |\n"
        "| demo | Demo program | cobol | ibm-enterprise | demo.cbl | https://e.org/d "
        "| Apache-2.0 | advisor |\n"
        "| gone | Missing | prose | ibm-enterprise | gone.md | https://e.org/g "
        "| MIT | advisor |\n"
    )
    return write_kb(tmp_path, rows)


async def test_ingest_embeds_and_stores_every_source(tmp_path: Path) -> None:
    store, embedder = FakeVectorStore(), FakeEmbedder()
    report = await ingest(make_kb(tmp_path), Settings(), embedder=embedder, store=store)
    assert report.sources_ingested == 2
    assert report.chunks_written == 3 + 4
    assert len(report.skipped) == 1 and report.skipped[0].startswith("gone:")
    assert store.info == IndexInfo("fake-embedder", 4)
    assert set(store.chunks) == {"course", "demo"}
    assert store.closed  # always closed


async def test_ingest_dry_run_touches_nothing(tmp_path: Path) -> None:
    store = FakeVectorStore()
    report = await ingest(
        make_kb(tmp_path), Settings(), dry_run=True, embedder=FakeEmbedder(), store=store
    )
    assert report.chunks_written == 7
    assert store.info is None and not store.chunks and not store.closed


async def test_ingest_only_selected_sources_and_rejects_unknown(tmp_path: Path) -> None:
    kb = make_kb(tmp_path)
    store = FakeVectorStore()
    await ingest(kb, Settings(), only_sources=["demo"], embedder=FakeEmbedder(), store=store)
    assert set(store.chunks) == {"demo"}
    with pytest.raises(ManifestError, match="nope"):
        await ingest(kb, Settings(), only_sources=["nope"], dry_run=True)


async def test_ingest_closes_store_on_failure(tmp_path: Path) -> None:
    class FailingEmbedder(FakeEmbedder):
        async def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
            raise RuntimeError("embedding server down")

    store = FakeVectorStore()
    with pytest.raises(RuntimeError):
        await ingest(make_kb(tmp_path), Settings(), embedder=FailingEmbedder(), store=store)
    assert store.closed


# --- /api/agent-chat with RAG ----------------------------------------------------------------


@pytest.fixture
def rag_retriever() -> Any:
    """Install a retriever over a tiny in-memory index; removed after the test."""
    embedder, store = FakeEmbedder(), FakeVectorStore()
    retriever = Retriever(embedder, store, Settings(rag_top_k=1, rag_min_score=0.0))
    app.dependency_overrides[get_retriever] = lambda: retriever
    yield embedder, store
    app.dependency_overrides.pop(get_retriever, None)


async def test_agent_chat_retrieves_and_cites(client: TestClient, rag_retriever: Any) -> None:
    embedder, store = rag_retriever
    await ingest_into(store, embedder, ["COMP-3 stores two digits per byte."])
    llm = FakeLLM(["Packed [S1]."])
    use_llm(llm)
    res = client.post(
        "/api/agent-chat", json={"messages": [{"role": "user", "content": "COMP-3?"}]}
    )
    events = parse_sse(res.text)
    assert [e for e, _ in events] == ["stage", "stage", "sources", "stage", "token", "done"]
    assert events[1] == ("stage", {"name": "retrieve"})
    sources = events[2][1]["sources"]
    assert isinstance(sources, list) and sources[0]["label"] == "S1"
    # The passage reached the model, in front of the question.
    prompt = llm.received[-1]["content"]
    assert "[S1] COBOL course" in prompt and "two digits per byte" in prompt
    assert prompt.rstrip().endswith("COMP-3?")


def test_agent_chat_answers_when_retrieval_fails(client: TestClient, rag_retriever: Any) -> None:
    # Nothing ingested: the retriever raises IndexNotBuiltError. The answer
    # must still arrive, just without a sources event or passages.
    llm = FakeLLM(["ok"])
    use_llm(llm)
    res = client.post("/api/agent-chat", json={"messages": [{"role": "user", "content": "Hi"}]})
    events = parse_sse(res.text)
    assert [e for e, _ in events] == ["stage", "stage", "stage", "token", "done"]
    assert "[S1]" not in llm.received[-1]["content"]


def test_no_retrieve_stage_when_rag_disabled(client: TestClient) -> None:
    # The default settings have rag_enabled=False, so get_retriever gives None.
    get_retriever.cache_clear()
    use_llm(FakeLLM(["ok"]))
    res = client.post("/api/agent-chat", json={"messages": [{"role": "user", "content": "Hi"}]})
    assert ("stage", {"name": "retrieve"}) not in parse_sse(res.text)


# --- citation links ----------------------------------------------------------------------


def test_heading_anchor_matches_github() -> None:
    assert heading_anchor("PERFORM VARYING") == "perform-varying"
    assert heading_anchor("What is COMP-3?") == "what-is-comp-3"
    assert heading_anchor("The `PIC` clause (part 2)") == "the-pic-clause-part-2"
    assert heading_anchor("[Linked](https://x.org) heading") == "linked-heading"


def test_prose_chunks_link_to_their_heading() -> None:
    doc = "# Loops\n\nintro\n\n## Example\n\none\n\n# Files\n\n## Example\n\ntwo\n"
    chunks = chunk_prose(PROSE_SOURCE, doc, max_tokens=8192, file_url="https://g/f.md")
    assert [c.url for c in chunks] == [
        "https://g/f.md#loops",
        "https://g/f.md#example",
        "https://g/f.md#files",
        "https://g/f.md#example-1",  # repeated heading: numbered like GitHub
    ]
    # Without a file link, chunks link to the source itself.
    assert chunk_prose(PROSE_SOURCE, doc, max_tokens=8192)[0].url == PROSE_SOURCE.url


def test_cobol_chunks_link_to_their_lines() -> None:
    chunks = chunk_cobol(COBOL_SOURCE, PROGRAM, max_tokens=8192, file_url="https://g/D.cbl")
    assert chunks[-1].url == "https://g/D.cbl#L12-L14"


def test_file_url_fills_in_the_path(tmp_path: Path) -> None:
    folder = tmp_path / "course"
    (folder / "Part #2").mkdir(parents=True)
    page = folder / "Part #2" / "Learning COBOL.md"
    page.write_text("# x", encoding="utf-8")
    template = SourceDocument("c", "C", "https://g/blob/abc/{path}", "MIT", "ibm", "prose", folder)
    assert file_url(template, page) == "https://g/blob/abc/Part%20%232/Learning%20COBOL.md"
    assert citation_url(template) == "https://g/blob/abc/"
    plain_folder = SourceDocument("c", "C", "https://g", "MIT", "ibm", "prose", folder)
    assert file_url(plain_folder, page) is None
    single = SourceDocument("c", "C", "https://g/x.md", "MIT", "ibm", "prose", page)
    assert file_url(single, page) == "https://g/x.md"


async def test_ingest_stores_per_file_links(tmp_path: Path) -> None:
    (tmp_path / "docs" / "sub").mkdir(parents=True)
    (tmp_path / "docs" / "sub" / "a.md").write_text("# PIC clause\n\ntext", encoding="utf-8")
    kb = write_kb(
        tmp_path,
        "| docs | Docs | prose | ibm | docs | https://g/blob/c/{path} | MIT | advisor |\n",
    )
    store = FakeVectorStore()
    await ingest(kb, Settings(), embedder=FakeEmbedder(), store=store)
    [stored] = store.chunks["docs"]
    assert stored.chunk.url == "https://g/blob/c/sub/a.md#pic-clause"
