
# System Design: Adaptive AI Code Assistant for COBOL

**Status:** Finished Draft for Repo Checkpoint 2  
**Updated:** 2026-12-06

## Purpose and current state

CobolTutor is a proof-of-concept VS Code extension that explains IBM Enterprise COBOL to learners. Explanations will adapt to a five-slider problem-solving profile informed by GenderMag research. The project is advised by IBM Software and IBM Research. It uses public COBOL material only; IBM proprietary code, documentation, and data are out of scope.
 
On `main` today, the walking skeleton works end to end. A developer selects COBOL in VS Code (or asks about the whole file), and the extension streams an answer from IBM Granite 4.2 8B, which runs locally through Ollama. An opt-in agent pipeline adds a structural analysis of the code before the answer and a check of the answer afterward. Profile-based adaptation and retrieval from a knowledge base are built on branches but not fully merged and functional.

## Architecture

```mermaid
flowchart LR
    Dev["Developer"] --> WV["Chat webview<br/>Vue 3"]
    WV <-->|"postMessage"| Host["Extension host<br/>TypeScript"]
    Host -->|"POST /api/chat or<br/>/api/agent-chat (JSON)"| API["Backend<br/>FastAPI, Python 3.12"]
    API -->|"SSE stream"| Host
    API -->|"OpenAI-compatible API"| LLM["Ollama<br/>Granite 4.2 8B"]
    subgraph Docker Compose on the developer's machine
        API
        LLM
    end
```

| Component | Location | Responsibility |
| --- | --- | --- |
| Chat webview | `coboltutor/extension/webview/` | Chat UI, Markdown rendering, Stop and New Chat. Built with Vite. |
| Extension host | `coboltutor/extension/src/` | Commands (Explain Selected Code, Explain This File, New Chat, Check Backend Connection), collects code context, calls the backend, parses SSE (`sse.ts`). Bundled with esbuild. |
| Backend API | `coboltutor/backend/src/coboltutor_backend/` | Validates requests, builds prompts (`prompts.py`), streams model output as SSE, maps failures to user-facing messages. |
| Agent pipeline | `backend/.../agents/` | Analyzer (pattern-based COBOL scanner, no model call), Explainer (streams the answer using the analysis), Critic (checks line numbers and names in the answer; optional model review). |
| LLM client | `backend/.../llm.py` | Small `LLMClient` protocol over the OpenAI SDK. Moving from Ollama to vLLM is a configuration change. Tests swap in a fake client. |
| Model server | `coboltutor/docker-compose.yml` | Ollama 0.40.11 serving `granite4.2:8b` with a 16,384-token context window. |


### Interfaces and data

The JSON contract is defined twice and must change together: `backend/.../schemas.py` (Pydantic) and `extension/shared/protocol.ts` (TypeScript).
 
| Endpoint | Request | Response |
| --- | --- | --- |
| `GET /health` | none | `{status, model, model_ready}`. Always 200 while the backend runs; `model_ready` is false until the model is downloaded. |
| `POST /api/chat` | `ChatRequest` | `text/event-stream` with `token`, `done`, `error` events |
| `POST /api/agent-chat` | `ChatRequest` | The same events, plus `stage` and `verification` |
 
**`ChatRequest`:** `messages` (1 to 200), oldest first. Each message has `role` (`user` or `assistant` only, so a client cannot replace the system prompt), `content` (up to 20,000 characters), and an optional `code_context`. The last message must come from the user. `code_context` holds `file_name` (base name only, so local paths never leave the machine), `language_id`, `code` (up to 200,000 characters), `start_line`, `end_line`, and `is_selection`.

**Errors:** an invalid body gets HTTP 422 before streaming starts. Once streaming starts the status is already 200, so failures arrive as an `error` event. Truncation at the token limit, an empty answer, an unreachable model server, a missing model, and timeouts each have their own message (`main.py`, `_friendly_error`).
 
**Limits** (`config.py`, overridable with `COBOLTUTOR_*` environment variables): up to 24,000 characters of code and 20 history messages reach the prompt; answers are capped at 6,144 tokens, including Granite's hidden reasoning; reasoning effort defaults to `low`; model timeout is 300 seconds. The prompt plus the answer budget must fit Ollama's 16,384-token context, or Ollama silently drops context.

