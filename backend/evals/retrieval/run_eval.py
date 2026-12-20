"""Retrieval eval harness — measures, never mutates.

Run:  docker compose exec -T backend python -m evals.retrieval.run_eval

The `-m` form is required: `pyproject.toml` packages only `app*`, so `evals` is
not installed and file-path invocation drops cwd from sys.path.

One query per case pulls EVERY chunk with its cosine distance; all scoring
happens in evals.retrieval.metrics, so the threshold sweep costs no extra queries.

SCOPE HERE IS AT MOST ONE PAPER. `_scope_to_paper` / `_scope_to_nearest_paper`
never assemble a multi-paper scope, so this module measures neither the
multi-mention SQL gate nor `apply_per_paper_floor` -- it does not import
`app.services.mention_ranker` at all. `evals.retrieval.mention_eval` is the
module that does; see "Measured -- 2026-08-18" in README.md.

CRITICAL, --hybrid mode: `metrics.Scored.distance` is `float | None` because a
sparse-only admission has no cosine distance. `_hybrid_chunks_for`'s raw
output must NEVER reach a distance-sorting code path (`simulate_retrieval`'s
default `presorted=False`, or any of best_satisfying_distance, noise_floor,
sweep, separating_threshold/diagnose_separation) — those keep consuming the
DENSE arm exclusively, via plain `_chunks_for`. The hybrid arm may only feed
`recall_at_k` / `mean_reciprocal_rank` with `presorted=True` (structural, not
documentation — see `simulate_retrieval`'s docstring: it skips the sort
entirely rather than trusting a fabricated field), `rescued_count` /
`rescue_eligible_count` (which read `d_rank`/`s_rank`, never `.distance`), and
the targeted survival cut (`_hybrid_production_cut`, via
`keep_within_rank_window`, which never touches `.distance` either).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import TextClause, text

from app.core.config import settings
from app.db.session import SessionLocal
from app.local_rag.rerank import CohereReranker
from app.services.chat_service import (
    _EXACT_SCAN_SQL,
    _dense_only_sql,
    _dense_query,
    _hybrid_sql,
)
from app.services.embedding_service import EmbeddingService
from app.services.hybrid_ranker import SPARSE_TSQUERY_SQL, fuse_rrf, keep_within_rank_window
from app.services.intra_paper_ranker import keep_within_paper
from app.services.jev_reranker import JevReranker
from app.services.rerank_ranker import rank_candidates, rerank_items
from evals.retrieval.arms import (
    ARMS,
    ArmReranker,
    MemoReranker,
    needs,
    parse_arms,
    sparse_backend_refusal,
)
from evals.retrieval.bm25_arm import (
    Bm25Corpus,
    CorpusChunk,
    fuse_with_bm25,
    sparse_only_ranking,
    sparse_holds_answer,
    sparse_row_count,
)
from evals.retrieval.golden_set import Case, chunk_satisfies, load_golden_set
from evals.retrieval.per_kind import ARMS as PER_KIND_ARMS
from evals.retrieval.per_kind import (
    differing_id_sets,
    exact_vs_hnsw_by_kind,
    hnsw_misses,
    latency_summary,
    macro,
    per_kind_table,
)
from evals.retrieval.sweep import CaseRankings, build_rankings
from evals.retrieval.sweep import report as sweep_report
from evals.retrieval.metrics import (
    rerank_lost_count,
    rerank_rescued_count,
    THRESHOLDS,
    Scored,
    SeparationDiagnosis,
    best_satisfying_distance,
    diagnose_separation,
    first_satisfying_rank,
    leave_one_out_lo,
    mean_reciprocal_rank,
    noise_floor,
    order_statistic_risk,
    recall_at_k,
    recommended_point,
    rescue_eligible_count,
    rescued_count,
    separating_threshold,
    simulate_retrieval,
    sweep,
    topk_satisfying_distance,
)

_DEFAULT_SET = Path(__file__).parent / "golden_set.json"

# A printed separating threshold only drops the PROVISIONAL banner when
# there are enough cases on BOTH sides AND the margin clears the spread of
# the negatives that define it — see the "closed-form separating interval"
# section of main() and README.md's "Reading the output". `lo` is set by a
# single worst-case positive exactly as `hi` is set by a single closest
# negative, so the gate must check sample size on both sides, not just the
# negative one -- these numbers also match the ROBUST-finding text's own
# ">=20 positives, >=10 negatives" advice; the gate and the advice must
# agree, or the advice is telling users to reach a bar the code never checks.
_MIN_POSITIVES_FOR_CONFIDENCE = 20
_MIN_NEGATIVES_FOR_CONFIDENCE = 10

_MODEL_COUNTS_SQL = text("SELECT model, count(*) AS n FROM paper_chunk_embeddings GROUP BY model")

# The --bm25 arm's documents: every chunk the hybrid query could return for
# this project, at the configured model, read once per run. Ordered so the
# index is built identically on every run.
_CORPUS_SQL = text("""
    SELECT c.id AS chunk_id, c.paper_id, p.title AS paper_title, c.text, c.section_text
    FROM paper_chunk_embeddings c
    JOIN papers p ON p.id = c.paper_id
    WHERE c.model = :model
      AND p.project_id = :project_id
      AND p.status = 'ready'
    ORDER BY c.id
""")

# Mirrors chat_service._retrieve_paper_chunks: same <=> operator, same model
# filter, same project scoping, and since 2026-08-10 the same GLOBAL top-k —
# there is no per-paper ceiling in production to diverge from.
#
# `--project-id` is REQUIRED rather than defaulting to every project. There is
# no unscoped path in production, so an unscoped run here would report numbers
# production cannot produce: under a global top-k another project's chunks
# compete for the same budget, silently displacing the ones production would
# have retrieved. That was harmless under the old per-paper ceiling, where each
# paper held its own budget. There is no sensible default project, so the flag
# is required instead of guessed.
#
# ONE divergence remains (see README.md's "What it measures vs. what production
# does"): this embeds the golden-set question verbatim, while production
# reformulates through a QueryReformulatorAgent when the conversation has prior
# turns. For the single-turn golden set the two paths agree.
#
# This is the WHOLE-CORPUS dense ranking, not production's dense query: it has
# no LIMIT because `_positive_case_status` and the threshold sweep need every
# chunk. An HNSW scan could only cut it short, so `_chunks_for` always runs it
# with index scans off. Production's own dense shape is what the hybrid arm
# and `_dense_probe` run.
_SQL = text("""
    SELECT c.id AS chunk_id,
           c.paper_id AS paper_id,
           p.title AS paper_title,
           c.text AS chunk_text,
           (c.embedding <=> CAST(:qvec AS halfvec(768))) AS distance
    FROM paper_chunk_embeddings c
    JOIN papers p ON p.id = c.paper_id
    WHERE c.model = :model
      AND p.project_id = :project_id
      AND p.status = 'ready'
    ORDER BY distance ASC
""")


# The sparse arm here uses SPARSE_TSQUERY_SQL (OR of lexemes), a CANDIDATE
# measured by this harness, not production: chat_service still runs the
# AND-ed websearch_to_tsquery, so this arm differs from production on
# purpose.
#
# Everything else IS production's query: `chat_service._hybrid_sql`, imported,
# with its `scope` CTE fed the project's ready paper ids (or one paper's id in
# targeted mode) and run through `chat_service._dense_query`, so the dense arm
# takes production's own scan -- HNSW plus the `SET LOCAL`s and the short-scan
# exact fallback for the whole project, the exact scan for an explicit scope.
# Ranking stops at the ranks here too -- fusion, the budget, and the
# single-paper cut all stay in Python and are IMPORTED from
# app.services.hybrid_ranker, never reimplemented.
#
# Targeted mode scopes to ONE paper rather than filtering the project-wide
# result. This is not an optimization -- it is required for correctness.
# Production issues the hybrid query already scoped to `paper_infos`, so when
# scope is a single paper (a single `@` mention, or a single-paper project),
# THAT paper gets the entire `dense_pool`/`sparse_pool` to itself and its
# d_rank/s_rank are computed against only its own chunks. Filtering the
# project-wide result down to one paper post-hoc would instead have that
# paper compete with every other for the same pools, which changes both which
# chunks are admitted and their fused rank -- not what production computes.
# `:threshold` is also bound differently by the caller there: targeted mode
# always passes `intra_paper_ceiling`, matching
# `chat_service._retrieve_paper_chunks`'s `single_paper` branch, never
# `similarity_threshold` (see `_hybrid_chunks_for`'s `threshold` parameter).
def _hybrid_candidate_sql(exact: bool) -> TextClause:
    return _hybrid_sql(exact, tsquery_sql=SPARSE_TSQUERY_SQL)


# The project's ready papers: production's whole-project scope, and the
# titles the golden set's paper predicate reads. Read once per run.
_READY_PAPERS_SQL = text("""
    SELECT id, title FROM papers
    WHERE project_id = :project_id AND status = 'ready'
    ORDER BY id
