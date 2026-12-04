# Knowledge-base sources

This file is the single list of documents the RAG pipeline may ingest. The
ingestion command (`uv run coboltutor-ingest`, see
`backend/src/coboltutor_backend/rag/`) reads the **Approved sources** table
below and ingests nothing else.

Rules (from `docs/requirements.md` C-2 and `AGENTS.md`):

- Only public or partner-approved COBOL documentation. No IBM proprietary or
  internal material unless the partner has cleared it in writing.
- Every row must name the license or permission that allows our use, and who
  approved adding it. Rows with either column empty are rejected.
- Citations shown to learners link to the URL in this table (FR-3).

## Columns

| Column | Meaning |
|---|---|
| ID | Short, stable, lowercase ID used in citations, e.g. `omp-cobol-course`. Never reuse one. |
| Title | Name shown to the learner next to a citation. |
| Kind | `cobol` (COBOL source code, chunked by division/section/paragraph) or `prose` (documentation, chunked by heading). |
| Dialect | COBOL dialect the source describes, e.g. `ibm-enterprise`. Tagged on every chunk (FR-10). |
| Path | File or folder under this `knowledge-base/` folder. |
| URL | Public link to the original, used in citations. For a folder that mirrors the original site's layout, put `{path}` where the file's path goes (e.g. `https://github.com/org/repo/blob/<commit>/{path}`): every citation then links to its own file and section (headings) or lines (COBOL). Pin a commit so the links match the copied text. |
| License / permission | The license (e.g. `Apache-2.0`) or the written permission that allows our use. |
| Approved by | Who approved adding it, and when (e.g. `advisor, 2026-11-20`). |

## Approved sources

<!-- Add one row per approved source. Leave the table empty until a source is approved. -->

| ID | Title | Kind | Dialect | Path | URL | License / permission | Approved by |
|---|---|---|---|---|---|---|---|
| omp-cobol-course | Open Mainframe Project COBOL Programming Course | prose | ibm-enterprise | omp-cobol-course/ | https://github.com/openmainframeproject/cobol-programming-course/blob/780b1c9624e066b9d784a738896e493282c5fbf4/{path} | CC-BY-4.0 (see omp-cobol-course/NOTICE) | Quinn, 2026-12-04 (needs advisor sign-off) |
| omp-cobol-labs | Open Mainframe Project COBOL course lab programs | cobol | ibm-enterprise | omp-cobol-labs/ | https://github.com/openmainframeproject/cobol-programming-course/blob/780b1c9624e066b9d784a738896e493282c5fbf4/{path} | CC-BY-4.0 (see omp-cobol-labs/NOTICE) | Quinn, 2026-12-04 (needs advisor sign-off) |

## Candidates (not approved, not ingested)

Named in the project docs; each needs its license checked and approval
recorded before it moves to the table above.

- IBM Enterprise COBOL documentation (which documents are allowed is an open
  question for the advisor; see `docs/requirements.md`)
- Public COBOL sample programs