## Deployment

| | Walking skeleton (now) | Shared evaluation (accepted RFC, in progress) |
| --- | --- | --- |
| Runs on | Each developer's machine: Docker Compose stack (Ollama + backend) started by `install.sh` / `install.ps1`, with CPU, NVIDIA, AMD, or native-Ollama (macOS) variants | OSU College of Engineering HPC cluster: Granite 4.2 30B under vLLM in a Slurm job, reached over the OSU VPN through an SSH tunnel |
| Model | Granite 4.2 8B (`granite4.2:8b`) | Granite 4.2 30B |
| Extension | Run from source (F5 in VS Code); no packaged release yet | Same extension, `coboltutor.backendUrl` pointed at the tunnel |
| Network exposure | Backend published on `127.0.0.1:8000` only; Ollama has no published port | University network and VPN only |
| Account or infrastructure owner | Each developer (local) | [Name: HPC account and Slurm scripts owner] |
| Agreed by | [IBM advisor name, date] | Team decision 2026-11-20 (Taylor, Jack, Aditi, Michael, Quinn); [advisor confirmation] |

## Verification and safeguards

**CI** (`.github/workflows/ci.yml`) runs on every pull request to `main` and every push to `main`. It has two independent jobs, so a failure in one half does not hide the other's result. Each step matches a command developers can run locally. No step calls a real model: backend tests inject a fake `LLMClient`.
 
| Job | Steps |
| --- | --- |
| Backend | `uv sync --locked` (fails if the lockfile is stale), ruff lint, ruff format check, mypy (strict), pytest |
| Extension | `pnpm install --frozen-lockfile`, type-check (tsc + vue-tsc), vitest, production build (Vite + esbuild) |
 
Tests that fail when a known behavior breaks include:
 
- `test_api.py::test_chat_streams_tokens_then_done`: the SSE contract for `/api/chat`
- `test_api.py::test_chat_rejects_system_role`: clients cannot override the system prompt
- `test_agent_chat.py::test_stages_then_tokens_then_done`: the agent pipeline's event order
- `sse.test.ts`: the extension's parser handles events split across network chunks
 
**Review gate:** [Confirm and describe: branch protection on `main` requiring one approval and both CI jobs before merge.] Changes to the request/event contract, prompts, model or deployment configuration, and the CI workflow need review from someone who owns that area.

## Decisions
 
| Decision | Choice | Record |
| --- | --- | --- |
| Delivery surface | VS Code extension | `docs/rfcs/2026-10-25-Delivery-Surface.md`, `docs/rfcs/2026-10-25-vscode-frontend.md` |
| Frontend | TypeScript, Vue 3, esbuild + Vite, SSE | `docs/stack-justification/UI-decision.md` |
| Backend | Python 3.12, FastAPI, uv | `docs/stack-justification/backend-decision.md` |
| Model | IBM Granite 4.2 (chosen over Llama 3 for IBM maintainability after handoff) | `docs/stack-justification/ai-decision.md` |
| Model hosting | 8B locally via Ollama; 30B on the OSU HPC cluster via vLLM | `docs/rfcs/2026-11-20-granite-model-final` |
| Structural analysis | Deterministic Python scanner instead of the model, because the 8B model invents paragraphs | `agents/analyzer.py` |
| Sources | Public COBOL material only | This document |
 
## In progress (not on `main`)
 
| Branch | What it adds | Status |
| --- | --- | --- |
| `feature/adaptation-v1` | `StyleProfile` with five 1–5 sliders (learning style, self-efficacy, risk attitude, motivations, information processing; 3 = neutral) as an optional request field, plus profile-dependent prompt wording | Branched before the agent pipeline merged; needs a rebase onto `main` |
| `rag-template` | Retrieval over public COBOL labs: PostgreSQL 17 + pgvector, `granite-embedding` embeddings, retriever and ingestion | Working test; not merged |
| `cluster-support` | Slurm and vLLM scripts for the HPC cluster, plus a setup guide | Not merged |

## Open questions
 
- How should the profile change the agent pipeline: Explainer prompt only, or the Critic's checks as well?
- Which public sources go in the knowledge base, and how are their licenses recorded? The labs in `rag-template` carry a `NOTICE` file.
- How will answer quality be measured, and what score should fail CI?