""")


@dataclass(frozen=True)
class _Project:
    project_id: str
    ready_ids: tuple[str, ...]
    titles: dict[str, str]


async def _load_project(db, project_id: str) -> _Project:
    rows = (await db.execute(_READY_PAPERS_SQL, {"project_id": project_id})).fetchall()
    return _Project(
        project_id=project_id,
        ready_ids=tuple(r.id for r in rows),
        titles={r.id: r.title for r in rows},
    )


async def _fresh_transaction(db) -> None:
    """End the open transaction before a dense query.

    Every case runs on one session, and SET LOCAL lasts until the transaction
    ends: without this an exact query's `enable_indexscan = off` would
    silently turn the next HNSW query exact too. The harness never writes, so
    rolling back loses nothing."""
    await db.rollback()


_embeddings: dict[str, list[float]] = {}


async def _embed(svc: EmbeddingService, question: str) -> list[float]:
    """One embedding call per question per run, however many arms read it."""
    if question not in _embeddings:
        _embeddings[question] = await svc.embed(question, task_type="RETRIEVAL_QUERY")
    return _embeddings[question]


def _vec(embedding: list[float]) -> str:
    return "[" + ",".join(str(x) for x in embedding) + "]"


def _positive_int(raw: str) -> int:
    """argparse type for --k: must be a positive integer.

    `simulate_retrieval`'s `[:k]` silently accepts k <= 0 (an empty result),
    which would make every case an automatic miss and read as a retrieval
    failure instead of the usage error it actually is.
    """
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"--k must be >= 1, got {value}")
    return value


def _model_mismatch_message(counts: dict[str, int], target_model: str) -> str | None:
    """None if `target_model` has at least one chunk (or the corpus is
    entirely empty — the per-case "corpus: 0 chunks" note already covers
    that clearly enough on its own). Otherwise a message naming which
    model(s) DO have chunks, so a real embedding-model/index mismatch reads
    as what it is instead of misdirecting every single case to "no paper
    matching ..." — the papers are there; the configured model's embeddings
    are not.
    """
    if not counts or counts.get(target_model, 0) > 0:
        return None
    other = ", ".join(f"{m!r} ({n})" for m, n in sorted(counts.items()))
    return (
        f"no chunk embeddings found for model {target_model!r}. Papers exist; "
        f"embeddings exist only for: {other}. Check EMBEDDING_MODEL, or re-index "
        "the library for this model."
    )


def _positive_case_status(case: Case, chunks: list[Scored]) -> str | None:
    """None if `case` is winnable in this corpus; otherwise a reason to route
    it to `errors` instead of `positives`.

    Both causes here are golden-set problems, not retrieval failures: either
    the paper itself is gone (drift), or — subtler — the paper is still
    there but no chunk in the ENTIRE corpus contains the expected
    substring(s). `best_satisfying_distance` returning None proves that
    outright: `chunks` already holds every chunk in the corpus for this
    query (the SQL has no LIMIT), so there is nowhere else to look. Scoring
    that case as a plain retrieval miss would silently drag recall down for
    a golden-set defect instead of flagging it.
    """
    if not any(case.paper_title_contains.lower() in c.paper_title.lower() for c in chunks):
        return f"no paper matching {case.paper_title_contains!r}"
    if best_satisfying_distance(case, chunks) is None:
        return (
            f"paper matching {case.paper_title_contains!r} found, but no chunk in the "
            f"corpus contains {list(case.expect_substrings)!r}"
        )
    return None


def _is_provisional(n_pos: int, n_neg: int, margin: float, neg_spread: float) -> bool:
    """Whether a found separating interval must print PROVISIONAL rather
    than an unqualified SEPARATION FOUND.

    Gates on sample size on BOTH sides, not just negatives: `lo` is set by a
    single worst-case positive exactly as `hi` is set by a single closest
    negative, so a golden set with plenty of negatives but only 1-2
    positives is exactly as fragile as one with plenty of positives but too
    few negatives — an unqualified verdict from either shape rests on a
    single witness. `_MIN_POSITIVES_FOR_CONFIDENCE` /
    `_MIN_NEGATIVES_FOR_CONFIDENCE` also match the numbers the ROBUST-finding
    text recommends widening to; the gate and the advice must agree, or the
    advice is telling users to reach a bar the code doesn't check.
    """
    return not (
        n_pos >= _MIN_POSITIVES_FOR_CONFIDENCE
        and n_neg >= _MIN_NEGATIVES_FOR_CONFIDENCE
        and margin > neg_spread
    )


def _off_topic_acceptance_rate(negatives: list[list[Scored]], threshold: float) -> float | None:
    """Fraction of off_topic cases where at least one retrieved chunk beats
    `threshold` — the ROBUST FINDING's number.

    None when there is nothing to measure: no off_topic cases at all, or
    every one of them returned zero chunks. `bool(negatives)` is NOT a safe
    test for that: the shape `[[], [], []]` (one empty list per off_topic
    case, e.g. from an empty `paper_chunk_embeddings` table) is truthy, so a
    naive `if negatives:` would compute `0 accepted / 3 = 0.0` and report
    "accepts 0% of off-topic questions" — the exact INVERSE of the true,
    unmeasured situation. Use `any(negatives)`, exactly like `usable_negatives`
    in `main()` and `sweep`'s own guard in metrics.py — this is the third time
    this precise shape has produced a false-confident number on this branch.
    Do not test `negatives` truthiness directly anywhere else in this module;
    always go through `any(negatives)` (or this function).
    """
    if not any(negatives):
        return None
    accepted = sum(1 for chunks in negatives if any(c.distance < threshold for c in chunks))
    return accepted / len(negatives)


def _display_point(lo: float, hi: float) -> str:
    """Recommended midpoint of (lo, hi], formatted for display — or the raw
    bounds when the interval is too narrow for `recommended_point` to find a
    rounded value that still lies inside it (see its docstring: a measured
    possibility on a narrow interval, not a bug). The ValueError it raises is
    correct to raise from a pure metrics function, but must never propagate
    out of `main()`: uncaught, it would take out the ROBUST FINDING section
    printed after it, and — with --json — the whole file dump, over a display
    nicety.
    """
    try:
        return f"{recommended_point(lo, hi):.4f}"
    except ValueError:
        return f"no display value fits — raw bounds ({lo:.6f}, {hi:.6f}]"


# The dense control ranks EVERY chunk in the project, and each case's full list
# is kept for the threshold sweep. Fetched per case, the text would be a fresh
# copy each time: at ~96k chunks that is ~230 MB per case and was OOM-killed
# at 2,000 papers. One shared string per chunk keeps it at one corpus copy.
_shared_text: dict = {}


async def _chunks_for(db, svc: EmbeddingService, case: Case, project_id: str) -> list[Scored]:
    embedding = await _embed(svc, case.question)
    params = {
        "qvec": _vec(embedding),
        "model": settings.embedding_model,
        "project_id": project_id,
    }
    await _fresh_transaction(db)
    await db.execute(text(_EXACT_SCAN_SQL))
    rows = (await db.execute(_SQL, params)).fetchall()
    return [
        Scored(
            paper_id=r.paper_id,
            paper_title=_shared_text.setdefault(("title", r.paper_id), r.paper_title),
            chunk_text=_shared_text.setdefault(r.chunk_id, r.chunk_text),
            distance=float(r.distance),
        )
        for r in rows
    ]


def _scope_params(project: _Project, paper_id: str | None) -> tuple[str, bool]:
    """(the `:ids` scope, whether production scans it exactly).

    The whole project takes HNSW; an explicit paper scope takes the exact
    scan, exactly as `chat_service._retrieve_paper_chunks` decides it."""
    if paper_id is None:
        return json.dumps(list(project.ready_ids)), False
    return json.dumps([paper_id]), True


async def _hybrid_chunks_for(
    db,
    svc: EmbeddingService,
    case: Case,
    project: _Project,
    *,
    threshold: float,
    paper_id: str | None = None,
    exact: bool = False,
) -> list[Scored]:
    """The hybrid arm, in production's exact order.

    The SQL and its scan are production's (`_hybrid_candidate_sql` through
    `chat_service._dense_query`), and fuse_rrf is IMPORTED from
    app.services.hybrid_ranker rather than reproduced, for the same reason
    keep_within_paper is: a re-implementation here would drift and the harness
    would measure a policy that does not ship.

    `threshold` and `paper_id` mirror the two things production's own
    `single_paper` branch changes together (see
    `chat_service._retrieve_paper_chunks`'s docstring): the GLOBAL scope
    (`paper_id=None`) uses `similarity_threshold` and pools against the
    project's ready papers; single-paper/targeted scope MUST pass
    `threshold=settings.intra_paper_ceiling` and a `paper_id`, so the named
    paper gets the dense/sparse pools to itself, exactly as production's own
    per-request scope does. Passing a `paper_id` with `similarity_threshold`
    (or vice versa) reproduces neither policy production runs.

    `exact=True` (`--exact`) forces the exact scan on the global scope too;
    a paper scope is exact either way.

    The returned list is already in FUSED order and its `distance` may be
    None (a sparse-only admission). It must never be handed to
    `simulate_retrieval` with the default `presorted=False`, or to any other
    distance-space function: re-sorting a fused list by distance would both
    crash on the None entries and destroy the ranking under measurement. Feed
    this only to recall_at_k / mean_reciprocal_rank with `presorted=True`,
    rescued_count, and _hybrid_production_cut.
    """
    embedding = await _embed(svc, case.question)
    ids, scoped_exact = _scope_params(project, paper_id)
    params = {
        "qvec": _vec(embedding),
        "qtext": case.question,
        "ids": ids,
        "project_id": project.project_id,
        "model": settings.embedding_model,
        "threshold": threshold,
        "dense_pool": settings.hybrid_dense_pool,
        "sparse_pool": settings.hybrid_sparse_pool,
    }
    await _fresh_transaction(db)
    rows, _ = await _dense_query(
        db, "eval.hybrid", _hybrid_candidate_sql, params, exact=exact or scoped_exact
    )
    by_id = {r.id: r for r in rows}
    dense_ranked = [
        r.id for r in sorted((x for x in rows if x.d_rank is not None), key=lambda x: x.d_rank)
    ]
    sparse_ranked = [
        r.id for r in sorted((x for x in rows if x.s_rank is not None), key=lambda x: x.s_rank)
    ]
    fused = fuse_rrf(
        dense_ranked,
        sparse_ranked,
        w_dense=settings.hybrid_dense_weight,
        w_sparse=settings.hybrid_sparse_weight,
        k=settings.hybrid_rrf_k,
    )
    return [
        Scored(
            paper_id=by_id[key].paper_id,
            paper_title=project.titles.get(by_id[key].paper_id, ""),
            chunk_text=by_id[key].text,
            distance=None if by_id[key].distance is None else float(by_id[key].distance),
            chunk_id=key,
            d_rank=by_id[key].d_rank,
            s_rank=by_id[key].s_rank,
        )
        for key, _ in fused
    ]


@dataclass(frozen=True)
class _DenseProbe:
    """One dense candidate query, as `--exact` compares them."""

    ids: list[str]
    chunks: list[Scored]
    ms: float
    fell_back: bool


async def _dense_probe(db, qvec: str, project: _Project, *, exact: bool) -> _DenseProbe:
    """Production's dense candidates for the whole project, timed.

    `chat_service._dense_only_sql` at the hybrid arm's pool and the global
    gate: the same `dense_raw` scan and the same gated rows the hybrid
    query's dense arm ranks, without the sparse arm in the timing. The clock
    covers the `SET LOCAL`s and, on HNSW, the exact fallback when it fires,
    because production pays for both."""
    params = {
        "qvec": qvec,
        "ids": json.dumps(list(project.ready_ids)),
        "project_id": project.project_id,
        "model": settings.embedding_model,
        "threshold": settings.similarity_threshold,
        "dense_pool": settings.hybrid_dense_pool,
    }
    await _fresh_transaction(db)
    start = time.perf_counter()
    rows, fell_back = await _dense_query(db, "eval.dense", _dense_only_sql, params, exact=exact)
    ms = (time.perf_counter() - start) * 1000
    chunks = [
        Scored(
            paper_id=r.paper_id,
            paper_title=project.titles.get(r.paper_id, ""),
            chunk_text=r.text,
            distance=float(r.distance),
            chunk_id=r.id,
        )
        for r in rows
    ]
    return _DenseProbe(ids=[r.id for r in rows], chunks=chunks, ms=ms, fell_back=fell_back)


def _scope_to_paper(chunks: list[Scored], title_contains: str) -> list[Scored]:
    """The chunks of the paper a case names, nearest first — what production
    queries once a turn is scoped to that one paper."""
    needle = title_contains.lower()
    scoped = [c for c in chunks if needle in c.paper_title.lower()]
    return sorted(scoped, key=lambda c: c.distance)


def _scope_to_nearest_paper(chunks: list[Scored]) -> list[Scored]:
    """The chunks of whichever paper holds the globally nearest chunk.

    Used for off_topic cases only: it simulates a user @-mentioning a paper
    that turns out irrelevant to a question the library cannot answer, which
    is the exact scenario intra_paper_ceiling exists to contain.
    """
    if not chunks:
        return []
    nearest = min(chunks, key=lambda c: c.distance)
    scoped = [c for c in chunks if c.paper_id == nearest.paper_id]
    return sorted(scoped, key=lambda c: c.distance)


def _production_cut(
    chunks: list[Scored], *, ceiling: float, delta: float, budget: int
) -> list[Scored]:
    """Exactly what chat_service._retrieve_paper_chunks does to a single-paper
    scope, in the same order: SQL filters on the ceiling and LIMITs to the
    budget, then the delta cut runs in Python.

    `keep_within_paper` is IMPORTED from production rather than reproduced —
    a re-implementation here would let the measured policy drift from the
    shipped one, which would make every number this mode prints a lie.
    """
    ranked = sorted((c for c in chunks if c.distance < ceiling), key=lambda c: c.distance)
    ranked = ranked[:budget]
    return ranked[: keep_within_paper([c.distance for c in ranked], delta=delta)]


def _hybrid_production_cut(chunks: list[Scored], *, window: int, budget: int) -> list[Scored]:
    """Production's hybrid single-paper cut, in production's exact order:
    budget first, then the rank window -- the cut may only shrink what the
    budget already bounded.

    `keep_within_rank_window` is IMPORTED from production, same guarantee as
    `_production_cut`'s use of `keep_within_paper`. `chunks` is already in
    fused order (from `_hybrid_chunks_for`) and must NOT be re-sorted by
    distance -- some entries have none.
    """
    bounded = chunks[:budget]
    return bounded[: keep_within_rank_window([0.0] * len(bounded), window=window)]


def _targeted_case_status(case: Case, chunks: list[Scored]) -> str | None:
    """None if `case` scopes to exactly one paper for targeted mode;
    otherwise a reason to route it to `errors` instead of `targeted_rows`.

    Production's single-paper policy assumes there really is only one paper
    in scope (`single_paper = len(paper_infos) == 1` in
    `chat_service._retrieve_paper_chunks`) — the delta cut is relative to
    THAT one paper's own nearest chunk. `_scope_to_paper` only checks that a
    case's `paper_title_contains` needle appears in a title; it never checks
    that the needle is unique. A second paper whose title also contains the
    needle would silently contribute its chunks to `scoped`, competing for
    the budget and inflating `paper_chunks`/`intra_rank`/`kept` into numbers
    that describe a scope production could never assemble — exactly the
    drift this mode exists to catch, just aimed at itself. Golden-set fix is
    the same one README.md's "Adding a case" already asks for: pick a MORE
    distinctive substring.

    Only applies to non-negative cases: off_topic cases scope via
    `_scope_to_nearest_paper`, which selects by `paper_id` off a single
    nearest chunk and so always returns exactly one paper by construction.
    """
    if case.is_negative:
        return None
    scoped = _scope_to_paper(chunks, case.paper_title_contains or "")
    papers = {c.paper_id for c in scoped}
    if len(papers) > 1:
        return (
            f"paper_title_contains {case.paper_title_contains!r} matches "
            f"{len(papers)} distinct papers — not distinctive enough for targeted "
            "mode's single-paper scope; production's single_paper policy assumes "
            "exactly one"
        )
    return None


def _targeted_row(case: Case, chunks: list[Scored]) -> dict:
    """One row of the targeted report for a case whose corpus chunks are
    already fetched. Off_topic cases get no rank and no survival verdict —
    they have no satisfying chunk by definition; their kept-count is the
    ceiling measurement.

    Caller must check `_targeted_case_status` first: this function does not
    re-check scope ambiguity, it trusts the caller already routed ambiguous
    cases to `errors`.
    """
    scoped = (
        _scope_to_nearest_paper(chunks)
        if case.is_negative
        else _scope_to_paper(chunks, case.paper_title_contains or "")
    )
    kept = _production_cut(
        scoped,
        ceiling=settings.intra_paper_ceiling,
        delta=settings.intra_paper_delta,
        budget=settings.max_context_chunks,
    )
    rank = None if case.is_negative else first_satisfying_rank(case, scoped)
    survived = None if case.is_negative else first_satisfying_rank(case, kept) is not None
    return {
        "id": case.id,
        "kind": case.kind,
        "paper_chunks": len(scoped),
        "intra_rank": rank,
        "kept": len(kept),
        "survived": survived,
    }


def _hybrid_targeted_row(case: Case, hybrid_chunks: list[Scored]) -> dict:
    """The hybrid counterpart of `_targeted_row`, for non-negative cases only
    -- callers only build these for cases that already passed
    `_targeted_case_status` against the dense scope, same routing the dense
    targeted rows rely on.

    `hybrid_chunks` must already come from `_hybrid_chunks_for` called WITH a
    `paper_id` (single-paper scope, `intra_paper_ceiling`) -- not the
    project-wide fetch filtered post-hoc. Production issues the query already
    scoped to one paper, which is what gives that paper the whole
    dense/sparse pool to itself; filtering a project-wide result down to one
    paper afterwards would measure a scope production never assembles (both
    membership and fused rank would differ -- see `_HYBRID_SQL_PAPER`'s
    comment). No further filtering happens here: the SQL scope already
    guarantees every row belongs to the one named paper.
    """
    kept = _hybrid_production_cut(
        hybrid_chunks, window=settings.intra_paper_rank_window, budget=settings.max_context_chunks
    )
    rank = first_satisfying_rank(case, hybrid_chunks)
    survived = first_satisfying_rank(case, kept) is not None
    return {
        "id": case.id,
        "kind": case.kind,
        "paper_chunks": len(hybrid_chunks),
        "intra_rank": rank,
        "kept": len(kept),
        "survived": survived,
    }


def _report_hybrid_targeted(rows: list[dict]) -> None:
    """Print the hybrid single-paper survival report, alongside
    `_report_targeted`'s dense one. `rows` come from `_hybrid_targeted_row`
    above and cover non-negative cases only (see that function's docstring)."""
    if not rows:
        print("\nhybrid targeted mode: skipped — no non-negative cases scoped to one paper")
        return
    print(
        f"\nhybrid targeted mode (rank_window={settings.intra_paper_rank_window} "
        f"budget={settings.max_context_chunks})"
    )
    survival = sum(1 for r in rows if r["survived"]) / len(rows)
    mean_kept = sum(r["kept"] for r in rows) / len(rows)
    print(
        f"survival@cut: {survival:.2f} ({sum(1 for r in rows if r['survived'])}/{len(rows)})"
        f"    mean kept chunks: {mean_kept:.1f}"
    )


def _report_targeted(rows: list[dict]) -> None:
    """Print the single-paper report. `rows` come from _targeted_row above."""
    print(
        f"\ntargeted mode (ceiling={settings.intra_paper_ceiling} "
        f"delta={settings.intra_paper_delta} budget={settings.max_context_chunks})"
    )
    id_col = max(28, max((len(r["id"]) for r in rows), default=28) + 1)
    print(
        f"{'case':<{id_col}}{'kind':<10}{'chunks':>8}{'intra_rank':>12}{'kept':>6}{'survived':>10}"
    )
    for r in rows:
        rank = r["intra_rank"]
        survived = r["survived"]
        print(
            f"{r['id']:<{id_col}}{r['kind']:<10}{r['paper_chunks']:>8}"
            f"{'-' if rank is None else rank:>12}{r['kept']:>6}"
            f"{'-' if survived is None else ('yes' if survived else 'NO'):>10}"
        )
    scored = [r for r in rows if r["survived"] is not None]
    if scored:
        survival = sum(1 for r in scored if r["survived"]) / len(scored)
        mean_kept = sum(r["kept"] for r in scored) / len(scored)
        print(
            f"\nsurvival@cut: {survival:.2f} ({sum(1 for r in scored if r['survived'])}"
            f"/{len(scored)})    mean kept chunks: {mean_kept:.1f}"
            f"    mean kept tokens: ~{round(mean_kept * 439)}"
        )
    misfires = [r for r in rows if r["kind"] == "off_topic"]
    if misfires:
        worst = max(r["kept"] for r in misfires)
        print(
            f"ceiling check (off_topic scoped to nearest paper): worst kept = {worst} chunk(s)"
            + ("  <-- RAISE THE CEILING'S SCRUTINY" if worst > 2 else "")
        )


def _corpus_note(chunks: list[Scored]) -> str:
    # Grouped by paper_id, not title: two papers could in principle share a
    # title (e.g. both title-less), which would understate the paper count.
    papers = len({c.paper_id for c in chunks})
    return f"{len(chunks)} chunks across {papers} papers"


def _answer_ids(case: Case, *lists: list[Scored]) -> set[str]:
    """Chunk ids, across `lists`, that answer `case` (`chunk_satisfies`)."""
    return {
        c.chunk_id
        for chunks in lists
        for c in chunks
        if c.chunk_id is not None and chunk_satisfies(case, c.paper_title, c.chunk_text)
    }


def _report_exact(
    cases: list[Case],
    hnsw: list[_DenseProbe],
    exact: list[_DenseProbe],
    hybrid_positives: list[tuple[Case, list[Scored]]],
    exact_hybrid: list[list[Scored]],
) -> dict | None:
    """Print the HNSW-vs-exact block and return its JSON payload.

    The verdict is `hnsw_misses`: a positive case whose answering chunk is in
    the exact dense candidates and not in the HNSW ones. Id-set differences
    are reported beside it, but rows nobody needs are ANN recall loss with no
    cost to any answer, so they do not fail the run."""
    print()
    if not cases:
        print("HNSW vs exact: skipped — no positive cases scored (see ERRORS above)")
        return None
    hnsw_ids = [p.ids for p in hnsw]
    exact_ids = [p.ids for p in exact]
    answers = [
        _answer_ids(c, h.chunks, e.chunks) for c, h, e in zip(cases, hnsw, exact, strict=True)
    ]
    misses = hnsw_misses(exact_ids, hnsw_ids, answers)
    differ = set(differing_id_sets(exact_ids, hnsw_ids))
    lost_rows = [len(set(e) - set(h)) for e, h in zip(exact_ids, hnsw_ids, strict=True)]
    hybrid_hnsw = [chunks for _, chunks in hybrid_positives]
    dense_rows = exact_vs_hnsw_by_kind(cases, [p.chunks for p in hnsw], [p.chunks for p in exact])
    hybrid_rows = exact_vs_hnsw_by_kind(cases, hybrid_hnsw, exact_hybrid)
    fallbacks = sum(p.fell_back for p in hnsw)
    ef_search = min(max(settings.hnsw_ef_search, settings.hybrid_dense_pool), 1000)

    print(
        f"HNSW vs exact, whole-project dense scan (dense_pool={settings.hybrid_dense_pool}, "
        f"ef_search={ef_search}, max_scan_tuples={settings.hnsw_max_scan_tuples}, "
        f"gate={settings.similarity_threshold}), {len(cases)} positives:"
    )
    print(
        f"  {'kind':<18} {'n':>3}  {'dense r@60':>17}  {'hybrid r@60':>17}  "
        f"{'ids differ':>10}  {'misses':>6}"
    )
    print(f"  {'':<18} {'':>3}  {'hnsw':>8} {'exact':>8}  {'hnsw':>8} {'exact':>8}")
    for d, h in zip(dense_rows, hybrid_rows, strict=True):
        idx = [i for i, c in enumerate(cases) if c.kind == d.kind]
        print(
            f"  {d.kind:<18} {d.n:>3}  {d.hnsw:>8.2f} {d.exact:>8.2f}  "
            f"{h.hnsw:>8.2f} {h.exact:>8.2f}  "
            f"{sum(i in differ for i in idx):>10}  {sum(i in misses for i in idx):>6}"
        )
    n = len(cases)
    print(
        f"  id sets differ on {len(differ)}/{n} cases; exact rows HNSW lacks per case: "
        f"mean {sum(lost_rows) / n:.1f}, max {max(lost_rows)} "
        f"(of up to {settings.hybrid_dense_pool})"
    )
    print(f"  HNSW short-scan fallbacks to exact: {fallbacks}/{n}")
    print(
        "  answer misses (exact found it, HNSW did not): "
        + (", ".join(cases[i].id for i in misses) if misses else "none")
    )
    h_mean, h_p50, h_p95 = latency_summary([p.ms for p in hnsw])
    e_mean, e_p50, e_p95 = latency_summary([p.ms for p in exact])
    print("  dense query latency, ms (SET LOCALs + query + any fallback):")
    print(f"    hnsw   mean {h_mean:7.1f}  p50 {h_p50:7.1f}  p95 {h_p95:7.1f}")
    print(f"    exact  mean {e_mean:7.1f}  p50 {e_p50:7.1f}  p95 {e_p95:7.1f}")
    print(f"  verdict: {'FAIL' if misses else 'PASS'}")
    return {
        "ef_search": ef_search,
        "max_scan_tuples": settings.hnsw_max_scan_tuples,
        "dense_pool": settings.hybrid_dense_pool,
        "n_cases": n,
        "misses": [cases[i].id for i in misses],
        "ids_differ": [cases[i].id for i in sorted(differ)],
        "lost_rows": dict(zip((c.id for c in cases), lost_rows, strict=True)),
        "fallbacks": fallbacks,
        "per_kind": [
            {
                "kind": d.kind,
                "n": d.n,
                "dense": {"hnsw": d.hnsw, "exact": d.exact},
                "hybrid": {"hnsw": h.hnsw, "exact": h.exact},
            }
            for d, h in zip(dense_rows, hybrid_rows, strict=True)
        ],
        "latency_ms": {
            "hnsw": {"mean": h_mean, "p50": h_p50, "p95": h_p95},
            "exact": {"mean": e_mean, "p50": e_p50, "p95": e_p95},
        },
    }


async def main() -> int | None:
    """Exit code: 1 when `--exact` finds an answer HNSW misses, 2 when
    `--exact` measured nothing at all, else 0 (None on an early stop).

    `--exact` is a recall GATE, so a run that stopped before comparing a
    single case -- a refused flag, a model mismatch, no positive case scored
    -- must not exit 0 and read as a passed guard."""
    args = _parse_args()
    rc = await _run(args)
    if args.exact and rc is None:
        print("\nERROR: --exact compared no cases; the recall gate did not run")
        return 2
    return rc


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Measure retrieval quality.")
    parser.add_argument(
        "--k",
        type=_positive_int,
        default=settings.max_context_chunks,
        help="total chunks retrieved globally (default: max_context_chunks)",
    )
    parser.add_argument(
        "--project-id",
        required=True,
        help=(
            "scope the corpus to one project's papers, matching production's own "
            "scoping. Required: production has no unscoped path, so an unscoped "
            "run would measure a corpus production can never assemble"
        ),
    )
    parser.add_argument("--set", type=Path, default=_DEFAULT_SET)
    parser.add_argument(
        "--split",
        choices=("all", "tune", "test"),
        default="all",
        help="which golden-set split to run (default all)",
    )
    parser.add_argument("--json", type=Path, default=None, help="also dump results here")
    parser.add_argument(
        "--targeted",
        action="store_true",
        help=(
            "scope each case to its own paper, as a single `@` mention does, and "
            "report whether the answering chunk survives production's single-paper cut"
        ),
    )
    parser.add_argument(
        "--hybrid",
        action="store_true",
        help=(
            "also run the hybrid (dense + sparse RRF) arm and report it beside "
            "the dense-only baseline, plus the `rescued` count"
        ),
    )
    parser.add_argument(
        "--bm25",
        action="store_true",
        help=(
            "also run the hybrid arm with bm25s (over the same Postgres chunks) "
            "as the sparse arm, and report it beside the SQL full-text arm"
        ),
    )
    parser.add_argument(
        "--rerank",
        action="store_true",
        help=(
            "also run the Cohere rerank arm over the fused candidates and report "
            "it beside the hybrid arm, plus rescued/lost across the budget edge"
        ),
    )
    parser.add_argument(
        "--arms",
        default=None,
        metavar="LIST",
        help=(
            "comma list of Jev-experiment arms (A,B,C,D,E,E2; see evals/retrieval/arms.py). "
            "Requires --hybrid. Each arm runs through production's rank_candidates"
        ),
    )
    parser.add_argument(
        "--sweep",
        action="store_true",
        help=(
            "sweep RRF w_dense x k for the dense + bm25s hybrid (no rerank), choosing the "
            "best point on the tune split. Requires --hybrid --bm25."
        ),
    )
    parser.add_argument(
        "--exact",
        action="store_true",
        help=(
            "also run every global dense query with index scans off (exact search) and "
            "compare it with the HNSW run: per-kind r@60, id-set differences, latency. "
            "Exits 1 if exact search finds a positive case's answer HNSW does not. "
            "Requires --hybrid."
        ),
    )
    parser.add_argument(
        "--jev-repeats",
        type=int,
        default=1,
        help="re-run every Jev-backed arm N times with fresh calls (Jev is not deterministic)",
    )
    args = parser.parse_args()
    if args.sweep and not (args.hybrid and args.bm25):
        parser.error("--sweep requires --hybrid and --bm25")
    if args.exact and not args.hybrid:
        parser.error("--exact requires --hybrid (it compares the hybrid arm's dense scan)")
    return args


async def _run(args: argparse.Namespace) -> int | None:  # noqa: PLR0912, PLR0915 — a report script
    """The run itself. None means it stopped before measuring anything."""
    # The hybrid arm IS `_hybrid_sql`, the Postgres tsv arm; under another
    # sparse backend it would measure a query production is not running.
    refusal = sparse_backend_refusal(settings.sparse_backend) if args.hybrid else None
    if refusal:
        print(f"\nERROR: --hybrid refused. {refusal}")
        return
    # The rerank consumes a fused candidate list, and there is no fused list
    # without the hybrid arm. Refusing is better than silently reranking the
    # dense-only ordering, which is a policy production never runs.
    if args.rerank and not args.hybrid:
        print("\nERROR: --rerank requires --hybrid (it reorders the fused candidates)")
        return
    # The bm25s arm reuses the hybrid query's dense half, so it has nothing to
    # fuse without it.
    if args.bm25 and not args.hybrid:
        print("\nERROR: --bm25 requires --hybrid (it swaps the hybrid arm's sparse half)")
        return
    reranker = None
    if args.rerank:
        if not settings.cohere_api_key:
            print("\nERROR: --rerank needs COHERE_API_KEY; without it the stage is a no-op")
            return
        reranker = CohereReranker(
            api_key=settings.cohere_api_key, model=settings.cohere_rerank_model
        )

    arm_names: list[str] = []
    if args.arms:
        try:
            arm_names = parse_arms(args.arms)
        except ValueError as exc:
            print(f"\nERROR: {exc}")
            return
        if not args.hybrid:
            print("\nERROR: --arms requires --hybrid (every arm ranks the fused candidates)")
            return
        wanted = needs(arm_names)
        if "cohere" in wanted and not settings.cohere_api_key:
            print("\nERROR: arms B/E2 need COHERE_API_KEY")
            return
        if wanted & {"jev-noul", "jev-score"} and not settings.decisions_api_key:
            print("\nERROR: Jev arms need DECISIONS_API_KEY")
            return

    def _jev(question: str) -> JevReranker:
        return JevReranker(
            api_key=settings.decisions_api_key,
            model=settings.jev_model,
            base_url=settings.decisions_base_url,
            question=question,
            concurrency=settings.jev_concurrency,
            timeout_s=settings.jev_timeout_s,
            deadline_s=settings.jev_deadline_s,
            batch_size=settings.jev_batch_size,
        )

    # Shared memos: one Cohere (deterministic) for all repeats, one Jev memo
    # per backend per repeat (repeats get fresh Jev calls). Each (arm, repeat)
    # then wraps them in its OWN counters, so health is per arm.
    cohere_memo = (
        MemoReranker(
            CohereReranker(api_key=settings.cohere_api_key, model=settings.cohere_rerank_model)
        )
        if args.arms and "cohere" in needs(arm_names)
        else None
    )
    repeats = max(1, args.jev_repeats)
    memos = [
        {
            "cohere": cohere_memo,
            "jev-noul": MemoReranker(_jev("noul")),
            "jev-score": MemoReranker(_jev("score")),
        }
        for _ in range(repeats)
    ]
    # arm_stages[(arm, repeat)] = {"fusion": ArmReranker|None, "rerank": ArmReranker|None}
    arm_stages: dict[tuple[str, int], dict[str, ArmReranker | None]] = {}
    # arm_results[(arm, repeat)] = list[(Case, list[Scored])], case-aligned with hybrid_positives
    arm_results: dict[tuple[str, int], list] = {}

    cases = load_golden_set(args.set, split=args.split)
    svc = EmbeddingService()

    positives: list[tuple[Case, list[Scored]]] = []
    negatives: list[list[Scored]] = []
    negative_ids: list[str] = []
    errors: list[str] = []
    per_case: list[dict] = []
    targeted_rows: list[dict] = []
    # Hybrid arm. Only populated when --hybrid is set, and only for
    # non-negative cases that passed the same golden-set status check the
    # dense positives list uses — a golden-set defect must not double-count
    # against the hybrid numbers either. `hybrid_positives` holds RAW fused
    # chunks (some distance=None): feed it to recall_at_k/mean_reciprocal_rank
    # with presorted=True, or to rescued_count -- never to a distance-sorting
    # function (see the module CRITICAL docstring above).
    hybrid_positives: list[tuple[Case, list[Scored]]] = []
    hybrid_targeted_rows: list[dict] = []
    # Rerank arm. Populated only with --rerank, and always case-for-case with
    # `hybrid_positives`: the two are the before/after of one run, and
    # `rerank_rescued_count` refuses a misaligned pair rather than silently
    # attributing one case's answer to another's ranking.
    rerank_positives: list[tuple[Case, list[Scored]]] = []
    # bm25s arm. Populated only with --bm25, case-for-case with
    # `hybrid_positives`, and the same raw fused shape (see bm25_arm.py).
    bm25_positives: list[tuple[Case, list[Scored]]] = []
    bm25_corpus: Bm25Corpus | None = None
    # Per-kind tables (--hybrid --bm25). Case-aligned lists per arm, kept apart
    # from the arm lists above because they need the sparse-only rankings too.
    pk_cases: list[Case] = []
    pk_lists: dict[str, list[list[Scored]]] = {arm: [] for arm in PER_KIND_ARMS}
    sweep_rankings: list[CaseRankings] = []
    # --exact: case-aligned, positives only. Each probe is one dense query
    # for the whole project; `ex_hybrid` is the hybrid arm re-run exact,
    # case-for-case with `hybrid_positives`.
    ex_cases: list[Case] = []
    ex_hnsw: list[_DenseProbe] = []
    ex_exact: list[_DenseProbe] = []
    ex_hybrid: list[list[Scored]] = []

    async with SessionLocal() as db:
        counts = {r.model: r.n for r in (await db.execute(_MODEL_COUNTS_SQL)).fetchall()}
        mismatch = _model_mismatch_message(counts, settings.embedding_model)
        if mismatch:
            print(f"\nERROR: {mismatch}")
            return
        project = await _load_project(db, args.project_id)

        if args.bm25:
            corpus_rows = (
                await db.execute(
                    _CORPUS_SQL,
                    {"model": settings.embedding_model, "project_id": args.project_id},
                )
            ).fetchall()
            bm25_corpus = Bm25Corpus(
                [
                    CorpusChunk(
                        chunk_id=r.chunk_id,
                        paper_id=r.paper_id,
                        paper_title=r.paper_title,
                        text=r.text,
                        section_text=r.section_text,
                    )
                    for r in corpus_rows
                ]
            )

        corpus_note = ""
        for case in cases:
            chunks = await _chunks_for(db, svc, case, args.project_id)
            if not corpus_note:
                corpus_note = _corpus_note(chunks)

            # Hoisted so targeted mode can see a golden-set defect BEFORE
            # deciding whether to build a targeted row. A case with a broken
            # golden case (paper vanished from the corpus, or its substring no
            # longer matches any chunk) must never reach the targeted report:
            # it would print an ERRORS line from the check below AND a
            # targeted row with paper_chunks=0, survived=False, dragging down
            # survival@cut for a golden-set problem rather than a real
            # retrieval failure. None for negatives — off_topic cases have no
            # notion of "winnable".
            status = None if case.is_negative else _positive_case_status(case, chunks)

            if args.targeted and status is None:
                targeted_status = _targeted_case_status(case, chunks)
                if targeted_status is not None:
                    errors.append(f"{case.id}: {targeted_status}")
                else:
                    targeted_rows.append(_targeted_row(case, chunks))
                    # Hybrid targeted mode needs its OWN query scoped to just
                    # this one paper (Critical #2 from review): production
                    # issues the hybrid query already scoped to `paper_infos`,
                    # so the named paper gets the full dense/sparse pool to
                    # itself, and single-paper scope always binds
                    # `intra_paper_ceiling` (Critical #1), never
                    # `similarity_threshold`. off_topic cases are excluded --
                    # `_hybrid_targeted_row` is for non-negative cases only,
                    # matching `_targeted_case_status`'s own is_negative
                    # short-circuit above.
                    if args.hybrid and not case.is_negative:
                        scoped_dense = _scope_to_paper(chunks, case.paper_title_contains or "")
                        paper_id = scoped_dense[0].paper_id
                        hybrid_paper_chunks = await _hybrid_chunks_for(
                            db,
                            svc,
                            case,
                            project,
                            threshold=settings.intra_paper_ceiling,
                            paper_id=paper_id,
                        )
                        hybrid_targeted_rows.append(_hybrid_targeted_row(case, hybrid_paper_chunks))
            # else: status is not None, so this case's single ERRORS line is
            # appended below (positives branch) — it must not ALSO get a
            # targeted-mode error from _targeted_case_status, which checks a
            # different, unrelated condition (title ambiguity) and could
            # independently flag the same case, printing two ERRORS lines for
            # one case id.

            if case.is_negative:
                negatives.append(chunks)
                negative_ids.append(case.id)
                best = min((c.distance for c in chunks), default=None)
                per_case.append({"id": case.id, "kind": case.kind, "best_distance": best})
                continue

            if status is not None:
                errors.append(f"{case.id}: {status}")
                continue

            positives.append((case, chunks))

            if args.hybrid:
                # GLOBAL scope: similarity_threshold, whole project pool --
                # the hybrid targeted (single-paper) fetch is a SEPARATE call
                # made above, scoped by paper_id with intra_paper_ceiling
                # (Criticals #1/#2 from review; see _hybrid_chunks_for's
                # docstring).
                hybrid_chunks = await _hybrid_chunks_for(
                    db, svc, case, project, threshold=settings.similarity_threshold
                )
                hybrid_positives.append((case, hybrid_chunks))

                if args.exact:
                    qvec = _vec(await _embed(svc, case.question))
                    # Alternate which scan runs first, so neither one is
                    # always the query that warms the cache for the other.
                    if len(ex_cases) % 2:
                        exact_probe = await _dense_probe(db, qvec, project, exact=True)
                        hnsw_probe = await _dense_probe(db, qvec, project, exact=False)
                    else:
                        hnsw_probe = await _dense_probe(db, qvec, project, exact=False)
                        exact_probe = await _dense_probe(db, qvec, project, exact=True)
                    ex_cases.append(case)
                    ex_hnsw.append(hnsw_probe)
                    ex_exact.append(exact_probe)
                    ex_hybrid.append(
                        await _hybrid_chunks_for(
                            db,
                            svc,
                            case,
                            project,
                            threshold=settings.similarity_threshold,
                            exact=True,
                        )
                    )

                if bm25_corpus is not None:
                    bm25_fused = fuse_with_bm25(
                        hybrid_chunks,
                        bm25_corpus,
                        case.question,
                        sparse_pool=settings.hybrid_sparse_pool,
                        w_dense=settings.hybrid_dense_weight,
                        w_sparse=settings.hybrid_sparse_weight,
                        k=settings.hybrid_rrf_k,
                    )
                    bm25_positives.append((case, bm25_fused))
                    pk_cases.append(case)
                    pk_lists["dense"].append(chunks)
                    # The SQL sparse arm alone: the hybrid rows it ranked.
                    pk_lists["sparse_sql"].append(
                        sorted(
                            (c for c in hybrid_chunks if c.s_rank is not None),
                            key=lambda c: c.s_rank,
                        )
                    )
                    pk_lists["sparse_bm25"].append(
                        sparse_only_ranking(bm25_corpus, case.question, settings.hybrid_sparse_pool)
                    )
                    if args.sweep:
                        sweep_rankings.append(
                            build_rankings(case, hybrid_chunks, pk_lists["sparse_bm25"][-1])
                        )
                    pk_lists["hybrid_sql"].append(hybrid_chunks)
                    pk_lists["hybrid_bm25"].append(bm25_fused)

                for name in arm_names:
                    spec = ARMS[name]
                    jev_backed = spec.fusion == "jev" or spec.rerank.startswith("jev")
                    for r in range(repeats if jev_backed else 1):
                        stages = arm_stages.get((name, r))
                        if stages is None:
                            m = memos[r]
                            stages = arm_stages[(name, r)] = {
                                "fusion": (
                                    ArmReranker(m["jev-noul"]) if spec.fusion == "jev" else None
                                ),
                                "rerank": (
                                    None if spec.rerank == "none" else ArmReranker(m[spec.rerank])
                                ),
                            }
                        ranked = await rank_candidates(
                            hybrid_chunks,
                            query=case.question,
                            text_of=lambda c: c.chunk_text,
                            fusion_scorer=stages["fusion"],
                            reranker=stages["rerank"],
                            limit=settings.rerank_candidates,
                        )
                        arm_results.setdefault((name, r), []).append((case, ranked))

                if args.rerank:
                    # `rerank_items` is IMPORTED from the shipped path, not
                    # mirrored: the head/tail split, the fail-open and the
                    # score-everything-sent rule are the policy under
                    # measurement, and this harness already mirrors the SQL.
                    rerank_positives.append(
                        (
                            case,
                            await rerank_items(
                                hybrid_chunks,
                                query=case.question,
                                text_of=lambda c: c.chunk_text,
                                reranker=reranker,
                                limit=settings.rerank_candidates,
                            ),
                        )
                    )

            rank = first_satisfying_rank(case, simulate_retrieval(chunks, args.k))
            topk_distance = topk_satisfying_distance(case, chunks, args.k)
            per_case.append(
                {
                    "id": case.id,
                    "kind": case.kind,
                    "rank": rank,
                    # Globally-nearest satisfying chunk in the WHOLE corpus,
                    # ignoring top-k — NOT top-k-aware. Invites the wrong "so
                    # lower the threshold" inference; see README.md's
                    # "Reading the output".
                    "best_distance": best_satisfying_distance(case, chunks),
                    # Top-k-aware: the distance of the satisfying chunk that
                    # actually survives this case's own top-k, or
                    # None when it doesn't (see `blocked` and
                    # metrics.topk_satisfying_distance). This is the number
                    # the closed-form separation actually uses.
                    "topk_distance": topk_distance,
                    "blocked": topk_distance is None,
                }
            )

    print(
        f"\ncorpus: {corpus_note}   model: {settings.embedding_model}   k={args.k}   "
        f"project: {args.project_id}"
    )
    print("(small, thematically clustered corpus — numbers are indicative, not conclusive)")
    print(
        "(recall/MRR below apply no distance cutoff — they are the retrieval "
        "ceiling, not production recall. k here is a GLOBAL budget, matching "
        f"production's max_context_chunks of {settings.max_context_chunks}.)"
    )

    if errors:
        print("ERRORS (golden-set problems, not retrieval failures):")
        for err in errors:
            print(f"  ! {err}")
        print()

    # recall_at_k / mean_reciprocal_rank raise ValueError on an empty case
    # list. That happens for real when every positive case hit a golden-set
    # problem above — report it plainly instead of letting the ValueError
    # propagate.
    if positives:
        print(
            f"recall@{args.k}: {recall_at_k(positives, args.k):.2f}    "
            f"MRR: {mean_reciprocal_rank(positives, args.k):.3f}"
        )
    else:
        print(f"recall@{args.k}: n/a    MRR: n/a")
        print(
            "  No positive cases could be scored — every content/metadata/figure case "
            "hit a golden-set problem (see ERRORS above)."
        )
    floor = noise_floor(negatives)
    print(f"noise floor (best off-topic distance): {floor if floor is None else round(floor, 4)}\n")

    # --- hybrid arm: dense-only baseline vs dense+sparse RRF ----------------
    # `hybrid_positives` carries the raw fused chunks (some `distance=None`).
    # recall_at_k / mean_reciprocal_rank take `presorted=True` (structural,
    # see metrics.simulate_retrieval's docstring) instead of a distance sort.
    # rescued_count / rescue_eligible_count read d_rank/s_rank/distance-sorted
    # DENSE positives respectively -- neither touches a hybrid `.distance`.
    #
    # `rescued`'s budget is `settings.max_context_chunks` (what actually
    # reaches the model in production), NOT `args.k` -- they coincide at the
    # default, but `--k 30` would otherwise silently redefine what "reaches
    # the model" means for this one number while every other figure on this
    # line still uses `args.k`.
    if args.hybrid:
        print()
        if hybrid_positives:
            h_recall = recall_at_k(hybrid_positives, args.k, presorted=True)
            h_mrr = mean_reciprocal_rank(hybrid_positives, args.k, presorted=True)
            rescue_budget = settings.max_context_chunks
            h_rescued = rescued_count(hybrid_positives, rescue_budget)
            h_eligible = rescue_eligible_count(positives, rescue_budget)
            # rescued_count fires on whichever satisfying chunk is FIRST in
            # fused order for a case; rescue_eligible_count asks whether ANY
            # satisfying chunk is absent from the dense arm's own top-k. With
            # substring ground truth a case can be dense-hit (so ineligible)
            # yet still register a rescue via a DIFFERENT sparse-only
            # satisfying chunk elsewhere in the fused order -- so rescued can
            # in principle exceed eligible. It does not on the current
            # corpus, but that is a corpus fact, not a guarantee the two
            # predicates enforce, so surface it loudly rather than silently
            # printing a >1.0 ratio or clamping it away.
            if h_rescued > h_eligible:
                print(
                    f"  WARNING: rescued ({h_rescued}) > eligible ({h_eligible}) -- "
                    "a case registered a rescue via a sparse-only chunk while also "
                    "being a dense hit through a different chunk; see the comment "
                    "above this check"
                )
            print(
                f"hybrid arm (w_dense={settings.hybrid_dense_weight} "
                f"w_sparse={settings.hybrid_sparse_weight} rrf_k={settings.hybrid_rrf_k} "
                f"dense_pool={settings.hybrid_dense_pool} sparse_pool={settings.hybrid_sparse_pool}):"
            )
            print(
                f"  dense-only   recall@{args.k}: {recall_at_k(positives, args.k):.2f}    "
                f"MRR: {mean_reciprocal_rank(positives, args.k):.3f}"
            )
            print(f"  hybrid       recall@{args.k}: {h_recall:.2f}    MRR: {h_mrr:.3f}")
            print(
                f"  rescued@{rescue_budget}: {h_rescued}/{len(hybrid_positives)} of all positives"
                f"    {h_rescued}/{h_eligible} of cases the dense arm actually missed "
                "(eligible)"
            )
        else:
            print("hybrid arm: skipped — no positive cases scored (see ERRORS above)")
            print()

    # --- bm25s arm: SQL full-text sparse arm vs bm25s sparse arm ------------
    # Same dense half, same fusion constants, same chunks; only the sparse
    # ranking differs. `holds answer` asks whether the sparse arm ALONE
    # returned an answering chunk at any rank -- the ceiling on what it can
    # contribute, whatever the weights.
    per_kind_rows = per_kind_table(pk_cases, pk_lists) if pk_cases else []
    if args.bm25:
        print()
        if bm25_positives:
            budget = settings.max_context_chunks
            n = len(bm25_positives)
            print(
                f"bm25s sparse arm ({len(bm25_corpus.chunks) if bm25_corpus else 0} chunks indexed, "
                f"sparse_pool={settings.hybrid_sparse_pool}, fusion as hybrid arm):"
            )
            print(
                f"  {'arm':<12} {'r@10':>5} {'r@20':>5} {f'r@{args.k}':>6} {'MRR':>6} "
                f"{f'resc@{budget}':>8} {'holds':>6} {'rows/q':>7}"
            )
            for label, rows in (("sql-fts", hybrid_positives), ("bm25s", bm25_positives)):
                holds = sum(sparse_holds_answer(case, chunks) for case, chunks in rows)
                mean_rows = sum(sparse_row_count(chunks) for _, chunks in rows) / n
                print(
                    f"  {label:<12} "
                    f"{recall_at_k(rows, 10, presorted=True):>5.2f} "
                    f"{recall_at_k(rows, 20, presorted=True):>5.2f} "
                    f"{recall_at_k(rows, args.k, presorted=True):>6.2f} "
                    f"{mean_reciprocal_rank(rows, args.k, presorted=True):>6.3f} "
                    f"{rescued_count(rows, budget):>8} "
                    f"{f'{holds}/{n}':>6} "
                    f"{mean_rows:>7.1f}"
                )
            moved_in = rerank_rescued_count(hybrid_positives, bm25_positives, budget)
            moved_out = rerank_lost_count(hybrid_positives, bm25_positives, budget)
            print(f"  vs sql-fts at the budget edge: {moved_in} answers gained, {moved_out} lost")
            print("  (weights and rrf_k were tuned on ts_rank_cd, not on bm25s)")
            print()
            if args.hybrid:
                print(f"per-kind recall (r@10/20/60) / MRR@60 (split={args.split}):")
                for kind in dict.fromkeys(r.kind for r in per_kind_rows):
                    print(f"  {kind}")
                    print(
                        f"    {'arm':<12} {'n':>3} {'r@10':>5} {'r@20':>5} {'r@60':>5} {'MRR':>6}"
                    )
                    for r in (x for x in per_kind_rows if x.kind == kind):
                        print(
                            f"    {r.arm:<12} {r.n:>3} {r.recall[10]:>5.2f} "
                            f"{r.recall[20]:>5.2f} {r.recall[60]:>5.2f} {r.mrr:>6.3f}"
                        )
                print("  macro (unweighted mean over kinds)")
                for arm in PER_KIND_ARMS:
                    print(
                        f"    {arm:<12} r@60 {macro(per_kind_rows, arm, 'r@60'):>5.2f}  "
                        f"MRR {macro(per_kind_rows, arm, 'mrr'):>6.3f}"
                    )
                print()
        else:
            print("bm25s arm: skipped — no positive cases scored (see ERRORS above)")
            print()

    exact_payload = (
        _report_exact(ex_cases, ex_hnsw, ex_exact, hybrid_positives, ex_hybrid)
        if args.exact
        else None
    )

    sweep_payload = None
    if args.sweep:
        tune_rk = [r for r in sweep_rankings if r.case.split == "tune"]
        test_rk = [r for r in sweep_rankings if r.case.split == "test"]
        if not tune_rk:
            print("sweep: skipped — no tune-split positives scored (use --split all or tune)")
        else:
            sweep_payload = sweep_report(tune_rk, test_rk, budget=settings.max_context_chunks)
        print()

    # --- rerank arm: fused order vs cross-encoder order ---------------------
    # Reported against the HYBRID arm, never against the dense baseline: the
    # rerank reorders fused candidates, so the fused ordering is the only
    # thing it changed and the only honest control.
    #
    # `rescued` and `lost` are budget-edge crossings at
    # `settings.max_context_chunks` -- what actually reaches the model in
    # production -- for the same reason the hybrid arm pins its own rescue
    # budget there rather than to `args.k`.
    #
    # There is no negatives row here, and its absence is a result rather than
    # an omission: the stage reorders ADMITTED candidates only, so off-topic
    # acceptance -- how many chunks clear the distance gate on an off_topic
    # case -- is arithmetically identical with and without it. Printing a
    # duplicated number would imply the rerank had been measured against
    # off-topic noise when it cannot move that figure at all.
    if args.rerank:
        print()
        if rerank_positives:
            budget = settings.max_context_chunks
            r_recall = recall_at_k(rerank_positives, args.k, presorted=True)
            r_mrr = mean_reciprocal_rank(rerank_positives, args.k, presorted=True)
            rescued = rerank_rescued_count(hybrid_positives, rerank_positives, budget)
            lost = rerank_lost_count(hybrid_positives, rerank_positives, budget)
            print(
                f"rerank arm (model={settings.cohere_rerank_model} "
                f"candidates={settings.rerank_candidates} budget={budget}):"
            )
            print(
                f"  hybrid       recall@{args.k}: "
                f"{recall_at_k(hybrid_positives, args.k, presorted=True):.2f}    "
                f"MRR: {mean_reciprocal_rank(hybrid_positives, args.k, presorted=True):.3f}"
            )
            print(f"  reranked     recall@{args.k}: {r_recall:.2f}    MRR: {r_mrr:.3f}")
            print(
                f"  rescued@{budget}: {rescued}/{len(rerank_positives)}"
                f"    lost@{budget}: {lost}/{len(rerank_positives)}"
            )
            # Netting these two would hide the case that matters. One rescue
            # and one loss is two changed answers, not a wash, and a stage
            # that trades evenly is worse than none because it also costs a
            # round trip per turn.
            if lost > rescued:
                print("  <-- the stage LOSES more answers than it rescues; do not ship it on")
            elif rescued == 0 and lost == 0:
                print("  <-- the stage moved no answer across the budget edge on this set")
            print()
        else:
            print("rerank arm: skipped — no positive cases scored (see ERRORS above)")
            print()

    if arm_names and hybrid_positives:
        budget = settings.max_context_chunks
        print()
        print(
            f"Jev experiment arms (candidates={settings.rerank_candidates} budget={budget} "
            f"jev_model={settings.jev_model} positives={len(hybrid_positives)}):"
        )
        print(
            f"  RRF ceiling  recall@100: {recall_at_k(hybrid_positives, 100, presorted=True):.2f}"
            "   (E/E2 can only help cases outside this)"
        )
        print(
            f"  {'arm':<4} {'rep':>3} {'r@10':>5} {'r@20':>5} {f'r@{args.k}':>6} {'MRR':>6} "
            f"{'resc':>5} {'lost':>5}  stage health"
        )
        for (name, r), rows in sorted(arm_results.items()):
            spec = ARMS[name]
            health = []
            for stage, wrapper in arm_stages[(name, r)].items():
                if wrapper is not None:
                    tag = "jev-noul" if stage == "fusion" else spec.rerank
                    distinct = wrapper.distinct_fraction()
                    health.append(
                        f"{stage} {tag} no-opinion {wrapper.no_opinion}/{wrapper.calls} "
                        f"distinct {'-' if distinct is None else f'{distinct:.2f}'}"
                    )
            print(
                f"  {name:<4} {r:>3} "
                f"{recall_at_k(rows, 10, presorted=True):>5.2f} "
                f"{recall_at_k(rows, 20, presorted=True):>5.2f} "
                f"{recall_at_k(rows, args.k, presorted=True):>6.2f} "
                f"{mean_reciprocal_rank(rows, args.k, presorted=True):>6.3f} "
                f"{rerank_rescued_count(hybrid_positives, rows, budget):>5} "
                f"{rerank_lost_count(hybrid_positives, rows, budget):>5}  "
                f"{'; '.join(health) or '-'}"
            )
        print("  rescued/lost are budget-edge crossings against arm A (the fused order).")
        print("  A stage with no-opinion > 0 fell back to its incoming order for those calls.")
        print("  distinct < 1.00 = tied scores; ties keep the incoming (RRF) order.")
        print()

    # Column width derived from the actual ids so a long case id can never
    # collide with the next column (a fixed 28-char width collided in
    # review with a 29-char synthetic id).
    id_col = max(28, max((len(row["id"]) for row in per_case), default=28) + 1)
    print(f"{'case':<{id_col}}{'kind':<10}{'rank':>6}{'best_dist':>12}")
    for row in per_case:
        rank = row.get("rank")
        dist = row.get("best_distance")
        print(
            f"{row['id']:<{id_col}}{row['kind']:<10}"
            f"{'-' if rank is None else rank:>6}"
            f"{'-' if dist is None else round(dist, 4):>12}"
        )

    if args.targeted:
        _report_targeted(targeted_rows)
        if args.hybrid:
            _report_hybrid_targeted(hybrid_targeted_rows)

    usable_negatives = any(negatives)

    # --- grid sweep: coarse visual aid / cross-check, NOT the headline ----
    print(
        f"\nthreshold sweep grid (k={args.k}, step 0.05 — cross-check only, see closed form below):"
    )
    rows: list = []
    if not usable_negatives:
        print("  skipped — no usable off_topic cases")
    elif not positives:
        print("  skipped — no positive cases scored")
    else:
        print(f"{'threshold':>10}{'content_recall':>16}{'offtopic_accept':>18}")
        rows = sweep(positives, negatives, args.k, THRESHOLDS)
        for row in rows:
            print(
                f"{row.threshold:>10.2f}{row.content_recall:>16.2f}{row.off_topic_false_accept:>18.2f}"
            )
        grid_best = separating_threshold(rows)
        if grid_best is None:
            print(
                "  grid cross-check: no row in the swept grid achieves separation (the grid "
                "is coarse — a real interval can fall entirely between two grid points; see "
                "the closed form below for the exact answer)"
            )
        else:
            print(
                f"  grid cross-check: grid found threshold {grid_best:.2f} (coarse; see the "
                "closed form below for the exact interval)"
            )

    # --- closed form: the headline, exact, authoritative -------------------
    # Populated only in the "both sides present" branch below; stays None
    # (and so does the "separation" key in --json) when there was nothing to
    # diagnose — same condition the printed NO RECOMMENDATION branches use.
    diagnosis: SeparationDiagnosis | None = None
    print(f"\nclosed-form separating interval (k={args.k}, exact):")
    if not usable_negatives:
        print(
            "  NO RECOMMENDATION: the golden set has no usable off_topic cases (either "
            "there are none, or every off_topic case returned zero chunks), so recall is "
            "trivially maximised by retrieving everything. Add negatives."
        )
    elif not positives:
        print(
            "  NO RECOMMENDATION: no positive cases were scored (see ERRORS above), so "
            "content recall cannot be measured at any threshold."
        )
    else:
        diagnosis = diagnose_separation(positives, list(zip(negative_ids, negatives)), args.k)
        if diagnosis.blocked_case_ids:
            print("  NO SEPARATION POSSIBLE AT THIS k.")
            print(
                f"  case(s) with no satisfying chunk within their own top-{args.k}: "
                f"{', '.join(diagnosis.blocked_case_ids)}"
            )
            print(
                "  No threshold recovers this: thresholding only removes competing chunks, "
                "it can never let a chunk leapfrog nearer competitors that already excluded "
                "it. Increase --k or fix retrieval ranking — not the threshold."
            )
        elif diagnosis.interval is None:
            print("  NO THRESHOLD SEPARATES CONTENT FROM NOISE (exact — not a grid artifact).")
            print(
                f"  worst content distance {diagnosis.lo:.4f} ({diagnosis.lo_case_id})  >=  "
                f"closest off-topic {diagnosis.hi:.4f} ({diagnosis.hi_case_id})"
            )
            print(
                "  An absolute cosine cutoff cannot work for this model on this corpus — the "
                "next lever is reranking or hybrid retrieval, not a better constant."
            )
        else:
            lo, hi = diagnosis.interval.lo, diagnosis.interval.hi
            margin = hi - lo
            point_display = _display_point(lo, hi)
            n_pos, n_neg = len(positives), len(negatives)
            neg_bests = [min(c.distance for c in chunks) for chunks in negatives if chunks]
            neg_spread = (max(neg_bests) - min(neg_bests)) if len(neg_bests) > 1 else 0.0
            provisional = _is_provisional(n_pos, n_neg, margin, neg_spread)

            header = "SEPARATION FOUND"
            if provisional:
                header += " — PROVISIONAL, DO NOT SHIP"
            print(f"  {header}")
            print(
                f"    worst content distance   {lo:.4f}   ({diagnosis.lo_case_id})   "
                f"n={n_pos} positives"
            )
            print(
                f"    closest off-topic        {hi:.4f}   ({diagnosis.hi_case_id})   "
                f"n={n_neg} negatives"
            )
            print(
                f"    any T in ({lo:.4f}, {hi:.4f}] separates; midpoint {point_display}, "
                f"margin {margin:.4f}"
            )
            if args.k != settings.max_context_chunks:
                print(
                    f"    NOTE: this recommendation is at --k {args.k}. Production's "
                    f"global budget is max_context_chunks = {settings.max_context_chunks} "
                    "— this may describe an operating point production never reaches."
                )

            if provisional:
                print()
                alt = leave_one_out_lo(positives, excluding=diagnosis.lo_case_id, k=args.k)
                print("    This interval is set by ONE positive and ONE negative case.")
                if alt is None:
                    print(
                        f"    (Dropping {diagnosis.lo_case_id} leaves too few positives to "
                        "check what the interval would become.)"
                    )
                elif alt < hi:
                    print(
                        f"    Drop {diagnosis.lo_case_id} and it becomes {_display_point(alt, hi)}."
                    )
                else:
                    print(
                        f"    Drop {diagnosis.lo_case_id} and separation no longer holds at "
                        f"all (next-worst distance {alt:.4f} >= {hi:.4f})."
                    )
                p_pos, p_neg, p_either = order_statistic_risk(n_pos, n_neg)
                print(
                    f"    On order statistics alone, one more off-topic question (making "
                    f"{n_neg + 1}) has a 1-in-{n_neg + 1} chance of falling below {hi:.4f}, and "
                    f"one more positive (making {n_pos + 1}) has a 1-in-{n_pos + 1} chance of "
                    f"exceeding {lo:.4f} — together ~{p_either:.0%} odds the recommendation is "
                    "already dead if the set grows by one of each."
                )
                print(
                    f"    Treat {point_display} as a hypothesis to test, not a value to configure."
                )

    # --- robust finding: survives any resampling, printed unconditionally --
    current = settings.similarity_threshold
    rate = _off_topic_acceptance_rate(negatives, current)
    if rate is not None:
        print(
            f"\n  ROBUST FINDING: the current similarity_threshold ({current:g}) accepts "
            f"{rate:.0%} of off-topic questions in this set."
        )
    print(
        "  Widen the set (>=20 positives, >=10 negatives, negatives drawn from NEAR-domain "
        "topics) before trusting any specific number."
    )

    if args.json:
        separation = (
            None
            if diagnosis is None
            else {
                "lo": diagnosis.lo,
                "hi": diagnosis.hi,
                "lo_case_id": diagnosis.lo_case_id,
                "hi_case_id": diagnosis.hi_case_id,
                "blocked_case_ids": list(diagnosis.blocked_case_ids),
                "k": args.k,
            }
        )
        hybrid_payload = None
        if args.hybrid:
            hybrid_payload = {
                "recall": None,
                "mrr": None,
                "rescued": None,
                "rescued_denominator_all_positives": None,
                "rescued_denominator_eligible": None,
                "rescue_budget": settings.max_context_chunks,
                "n_cases": len(hybrid_positives),
                "targeted": hybrid_targeted_rows if args.targeted else None,
            }
            if hybrid_positives:
                hybrid_payload["recall"] = recall_at_k(hybrid_positives, args.k, presorted=True)
                hybrid_payload["mrr"] = mean_reciprocal_rank(
                    hybrid_positives, args.k, presorted=True
                )
                rescue_budget = settings.max_context_chunks
                hybrid_payload["rescued"] = rescued_count(hybrid_positives, rescue_budget)
                hybrid_payload["rescued_denominator_all_positives"] = len(hybrid_positives)
                hybrid_payload["rescued_denominator_eligible"] = rescue_eligible_count(
                    positives, rescue_budget
                )

        args.json.write_text(
            json.dumps(
                {
                    "model": settings.embedding_model,
                    "k": args.k,
                    "project_id": args.project_id,
                    "corpus": corpus_note,
                    "cases": per_case,
                    "errors": errors,
                    "sweep": {
                        "note": (
                            "coarse cross-check only, NOT the headline — a real separating "
                            "interval can fall entirely between two grid points; see "
                            "'separation' for the exact closed-form answer"
                        ),
                        "rows": [vars(r) for r in rows],
                    },
                    "separation": separation,
                    "targeted": targeted_rows if args.targeted else None,
                    "hybrid": hybrid_payload,
                    "rrf_sweep": sweep_payload,
                    "exact": exact_payload,
                    "per_kind": [
                        {
                            "kind": r.kind,
                            "arm": r.arm,
                            "n": r.n,
                            "recall": {str(k): v for k, v in r.recall.items()},
                            "mrr": r.mrr,
                        }
                        for r in per_kind_rows
                    ]
                    or None,
                    "bm25": (
                        None
                        if not (args.bm25 and bm25_positives)
                        else {
                            "recall": recall_at_k(bm25_positives, args.k, presorted=True),
                            "mrr": mean_reciprocal_rank(bm25_positives, args.k, presorted=True),
                            "holds_answer": sum(
                                sparse_holds_answer(c, ch) for c, ch in bm25_positives
                            ),
                            "n_cases": len(bm25_positives),
                        }
                    ),
                },
                indent=2,
            )
        )
        print(f"\nwrote {args.json}")

    if args.exact and exact_payload is None:
        return None
    if exact_payload is not None and exact_payload["misses"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
