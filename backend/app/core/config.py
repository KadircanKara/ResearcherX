from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class LLMFallback(BaseModel):
    """One alternate OpenAI-compatible endpoint for daily-quota failover."""

    base_url: str
    api_key: str
    model: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # "dev" or "prod". Prod refuses to boot on dev fallbacks — see
    # validate_for_environment().
    environment: str = "dev"

    # LLM provider: Groq free tier via its OpenAI-compatible API. The client
    # is the plain OpenAI SDK, so any OpenAI-compatible endpoint works by
    # re-pointing LLM_BASE_URL / LLM_API_KEY / LLM_MODEL in .env.
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str = ""  # set in .env — free key: https://console.groq.com/keys
    llm_model: str = "llama-3.3-70b-versatile"

    # SDK client retries — the 429-backoff budget for Groq's free-tier rate
    # limits (~30 req/min; one run fires a dozen-plus calls).
    llm_max_retries: int = 5

    # The groundedness eval's LLM judge (`evals/groundedness/judge.py`), which
    # deliberately does NOT ride the provider pool: a judge that rotates
    # provider mid-run averages two models into one column and destroys the
    # only thing that harness is for, comparing runs.
    #
    # Separate from LLM_* so the judge can sit on a different vendor from the
    # system under test. That is not just cost — a model grading its own
    # output is self-preference bias, so pointing the judge elsewhere is the
    # cheap fix. Empty = fall back to the LLM_* values, which is the shipped
    # default and keeps existing behaviour.
    #
    # Used ONLY by the eval harness. Nothing in `app/` reads these.
    judge_base_url: str = ""
    judge_api_key: str = ""
    # The judge's model id AT that endpoint, so endpoint and id are set
    # together (an OpenRouter id like "google/gemini-2.5-flash-lite" means
    # nothing to api.openai.com). `--judge-model` still overrides per run.
    judge_model: str = "gpt-4.1-mini"

    # Alternate providers for daily-quota failover, as a JSON list:
    # LLM_FALLBACKS='[{"base_url":"...","api_key":"...","model":"..."}]'
    # When the active provider keeps 429ing after SDK retries (e.g. Groq's
    # 100k tokens/day exhausted), calls rotate to the next entry. Empty
    # list = single-provider behavior.
    llm_fallbacks: list[LLMFallback] = Field(default_factory=list)

    # Embedding provider — Ollama (nomic-embed-text) in dev; prod overrides all
    # four via SSM to OpenAI text-embedding-3-small. EMBEDDING_API_KEY falls
    # back to LLM_API_KEY only if unset, which would send a Groq key upstream —
    # always set it explicitly.
    embedding_base_url: str = "http://ollama:11434/v1"
    embedding_api_key: str = ""
    embedding_model: str = "nomic-embed-text"
    embedding_dimensions: int = 768  # must match vector(N) in schema

    # Asymmetric-retrieval prefixes. nomic-embed-text distinguishes documents
    # from queries by prefix, not by an API parameter; OpenAI needs neither, so
    # the defaults are empty and prod requires no entry for these.
    # No trailing space — the service inserts the separator.
    embedding_document_prefix: str = ""
    embedding_query_prefix: str = ""

    # Cosine-distance cutoff for retrieval (chunks with distance ≥ this are
    # excluded). MODEL-SPECIFIC — the distance distribution depends on the
    # embedding model, so this must be re-measured whenever the model
    # changes. 0.75 was chosen by measuring live against nomic-embed-text
    # (dev): a real question ("Who wrote this?") sat at distance 0.5457 and
    # was being wrongly dropped by the old hardcoded 0.5 cutoff, while a bare
    # greeting ("thanks") passed at 0.4352 — the old threshold favored
    # small-talk over substantive questions. NOT measured for prod's OpenAI
    # text-embedding-3-small; whoever first runs prod should re-measure
    # against that model's distance distribution and adjust via the
    # SIMILARITY_THRESHOLD env var rather than editing this default.
    similarity_threshold: float = 0.75

    # --- single-paper scope -------------------------------------------------
    # Both numbers below apply ONLY when retrieval is scoped to one paper
    # (the user @-mentioned exactly one paper, or the project holds a single
    # paper). They are MODEL-SPECIFIC in exactly the way similarity_threshold
    # above is:
    # measured on text-embedding-3-small against the 100-paper dev corpus on
    # 2026-08-12, and invalid for any other embedding model.
    #
    # They do different jobs and neither works alone.
    #
    # The CEILING is the noise floor. It replaces similarity_threshold as the
    # SQL cutoff in single-paper scope. Measured on the three off_topic golden
    # cases, scoped to the paper holding the globally nearest chunk
    # (simulating a single-paper mention on an off-topic question): 0.85
    # admits 0, 1 and 1 chunks; 0.90 admits
    # 1, 2 and 9. A relative rule cannot do this job — an off-topic question's
    # distances are compressed (best 0.7518-0.8581), so the delta alone (0.25,
    # the then-current value; it is 0.20 below now) keeps 24/24, 44/44 and
    # 64/64 chunks of the paper.
    #
    # THOSE THREE CASES WERE TOO EASY, and 0.85 is looser than they made it
    # look. The 2026-08-12 widening added nine NEAR-domain negatives (drone
    # regulation, insurance, hobbyist gear — plausible questions this library
    # cannot answer); they land at 0.5474-0.6521, well inside the ceiling, and
    # a mis-targeted one keeps 9-52 chunks of the wrong paper (the `kept`
    # column of those nine rows in the delta-0.20 per-case table). `run_eval
    # --targeted` prints RAISE THE CEILING'S SCRUTINY at every delta because
    # of it. Re-tuning the ceiling is its own measurement, not a delta problem
    # — see "Measured" in evals/retrieval/README.md.
    intra_paper_ceiling: float = 0.85

    # The DELTA is cost and precision: keep every chunk within this distance
    # of the paper's own nearest chunk. The ceiling alone is far too generous
    # on real questions — measured (evals/retrieval/README.md, "Measured —
    # 2026-08-12"), at delta 0.20 four cases (marl-security-attacks,
    # deadly-triad, lazy-agents-reward, hnpfl-fair-comparison) keep exactly
    # the 60-chunk max_context_chunks budget, i.e. the BUDGET bound them
    # before the delta even got a chance to — the ceiling alone would let
    # far more of a large paper through unguarded.
    #
    # 0.20 is a swept measurement, not a single witness. `run_eval --targeted`
    # on 2026-08-12 over a golden set at the harness's own confidence gate
    # (30 positives — 20 of them inside papers larger than the 60-chunk budget
    # — and 12 negatives, nine of them near-domain), 100 papers / 4527 chunks,
    # text-embedding-3-small, ceiling 0.85, budget 60:
    #
    #   delta  survival@cut  mean kept chunks  mean kept tokens
    #   0.15   0.93 (28/30)  17.7              ~7.8k
    #   0.20   1.00 (30/30)  27.5              ~12.1k
    #   0.25   1.00 (30/30)  36.2              ~15.9k
    #   0.30   1.00 (30/30)  42.4              ~18.6k
    #   0.35   1.00 (30/30)  46.8              ~20.5k
    #
    # 0.20 is the smallest delta that loses no answer chunk, and delta is the
    # cost lever, so the smallest survivor wins. The binding witness is
    # iot-lowpower-protocols (rank 18 of its paper's 97 chunks), whose answer
    # sits 0.1651 from that paper's own nearest chunk; ground-control-station
    # (0.1640, the case that used to justify 0.25 alone) is only second. So
    # 0.20 carries 0.035 of margin over the worst case, NOT the 0.05 a fresh
    # tuning would prefer — this is the first number to re-check if a targeted
    # answer ever comes back truncated, and the reason to re-sweep rather than
    # nudge after any embedding-model change.
    intra_paper_delta: float = 0.20

    # --- Hybrid retrieval -------------------------------------------------
    #
    # Dense-only ranking buries lexically-exact chunks. Measured: the chunk
    # holding a paper's reward table ranked 53rd globally behind 40 chunks
    # from 18 other papers in the same domain, and 771st under a different
    # phrasing of the same question. See the max_context_chunks block above,
    # which raised the budget 40 -> 60 as slack around that failure without
    # fixing it.
    #
    # False restores the pre-2026-08-15 dense-only path EXACTLY. It is both
    # the eval harness's A/B control arm and production's kill switch, which
    # is why intra_paper_delta below is not deleted: it still governs the cut
    # whenever this is False.
    hybrid_retrieval: bool = True

    # Weighted RRF: score = w_dense/(k + rank_dense) + w_sparse/(k + rank_sparse).
    #
    # These weight RANKS, not scores, and that is not a stylistic choice.
    # Cosine distance is bounded [0, 2] and comparable across queries;
    # ts_rank_cd is unbounded and depends on query length and corpus
    # statistics. A weighted sum of the raw values is arithmetic on
    # incompatible units, and per-query normalization makes a chunk's score
    # depend on which other chunks came back.
    hybrid_dense_weight: float = 0.7
    hybrid_sparse_weight: float = 0.3

    # RRF's rank-damping constant. Cormack et al. (2009)'s k=60 is the
    # textbook default, but it is WRONG here, not a matter of taste -- it was
    # measured to interact badly with two OTHER constants on this corpus.
    # The dense arm saturates hybrid_dense_pool (200) on all 30 golden-set
    # positives, so at k=60 a sparse-arm rank-1 chunk scores w_sparse/(k+1) =
    # 0.3/61 = 0.00492, which ties a dense chunk around rank ~82 -- past the
    # max_context_chunks (60) budget. At the shipped 0.7/0.3 weights and that
    # budget, k=60 keeps the sparse arm mathematically incapable of entering
    # the budget: measured as rescued=0 at every k=60 sweep point AT THOSE
    # WEIGHTS (other swept weights, e.g. 0.6/0.4 and 0.5/0.5, DO reach
    # rescued=2 at k=60 -- see the sweep table in evals/retrieval/README.md;
    # this scoping is about the shipped weights, not k=60 in general).
    #
    # The admission inequality is w_sparse*(k + max_context_chunks) >
    # w_dense*(k + 1). At 0.7/0.3 and max_context_chunks=60 that is
    # 0.3(k+60) > 0.7(k+1) => 17.3 > 0.4k => k < 43.25, i.e. the largest
    # usable integer k is 43. The sweep (rescued=2 at k=30, rescued=0 at
    # k=60) is CONSISTENT with that crossover but does not by itself pin it
    # -- the arithmetic above does. k=30 keeps 13 ranks of margin under that
    # ceiling, not "around k≈35".
    # Measured effect (0.7/0.3, k=30 vs k=60): recall@60 0.87 -> 0.93, MRR
    # 0.527 -> 0.562, survival@cut unchanged at 1.00, and 2 of the 4
    # rescue-eligible cases are recovered by genuine sparse-only admissions
    # (d_rank=None). See "Measured — 2026-08-15" in evals/retrieval/README.md.
    hybrid_rrf_k: int = 30

    # Per-arm candidate bounds. The dense pool is generous because the dense
    # arm is already gated by an absolute distance cutoff; the sparse pool IS
    # the sparse arm's entire admission rule, since ts_rank_cd has no
    # cross-query-comparable magnitude to threshold on.
    hybrid_dense_pool: int = 200
    hybrid_sparse_pool: int = 100

    # HNSW query-time settings, applied with SET LOCAL before every dense
    # candidate query (`chat_service._hnsw_settings_sql`). The dense arm asks
    # the index for `hybrid_dense_pool` rows inside a project/paper filter;
    # a plain HNSW scan stops at ef_search candidates and returns fewer rows
    # than exact search when the filter discards most of them. The iterative
    # scan (relaxed_order) keeps walking the graph until the LIMIT is met or
    # `hnsw_max_scan_tuples` tuples were visited. ef_search is
    # max(hnsw_ef_search, pool), clamped to pgvector's maximum of 1000.
    #
    # 600 is MEASURED (evals/retrieval/README.md, "Measured -- 2026-10-27
    # (HNSW vs exact)"): `run_eval --exact` over the 90 golden-set positives
    # on the 2,024-paper project. At 200, exact search found 3 answers that
    # HNSW's 200-row dense pool lost; at 400, 2; at 600, none. That costs
    # about 8 ms per dense query over 200 (p50 20.6 ms vs 12.2 ms), and exact
    # search costs about 380 ms.
    hnsw_ef_search: int = 600
    hnsw_max_scan_tuples: int = 100_000

    # Background bm25s rebuilds (services/bm25_scheduler.py). A project is
    # rebuilt once it has had no chunk change for `bm25_quiet_period_s`; the
    # scheduler looks every `bm25_tick_s`. Each project's directory under
    # `bm25_index_dir` keeps its current and previous version; any other
    # version is deleted once it is older than `bm25_gc_grace_s`. Off under
    # test (sqlite has no advisory locks) and on any non-Postgres database.
    bm25_scheduler_enabled: bool = True
    bm25_index_dir: str = "/data/bm25"
    bm25_quiet_period_s: int = 60
    bm25_tick_s: int = 20
    bm25_gc_grace_s: int = 600
    bm25_build_timeout_s: int = 1800
    # Which engine serves the hybrid path's LEXICAL arm. "postgres" is the
    # `tsv` arm inside the one hybrid SQL statement; "bm25s" runs plan 2's
    # dense-only scan and ranks the lexical arm from the project's bm25s
    # index (services/bm25_store.py), dense-only while no index exists.
    # The dev compose file runs bm25s with 0.5/0.5 weights and rrf_k 60 (since
    # 2026-12-20); this default and the prod compose file stay "postgres".
    sparse_backend: Literal["postgres", "bm25s"] = "postgres"

    # Single-paper cut under hybrid. Replaces intra_paper_delta, which is a
    # distance-space rule (best + delta) and has no meaning against a fused
    # rank. TUNED BY THE SWEEP -- see the measured block in
    # evals/retrieval/README.md before changing it.
    intra_paper_rank_window: int = 30

    # Hard ceiling on chunks sent to the chat model in one turn.
    #
    # The retrieval budget must be a function of the CONTEXT WINDOW, never of
    # library size. Per-paper allocation made it the latter: measured on a
    # 100-paper library, one turn retrieved 191 chunks ≈ 118.5k tokens and
    # every question died on `context_length_exceeded` before the model saw a
    # word. 60 chunks × ~384 words ≈ 30k tokens, which leaves ample room on a
    # 1M-token window for the system prompt, conversation history and the
    # answer itself.
    #
    # Raised 40 → 60 on 2026-08-11 as SLACK, not a fix. Measured on the live
    # corpus: asked "What reward function does the RL planner use?", the chunk
    # holding the intended paper's reward table ranked 53rd globally, because
    # 40 chunks from 18 other UAV-RL papers sat closer in embedding space. The
    # ranking is what is wrong; a larger budget only buys room around it, and
    # the same chunk sits at rank 771 under a different phrasing of the same
    # question. Hybrid lexical + dense ranking is the actual fix — do not read
    # this number as having solved anything.
    max_context_chunks: int = 60

    # ── Rerank (chat path) ───────────────────────────────────────────────
    # A relevance pass over the FUSED candidates, before the budget cut. The
    # defaults here are the Cohere setup; every compose file runs Jev instead
    # (RERANK_PROVIDER=jev, RERANK_CANDIDATES=150, JEV_BATCH_SIZE=50). It can
    # only reorder: it never reopens the distance gate, never touches the
    # guaranteed tail rows, and fails open to the fused order (both clients
    # return None for every failure, including a missing key). Kill switch,
    # mirroring `hybrid_retrieval`.
    #
    # ON by explicit operator decision (2026-09-07) against its own
    # measurement. Measured the same day on the 100-paper corpus: the stage
    # moved 0/30 answers into the budget and 0/30 out of it, on BOTH
    # harnesses, and every mention-side representation figure is identical
    # to the arm without it. What it buys is ORDERING -- global MRR 0.528 ->
    # 0.643 -- so the answering chunk sits higher in the excerpt catalog and
    # takes a lower citation number.
    #
    # Read the zero with its caveat: the budget is 60 of 100 scored
    # candidates, so a rescue needed a chunk at fused rank 61-100 promoted
    # past 40 competitors, and the four cases that miss have no satisfying
    # chunk in their top-60 at all. The experiment had little room to show
    # an effect. Raising `rerank_candidates` or measuring at a smaller k
    # would give it room; neither has been run.
    # See evals/retrieval/README.md, "Measured — 2026-09-07".
    rerank_enabled: bool = True
    # Documents sent to the reranker per turn. MUST exceed `max_context_chunks`
    # or the stage cannot change selection at all: the budget cut happens
    # after it, so a candidate list of 60 reranked down to 60 reorders the
    # same chunks the fusion had already chosen. The hybrid query already
    # returns ~200 dense + 100 sparse candidates and discards everything
    # past the budget, so this spends a surplus that already exists rather
    # than widening any pool.
    rerank_candidates: int = 100
    # Which model the rerank stage calls when `rerank_enabled`. "jev" is
    # TypeSafe Jev through OpenRouter (`app/services/jev_reranker.py`), one
    # yes/no relevance question per chunk. On the top 150 in batches of 50 it
    # beats Cohere on recall, MRR, latency and cost: evals/retrieval/README.md,
    # "Measured — 2026-11-07".
    rerank_provider: Literal["cohere", "jev"] = "cohere"
    # "jev" scores EVERY fused candidate (the dense ∪ sparse union, ~250–300
    # chunks) with Jev and orders by that score; RRF's order survives only as
    # the fail-open fallback. Runs before the rerank stage. ~3x the Jev calls
    # of the rerank stage, so it is the latency-heavy arm.
    fusion_mode: Literal["rrf", "jev"] = "rrf"
    # Opt-in admission cutoff on the LAST scoring stage (the reranker, else
    # the Jev fusion scorer): candidates scored below it, and every unscored
    # one, are dropped before the budget, so an off_topic question can reach
    # the model with no excerpts and be refused. None = off (order only).
    # The scale is the provider's own. Measured 2026-10-15 for Jev noul over
    # every candidate (`evals/retrieval/score_cutoff.py`, 51 cases): 0.3 kept
    # answer recall at 0.72 and left 58% of off_topic questions with nothing;
    # 0.5 cost one question for 75%. Batched scores sit on another scale: 0.45
    # for the top 150 in batches of 50 (2026-11-07). Left off because a
    # single-paper scope has no guaranteed rows, so a cutoff can empty an
    # @-mentioned paper and send the turn to the whole library; unmeasured.
    rerank_min_score: float | None = Field(default=None, ge=0.0, le=1.0)
    # Paper summaries through OpenRouter, on their OWN client: never the
    # ProviderPool, which injects the chat model and rotates on quota. The
    # chain is sent as OpenRouter's `models` list; a 200 that fails the schema
    # or stops on `length` does not fall through there, so the client retries
    # from the model after the one that served. Empty key = summaries fall
    # back to the abstract; never a startup failure.
    summary_base_url: str = "https://openrouter.ai/api/v1"
    summary_api_key: str = ""
    summary_models: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "deepseek/deepseek-v4.1-flash",
            "deepseek/deepseek-v4.1-flash-1017",
            "anthropic/claude-haiku-5.5",
        ]
    )
    paper_summary_max_tokens: int = 4000
    paper_summary_max_keywords: int = 120
    # The largest paper in the eval project is 459k chars.
    paper_summary_input_chars: int = 600_000
    # Per HTTP call. A stalled call must not hold the summary task for long;
    # the client also caps SDK retries at 2 (OpenRouter falls back itself).
    paper_summary_timeout_s: float = Field(default=180.0, gt=0)
    # Backfill via OpenRouter's batch API: the normal slug (`:batch` slugs are
    # rejected on chat/completions), pinned to one provider.
    summary_batch_model: str = "deepseek/deepseek-v4.1-flash"
    summary_batch_provider: str = "sail-research"
    summary_batch_chunk: int = 200
    # Jev through OpenRouter's TypeSafe-compatible endpoint. NOT
    # /chat/completions: OpenRouter rejects a decisions model there with 400.
    # Empty key = both Jev stages are off (logged once at construction).
    decisions_api_key: str = ""
    decisions_base_url: str = "https://openrouter.ai/api/v1/systemone"
    # An alias that moves when TypeSafe ships a version. Pin a versioned id
    # (the response's `model` field names it) before trusting absolute scores.
    jev_model: str = "~typesafe/jev-latest"
    jev_question: Literal["noul", "score"] = "noul"
    # Requests in flight per rerank call. OpenRouter lists 80 req/s for Jev.
    jev_concurrency: int = Field(default=16, ge=1)
    # Jev's allowed rate on OpenRouter. Every Jev request in the process (the
    # reranker, the fusion scorer, the eval judge) waits on one pacer at this
    # rate (`app/services/request_pacer.py`); concurrency alone bounds requests
    # in flight, not per second, and two rerank calls at once went over it.
    jev_rate_limit_per_s: float = Field(default=80.0, gt=0)
    jev_timeout_s: float = Field(default=10.0, gt=0)
    # Wall-clock bound on one whole rerank call (all documents, all retries).
    # Past it the call fails open to the incoming order.
    jev_deadline_s: float = Field(default=60.0, gt=0)
    # Passages per Jev request. 1 = one request per chunk (the measured
    # default). >1 sends that many passages in one request with one question
    # each, split into even batches. Measured 2026-11-07 at 50 on the RRF top
    # 150: same recall@60 and MRR, ~6x lower latency, ~40% lower cost, but
    # scores shift with batch context (Spearman 0.76), so RERANK_MIN_SCORE
    # must be re-measured for the batch size in use. Capped at 50: a batch of
    # 50 two-thousand-char passages used 26.9k of Jev's 32k state tokens.
    jev_batch_size: int = Field(default=1, ge=1, le=50)

    # Chunks each MENTIONED paper is guaranteed before the rest of the budget
    # fills by distance.
    #
    # This exists because the USER named the papers. Plain global top-k inside
    # a scope is the right policy when an algorithm chose that scope — cosine
    # similarity spreads a global query across papers by itself. It is the
    # wrong policy for an explicit instruction: "compare @A and @B" can
    # legitimately rank 60 chunks of A above the first chunk of B, and
    # answering with nothing from B reads as ignoring what the user asked for.
    #
    # Small on purpose. The floor is a REPRESENTATION guarantee, not an
    # allocation: relevance still decides everything above it.
    mention_per_paper_floor: int = 5

    # Most papers one QUESTION may name before the resolver drops its whole
    # result and lets retrieval run globally (`paper_resolver._capped`).
    #
    # NOT a retrieval budget and not a truncation point — an over-large
    # resolution is DISCARDED, because answering about an arbitrary subset of
    # the papers the user named is worse than searching everything. So this
    # number is "how many papers a sentence can plausibly name outright",
    # nothing more.
    #
    # 3, well under the mention cap of 10 (`ChatRequest.mentioned_paper_ids`),
    # and deliberately so: an `@` mention is an explicit act of picking, while
    # a resolution is inferred from syntax the user did not intend as markup.
    # Four or more titles matched out of one sentence is far more likely a
    # library of near-identical titles colliding than a genuine four-way
    # comparison, and falling through costs only a wider search.
    max_resolved_papers: int = 3

    # Output budget for one chat answer. PROVIDER-SPECIFIC, like the
    # similarity threshold above — re-measure when LLM_MODEL changes.
    #
    # Reasoning models bill their thinking against `max_tokens` on the
    # OpenAI-compatible endpoint, and the charge does not appear in
    # `completion_tokens` — only in `total_tokens`. Measured on
    # gemini-3.6-flash: of a 2000-token budget, 1,921 went to thinking and 75
    # to the answer, so every reply stopped mid-sentence with
    # finish_reason=length. Thinking cannot be capped from this endpoint —
    # `reasoning_effort` is silently ignored and `thinking_config` is
    # rejected with a 400 — so the only lever is a larger budget. 6000 covers
    # the ~2.3k worst-case thinking observed plus a full answer.
    #
    # Lower it for a non-reasoning model on a tight per-request tier (Groq
    # free caps a single request at 12k TPM, and the papers block already
    # takes ~5.5k of that at 100 papers).
    chat_answer_max_tokens: int = 6000

    # How much of the conversation one turn resends, in characters (about
    # 10k tokens). The newest whole messages that fit are kept; older ones
    # reach the model only as semantic history hits. Without a cap every turn
    # resent the whole conversation, so cost grew with its length until the
    # request no longer fitted the context window. A budget, not a measured
    # optimum.
    chat_history_max_chars: int = Field(default=40_000, ge=0)

    # `reasoning_effort` for OpenAI's reasoning models (gpt-5 family, o-series);
    # ignored for every other model (`app/llm/params.py`). Empty = not sent,
    # i.e. OpenAI's default ("medium"). Their thinking is billed as OUTPUT and
    # shares the max-tokens budgets above and below, so this is both the cost
    # lever and the truncation guard: "low" or "minimal" for this app's
    # answer-from-excerpts work.
    llm_reasoning_effort: str = ""

    # Output budget for one query reformulation. PROVIDER-SPECIFIC for the
    # same reason as chat_answer_max_tokens above: the output is a single
    # short string, so 600 would be ample on gpt-4.1-mini — but a reasoning
    # model spends ~1,900 tokens thinking before emitting a character and
    # would truncate the call outright, exactly as it truncated chat answers.
    # max_tokens is a cap, not a charge, so a generous default costs nothing
    # on a model that does not think.
    query_reformulator_max_tokens: int = 3000

    # Output budget for one scope-widening decision. PROVIDER-SPECIFIC for the
    # same reason as chat_answer_max_tokens and query_reformulator_max_tokens
    # above: the answer is a single boolean JSON field, so the budget is not
    # about answer length — it is headroom for reasoning models that bill
    # invisible thinking tokens against this same budget. Measured on
    # gemini-3.6-flash: ~1,900 tokens went to thinking before a single answer
    # token (see chat_answer_max_tokens). At the old budget of 200, a reasoning
    # model would truncate outright (finish_reason=length), parse_structured
    # would raise, the agent would fail-open to widen=False forever, and the
    # feature would be silently disabled with no error anywhere. 3000 is the
    # same as query_reformulator because the answer size is similarly trivial
    # on non-reasoning models. max_tokens is a cap, not a charge, so a
    # generous default costs nothing on a model that does not think.
    scope_widener_max_tokens: int = 3000

    # Abuse limits (decision D3): anonymous per-IP quotas + a global daily
    # cap; the owner API key (X-API-Key header) bypasses both. The cap is
    # the real DoS backstop for the Groq quota.
    owner_api_key: str | None = None
    # Authentication. "dev" is the seeded-user seam (X-Dev-User-Id in
    # ENVIRONMENT=dev); "supabase" verifies Supabase Auth access tokens against
    # the project's JWKS (app/core/supabase_auth.py). The public demo runs
    # "supabase"; everything else keeps "dev".
    auth_mode: Literal["dev", "supabase"] = "dev"
    supabase_url: str = ""
    # Opt-in prod guard: when true, ENVIRONMENT=prod refuses AUTH_MODE=dev.
    # Opt-in so the local prod smoke test (no Supabase) still boots.
    require_auth: bool = False
    # Backstop on account creation in supabase mode; 0 = no cap. Signups are
    # off in the demo's Supabase project, so this only fires if they are
    # switched on by mistake.
    demo_max_users: int = Field(default=0, ge=0)
    # Whether a verified email may MOVE an account that is already bound to a
    # different Supabase subject onto the new one. Off by default: an email
    # match alone proves only that some token carries that address, and if
    # the Supabase project ever lets a user hold an address it has not
    # verified, moving the binding hands them the victim's data. Turn it on
    # only for a project where the operator alone creates users, to relink a
    # client deleted and re-invited (who arrives with a new `sub`).
    auth_relink_by_email: bool = False
    # Feature switches. All on by default; the public demo turns them off and
    # a switched-off route answers 404 exactly as an unmounted one would
    # (app/core/features.py). Keeping the routes mounted is what keeps the
    # demo branch free of backend diffs.
    feature_latex: bool = True
    feature_research: bool = True
    feature_paper_url: bool = True
    feature_sharing: bool = True
    feature_manual_papers: bool = True
    # Per-user limits, counted from the DB (app/services/usage_service.py).
    # 0 = off, and a negative value fails validation rather than acting as on.
    # The day window starts at 00:00 UTC.
    user_max_papers: int = Field(default=0, ge=0)
    user_chat_turns_per_day: int = Field(default=0, ge=0)
    user_llm_assists_per_day: int = Field(default=0, ge=0)
    user_ingests_per_day: int = Field(default=0, ge=0)
    global_chat_turns_per_day: int = Field(default=0, ge=0)
    rate_limit_runs: str = "3/hour;10/day"  # per-IP, POST /v1/research
    rate_limit_reads: str = "120/minute"  # per-IP, GETs + SSE connects
    # Groq free tier allows 100k tokens/day and a measured full run costs
    # ~12.5k — 10 caps the day at ~light-overdraft, with cancelled/degraded
    # runs costing less. Raise only alongside a paid tier.
    global_daily_run_cap: int = 10

    database_url: str = "sqlite+aiosqlite:///./researcherx.db"
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )
    log_level: str = "INFO"

    # Groq free tier allows ~30 req/min and one run is 1 (planner) + N
    # (searchers) + N–3N (validations) + 1 (synth) + 1 (critic) requests —
    # keep concurrency modest so a run stays inside the quota.
    max_parallel_searchers: int = 3

    # Planner validates each searcher finding and retries with a revised query
    # if invalid (off-topic / empty / unhelpful). Cap retries so a hopeless
    # sub-query can't burn latency forever; after the cap, the best attempt is
    # accepted and marked degraded. attempts = 1 initial + max_search_retries.
    max_search_retries: int = 2

    # The sandboxed LaTeX compile service (see the latex-compiler/ image).
    # A URL rather than a hardcoded host so the prod compose file can point
    # at the same service under a different project name.
    latex_compiler_url: str = "http://latex-compiler:8080"
    # Client-side ceiling. Deliberately LONGER than the compiler's own 30s
    # compile timeout: the service returns a clean "exceeded 30s" log, and a
    # client that gave up first would replace that useful message with a
    # generic connection error.
    latex_compile_timeout: int = 60

    # Compiled-artifact cache bounds. IN-PROCESS MEMORY, which is only valid
    # because uvicorn runs a single worker (see security.py's docstring for
    # the same dependency). Both bounds apply: a PDF is comfortably over a
    # megabyte, so an entry count alone does not bound memory.
    latex_cache_entries: int = 32
    latex_cache_bytes: int = 256 * 1024 * 1024

    # Ceiling on compiles running at once, enforced by a module-level
    # asyncio.Semaphore in latex_compiler.py -- meaningful ONLY because
    # uvicorn runs a single worker, the same invariant the event bus, the
    # rate limiter and the cache above already depend on. Each compile
    # spawns latexmk plus an engine (roughly 4 processes) inside a
    # container whose `pids_limit` is 64; ~20 concurrent compiles exhausts
    # that budget and every later compile fails to fork, for every user,
    # not just whoever caused it. 8 concurrent * ~4 processes = ~32,
    # leaving comfortable headroom under 64 for latexmk's own transient
    # children and zombie reaping. Requests beyond the limit QUEUE rather
    # than being rejected: compiles are normally sub-second, and pid
    # exhaustion is neither self-limiting nor confined to the request that
    # caused it, so queueing is the safer default over a 429.
    latex_max_concurrent_compiles: int = 8

    # Ceiling on archive PARSES running at once, enforced by a module-level
    # asyncio.Semaphore in api/v1/latex_files.py -- same loop-bound-on-first-
    # use caveat as `_compile_semaphore` above, same single-worker
    # precondition. `zipfile.ZipFile(...).infolist()` materialises the WHOLE
    # central directory into ZipInfo objects before the entry-count guard can
    # reject an oversized archive: measured at 8.1s / 152MB peak RSS for a
    # 24MB archive of 270,000 empty entries (under the 25MB body cap, so the
    # streaming byte counter never fires either). The parse itself runs in a
    # threadpool so it cannot block the event loop, but a threadpool alone
    # still lets N parses each hold ~152MB at once -- this bounds how many
    # run concurrently.
    latex_max_concurrent_imports: int = 4

    # Per-document tree bounds. Postgres holds the blobs (no object store in
    # this stack), so the cap is a deliberate trade: 25MB covers a normal
    # paper with a dozen figures and keeps every pg_dump a sane size. It is
    # NOT a guess about what LaTeX needs -- raising it means re-measuring the
    # compile container, whose /tmp is a tmpfs charged against mem_limit: 2g.
    latex_project_max_bytes: int = 25 * 1024 * 1024
    latex_file_max_bytes: int = 10 * 1024 * 1024
    # A real project is tens of files. The bound exists so a hostile archive
    # cannot make the tree endpoint or the editor sidebar the slow part.
    latex_max_files: int = 2000

    # The biggest PDF a paper may carry, for BOTH an upload we store and a
    # link we fetch. Caddy caps `/v1/*` at 64MB and paper ingest was
    # deliberately unbounded below that -- fine while the bytes were a
    # transient buffer, but storing them turns "unbounded" into a storage
    # commitment, and a fetched response is attacker-influenced either way.
    paper_pdf_max_bytes: int = 30 * 1024 * 1024

    # The plan/commit parking spot for an import (services/latex_staging.py).
    # Bounded three ways because it holds whole archives in memory: 8 pending
    # imports, 100MB total, 30 minutes each. In-process, so single-worker
    # only -- see that module's docstring.
    #
    # The TTL is the time a user has between clicking Import and confirming
    # the conflict dialog, NOT a machine-to-machine timeout. It was 600s and
    # that measured too short in real use: reading a conflict list and typing
    # replacement names for a real project ran past it, and the reward for
    # deliberating was having to pick the file again. The cost of the longer
    # window is memory (bounded by the other two settings), so it buys
    # patience cheaply.
    latex_staging_ttl_s: int = 1800
    latex_staging_entries: int = 8
    latex_staging_bytes: int = 100 * 1024 * 1024

    # ── Local RAG (app/local_rag) ────────────────────────────────────────
    # The simplified, database-free retrieval system: dense + BM25 fused by
    # RRF, then a Cohere rerank. Its constants live in
    # `app.local_rag.search.SearchParams` rather than here, because they are
    # the parameters of one pipeline rather than app-wide policy; only the
    # credentials and the index location need the environment.
    #
    # An empty COHERE_API_KEY is a supported state, not a misconfiguration:
    # the reranker is skipped and retrieval degrades to the fused order.
    # These two are SHARED with the chat path's rerank stage (see
    # `rerank_enabled` above); the index location below is local_rag's alone.
    cohere_api_key: str = ""
    cohere_rerank_model: str = "rerank-v3.5"
    # Retries on 429 / 5xx / transport errors before failing open. The
    # defaults keep a chat turn's worst case near 2s of waiting. A trial key
    # is limited per MINUTE, which those waits cannot outlast: the
    # groundedness runs of 2026-10-15 lost 11 and 15 of ~76 rerank calls per
    # arm-B run to 429, silently measuring RRF order. Eval runs raise both
    # (e.g. COHERE_RETRIES=6, COHERE_MAX_RETRY_WAIT_S=30); a chat turn should not.
    cohere_retries: int = Field(default=2, ge=0)
    cohere_max_retry_wait_s: float = Field(default=2.0, ge=0)
    local_rag_dir: str = "./data/local_rag"

    # ── Tracing (app/core/observability.py) ──────────────────────────────
    # OpenTelemetry spans for the RAG pipeline, exported over OTLP/HTTP to
    # Langfuse. OFF unless BOTH keys are set: an empty key is the supported
    # "no tracing" state, not a misconfiguration. EU cloud by default; the US
    # region is https://us.cloud.langfuse.com.
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"
    # Prompts, excerpts and answers on the spans. They leave the box for
    # Langfuse, and they are the user's paper text; False keeps timings,
    # models, token counts and ids only.
    langfuse_capture_content: bool = True

    @field_validator("cors_origins", "summary_models", mode="before")
    @classmethod
    def _split_csv(cls, v: object) -> object:
        if isinstance(v, str):
            return [o.strip() for o in v.split(",") if o.strip()]
        return v

    @model_validator(mode="after")
    def _check_auth_mode(self) -> "Settings":
        if self.auth_mode == "supabase" and not self.supabase_url:
            raise ValueError("AUTH_MODE=supabase requires SUPABASE_URL")
        return self

    @model_validator(mode="after")
    def _check_jev_stages(self) -> "Settings":
        if self.fusion_mode == "jev" and self.rerank_enabled and self.rerank_provider == "jev":
            raise ValueError(
                "FUSION_MODE=jev with RERANK_PROVIDER=jev scores every pair twice; "
                "use RERANK_PROVIDER=cohere (arm E2) or RERANK_ENABLED=false (arm E)"
            )
        return self

    @model_validator(mode="after")
    def _check_intra_paper_relationship(self) -> "Settings":
        """Guards for the single-paper scope constants (see the "single-paper
        scope" block above), and now also for the hybrid retrieval constants
        (see the "Hybrid retrieval" block above) for the same reason.
        Construction-time, not on the prod-only validate_for_environment()
        gate below, because a bad value here is NOT prod-only: the delta
        sweep documented in evals/retrieval/README.md sets `INTRA_PAPER_DELTA`
        as a DEV env override (`docker compose exec -T -e INTRA_PAPER_DELTA=$d`),
        which never reaches validate_for_environment() (it returns immediately
        unless ENVIRONMENT=prod) — a mistyped sweep point used to surface
        only as `survival@cut 0.00` with no diagnostic. The hybrid sweep runs
        the same way (`docker compose exec -e` overrides), so a mistyped
        hybrid weight or rank window would fail just as silently without
        these checks. The shipped defaults (delta 0.20, ceiling 0.85 against
        threshold 0.75, dense/sparse weights 0.7/0.3, rrf_k 30, pools 200/100,
        rank window 30) pass all checks below, so this never blocks a normal
        dev or test boot.
        """
        if self.intra_paper_delta < 0:
            raise ValueError(
                "INTRA_PAPER_DELTA is negative (keep_within_paper returns 0, "
                "emptying every single-paper retrieval -- and a single-paper "
                "project has no untargeted scope to fall back to, so the "
                "model would answer ungrounded)"
            )
        if self.intra_paper_ceiling < self.similarity_threshold:
            raise ValueError(
                "INTRA_PAPER_CEILING is below SIMILARITY_THRESHOLD (single-paper "
                "scope would silently become STRICTER than global scope, the "
                "opposite of its purpose as a looser noise floor)"
            )
        if self.hybrid_dense_weight < 0 or self.hybrid_sparse_weight < 0:
            raise ValueError(
                "HYBRID_DENSE_WEIGHT/HYBRID_SPARSE_WEIGHT must be >= 0 "
                "(a negative weight makes one arm actively demote the chunks "
                "it ranks highest)"
            )
        if abs((self.hybrid_dense_weight + self.hybrid_sparse_weight) - 1.0) > 1e-9:
            raise ValueError(
                "HYBRID_DENSE_WEIGHT + HYBRID_SPARSE_WEIGHT must equal 1.0 "
                "(RRF is linear, so weights summing to anything else still "
                "'work' -- they silently rescale every fused score and the "
                "configured ratio is not the ratio that runs)"
            )
        if self.hybrid_rrf_k <= 0:
            raise ValueError(
                "HYBRID_RRF_K must be >= 1 (k=0 makes rank 1 worth 1/1 and "
                "rank 2 worth 1/2, so one arm's best chunk dominates the "
                "fusion; k < 0 divides by zero at rank |k|)"
            )
        if self.hybrid_dense_pool <= 0 or self.hybrid_sparse_pool <= 0:
            raise ValueError(
                "HYBRID_DENSE_POOL/HYBRID_SPARSE_POOL must be >= 1 "
                "(a pool of 0 silently disables that arm)"
            )
        if not 1 <= self.hnsw_ef_search <= 1000:
            raise ValueError(
                "HNSW_EF_SEARCH must be in [1, 1000] (pgvector rejects anything "
                "else, so every dense query's SET LOCAL would fail the turn)"
            )
        if self.hnsw_max_scan_tuples <= 0:
            raise ValueError(
                "HNSW_MAX_SCAN_TUPLES must be >= 1 (pgvector's minimum; the "
                "SET LOCAL before every dense query would fail the turn)"
            )
        if self.intra_paper_rank_window <= 0:
            raise ValueError(
                "INTRA_PAPER_RANK_WINDOW must be >= 1 (a window of 0 empties "
                "every single-paper retrieval, and a single-paper project has "
                "no untargeted scope to fall back to, so the model would "
                "answer ungrounded)"
            )
        return self

    def validate_for_environment(self) -> None:
        """Fail fast when prod boots on dev fallbacks. Called at startup.

        The code defaults exist so dev/tests boot keyless — silently running
        prod on them (no LLM key, sqlite) must be impossible. The single-paper
        scope constants (intra_paper_delta, intra_paper_ceiling) are NOT
        checked here — they are checked unconditionally in
        `_check_intra_paper_relationship` above, because that misconfiguration
        is not prod-only (see its docstring).
        """
        if self.environment != "prod":
            return
        problems = []
        if not self.llm_api_key:
            problems.append("LLM_API_KEY is empty")
        if self.database_url.startswith("sqlite"):
            problems.append("DATABASE_URL points at sqlite")
        if not self.owner_api_key:
            problems.append("OWNER_API_KEY is empty (required for quota bypass)")
        if not self.resolved_embedding_api_key:
            problems.append("EMBEDDING_API_KEY (or LLM_API_KEY fallback) is empty")
        embedding_host = self.embedding_base_url.lower()
        if "ollama" in embedding_host or "localhost" in embedding_host:
            problems.append(
                "EMBEDDING_BASE_URL points at a dev host "
                "(set EMBEDDING_BASE_URL to a hosted embedding endpoint)"
            )
        if self.require_auth and self.auth_mode != "supabase":
            problems.append("REQUIRE_AUTH is set but AUTH_MODE is not 'supabase'")
        if problems:
            raise RuntimeError(f"refusing to start with ENVIRONMENT=prod: {'; '.join(problems)}")

    @property
    def resolved_embedding_api_key(self) -> str:
        """Use dedicated embedding key or fall back to the LLM key."""
        return self.embedding_api_key or self.llm_api_key

    @property
    def supabase_issuer(self) -> str:
        return self.supabase_url.rstrip("/") + "/auth/v1"

    @property
    def supabase_jwks_url(self) -> str:
        return self.supabase_issuer + "/.well-known/jwks.json"

    @property
    def resolved_judge_base_url(self) -> str:
        """The eval judge's endpoint, or the LLM's if none is set."""
        return self.judge_base_url or self.llm_base_url

    @property
    def resolved_judge_api_key(self) -> str:
        """The eval judge's key, or the LLM's when the judge shares its endpoint.

        Refuses to fall back once JUDGE_BASE_URL points somewhere else:
        inheriting LLM_API_KEY there would send the OpenAI key to whatever
        host was configured — an OpenRouter endpoint, a colleague's proxy, a
        typo. A key is only ever reused for the endpoint it belongs to.
        """
        if self.judge_api_key:
            return self.judge_api_key
        if self.judge_base_url and self.judge_base_url != self.llm_base_url:
            raise RuntimeError(
                "JUDGE_BASE_URL is set to a different endpoint than LLM_BASE_URL but "
                "JUDGE_API_KEY is empty. Set JUDGE_API_KEY — falling back to LLM_API_KEY "
                "would send that key to the judge's host."
            )
        return self.llm_api_key


settings = Settings()  # type: ignore[call-arg]
