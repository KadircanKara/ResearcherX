# ResearcherX

A workspace for research papers. Upload papers into a project, ask questions across them and get answers where each sentence cites the passage it rests on, then write the manuscript in a LaTeX editor in the same project.

## What it does

- **Paper library:** upload PDF, DOCX, Markdown, TXT or RTF. Each paper is split along its own sections, indexed and summarised, and the list shows whether it is searchable yet.
- **Chat with citations:** answers cite the exact excerpt, with section and page. When the library does not cover a question, the chat says so instead of answering from general knowledge.
- **Scoping:** `@`-mention papers to search only those, or name a paper in the question. The UI says when a search was narrowed.
- **LaTeX editor:** multi-file projects, figures, pdflatex or xelatex in a sandboxed container, SyncTeX jumps between source and PDF, zip import and export.

The original multi-agent web-research pipeline (planner, searchers, synthesizer, critic) is still in the backend and tested, but has no UI. The same goes for adding papers by link or by hand and for sharing projects and documents.

## Stack

- **Frontend:** Next.js 15 (App Router), React 19, TypeScript, Tailwind 3
- **Backend:** FastAPI (async), SQLAlchemy 2.0 async, Alembic, Postgres 16 with pgvector
- **Chat model:** any OpenAI-compatible endpoint, set by the `LLM_*` variables. The demo runs `gpt-5-mini`.
- **Embeddings:** OpenAI `text-embedding-3-small` at 768 dimensions, or local `nomic-embed-text` through Ollama
- **Reranker:** [Jev](https://openrouter.ai), TypeSafe's decision model, through OpenRouter
- **Auth:** Supabase email and password (demo); a seeded user in dev
- **Tracing:** OpenTelemetry to Langfuse, off unless its keys are set

## How a question is answered

1. Work out the scope: `@` mentions, else a paper the question names, else the whole library.
2. Dense search (pgvector, HNSW) and keyword search each return candidates.
3. Reciprocal rank fusion merges them.
4. Jev scores the top 150, 50 chunks per request, and reorders them.
5. The best 60 chunks go to the chat model.
6. Citations are checked against the papers they point at, renumbered and streamed to the browser.

In dev, keyword search uses a `bm25s` index per project, rebuilt in the background after papers change, and counts equally with dense search. Until a project's index exists, chat uses dense search only. The prod and demo compose files still use Postgres full-text search.

### Why Jev

Measured on 150 questions over 2,024 papers, both reranking the same top 150 chunks:

| | Jev, batches of 50 | Cohere `rerank-v3.5` |
|---|---|---|
| Recall@60 | 0.960 | 0.947 |
| MRR | 0.772 | 0.685 |
| Median latency | 0.49s | 0.81s |
| Cost per question | $0.0026 | $0.0053 |

Those runs used the dev search settings (`bm25s`, equal weights), not the Postgres search in the prod and demo files. Details and caveats: [backend/evals/retrieval/README.md](backend/evals/retrieval/README.md).

## Quick start

```bash
cp .env.example .env
# set LLM_API_KEY, and DECISIONS_API_KEY (OpenRouter) to turn reranking on
make up
```

Frontend: http://localhost:3000. Backend docs: http://localhost:8000/docs.

The first start pulls the Ollama embedding model and builds the TeX Live image, which takes a while. Migrations run at backend startup. After editing `.env`, run `docker compose up -d --force-recreate backend`; a plain restart does not re-read it.

Without `DECISIONS_API_KEY` chat still works, on the fused order. To use Cohere instead, set `RERANK_PROVIDER=cohere`, `RERANK_CANDIDATES=100` and `COHERE_API_KEY`.

## Layout

- `backend/app/`: `api/v1` (routes), `services` (use cases), `agents` (LLM roles), `llm`, `db`, `schemas`, `core`
- `backend/evals/`: retrieval, groundedness and metadata harnesses, see [backend/evals/README.md](backend/evals/README.md)
- `backend/scripts/`: re-indexing, backfills and bulk ingest
- `frontend/src/`: the landing page at `/`, the app under `/admin`
- `latex-compiler/`: the sandboxed compile service
- `deploy/`: [RUNBOOK.md](deploy/RUNBOOK.md) for the public demo, and the shared edge proxy

## Development

- `make test` runs the backend suite in the container. `cd frontend && npm test` runs the frontend one.
- Branches are cut from `dev` and merged back into it. `main` is what gets deployed.
- The backend must run as a **single uvicorn worker**: the task registry, event bus, rate limiter and LaTeX caches live in process memory.

## License

See [LICENSE](LICENSE).
