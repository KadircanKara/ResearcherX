# Retrieval eval harness

Measures retrieval quality against the **live dev database**. Measures only —
it never writes.

> **2026-08-10 — numbers recorded before this date are not comparable.** The
> harness simulated top-k *per paper* until production dropped per-paper
> allocation; `--k` is now a global budget defaulting to `max_context_chunks`.
> A recall@5 from the old harness and a recall@5 from this one measure
> different things.

> **2026-09-07 — `rerank_enabled` defaults to True on an operator decision
> that its own measurement does not support.** See "Measured — 2026-09-07"
> below: the stage moved 0/30 answers into the budget and 0/30 out of it, on
> either harness. It improves ORDERING only (global MRR 0.528 -> 0.643). By
> the standard this harness applies to the hybrid arm — see `rescued_count`'s
> docstring, "if it is zero ... the change should not ship" — that is a
> not-yet-earned default, kept deliberately rather than by oversight.

> **2026-12-20 — every compose file now reranks with Jev alone**: top 150
> fused chunks, 50 per request (`RERANK_PROVIDER=jev`, `RERANK_CANDIDATES=150`,
> `JEV_BATCH_SIZE=50`). See "Measured — 2026-11-07". `config.py` keeps the
> Cohere defaults. Those three values reach every harness run through `docker
> compose exec`, so to repeat a Cohere measurement recorded below add
> `-e RERANK_CANDIDATES=100`, and for a one-chunk-per-request Jev one
> `-e RERANK_CANDIDATES=100 -e JEV_BATCH_SIZE=1`.

    docker compose exec -T backend python -m evals.retrieval.run_eval --project-id <uuid>
    docker compose exec -T backend python -m evals.retrieval.run_eval --project-id <uuid> --k 3 --json /tmp/retrieval.json

The `-m` form is required: `pyproject.toml` packages only `app*`, so `evals`
isn't installed and running it by file path fails with
`ModuleNotFoundError: No module named 'app'`.

Flags:

- `--k` — total chunks retrieved globally (default: `max_context_chunks`,
  production's own budget). See "What it measures vs. what production does"
  below for how this harness's query still differs from production's.
- `--project-id` — **required.** Scopes the corpus to one project's papers,
  matching how production always scopes retrieval. There is no unscoped path
  in production, so there is no default here: a run across every project would
  report numbers production cannot produce.
- `--set` — path to an alternate golden-set JSON file (default: `golden_set.json`
  next to this file, same schema as "Adding a case" below).
- `--json` — also write the full per-case results, threshold-sweep grid, and
  closed-form separation to this path. See "Reading the output" for the
  `--json` shape and how it differs from the console report.
- `--targeted` — also measure production's **single-paper** cut (see
  "Targeted mode" below). Costs no extra queries: it re-uses the chunks
  already fetched for the global report. Absent, `main()`'s existing global
  report is unchanged.
- `--hybrid` — also run the hybrid arm (dense pgvector + sparse Postgres FTS,
  fused by weighted RRF) beside the dense-only baseline, and report `rescued`:
  positives whose answering chunk reached the budget **only** via the sparse
  arm. Costs one extra query per positive case, plus one per targeted positive
  when combined with `--targeted`. See "Measured — 2026-08-15" below.
- `--rerank` — also run the Cohere rerank arm over the fused candidates and
  report it beside the hybrid arm. **Requires `--hybrid`** (it reorders a
  fused list; there is no fused list without it) and `COHERE_API_KEY` — the
  harness refuses rather than silently measuring a no-op. Costs one provider
  call per positive case. Reports `rescued@budget` and `lost@budget`: the
  answers the stage moved into and out of `max_context_chunks`. It reports no
  negatives row, and that absence is a result: the stage reorders **admitted**
  candidates only, so off-topic acceptance is arithmetically identical with
  and without it. This arm is always Cohere, which chat no longer uses; the
  Jev arms are under `--arms`. `mention_eval`'s `production-rerank` arm is
  Cohere too, so it no longer shows what chat serves.

## What it measures vs. what production does

The runner's SQL mirrors production's **distance computation** (same `<=>`
cosine operator, same `WHERE model = :model` filter) and, since 2026-08-10,
its **top-k too**: production applies no per-paper ceiling, just
`ORDER BY distance ASC LIMIT max_context_chunks`, which is exactly what
`--k` (default: `max_context_chunks`) simulates here.

Project scoping matches: production scopes retrieval to the current project's
papers (`chat_service._retrieve_paper_chunks` joins on a `scope` CTE built from
that project's paper ids), and `--project-id` is required here for the same
reason. Under the old per-paper top-k an unscoped harness was harmless, since
another project's chunks could not take a slot away from the paper being
measured; under a global top-k they compete for the same fixed budget directly.

Since 2026-10-27 the hybrid arm runs production's own candidate SQL, imported
(`chat_service._hybrid_sql` through `chat_service._dense_query`), with the
project's ready papers as the scope: HNSW plus its `SET LOCAL`s and the
short-scan exact fallback for the whole project, the exact scan for a
targeted (one-paper) scope. Only the sparse tsquery is swapped, for the
OR-of-lexemes candidate. `mention_eval`'s mirror arms run the same imported
SQL on the exact scan. The plain dense arm (`_SQL`) is NOT production's
query: it ranks every chunk in the project, with index scans off, because the
golden-set status check and the threshold sweep need the whole corpus.

One further divergence, beside that tsquery swap:

- **Query reformulation.** Production (`chat_service.py`) reformulates the
  query through a `QueryReformulatorAgent` only when the conversation has
  prior turns — a first turn is already standalone, so the call is skipped
  and the raw question is embedded directly. This harness always embeds the
  golden-set `question` verbatim. Since the golden set is single-turn
  questions, the two paths still agree: there's no reformulation for either
  of them to diverge on. Re-validate this section if the golden set ever
  grows multi-turn cases, or after any change to the reformulator's behavior.

## Targeted mode

    docker compose exec -T backend python -m evals.retrieval.run_eval \
      --project-id <uuid> --targeted

The global report above measures the path production takes when retrieval is
scoped to the whole project. Since 2026-08-10 there is a second production
path: when a turn is scoped to ONE paper — a single `@` mention, or a
project holding only one paper — `chat_service._retrieve_paper_chunks`
swaps in a looser SQL ceiling
(`settings.intra_paper_ceiling`) plus a relative delta cut
(`settings.intra_paper_delta`, via `keep_within_paper`) instead of the global
`similarity_threshold`. `--targeted` is what measures *that* path — the
global report cannot see it at all, because a global top-k across 100 papers
never lets one paper's low-ranked-but-correct chunk through.

**What it simulates.** Each case is scoped to a single paper, the way a
single `@` mention would be:
- `content` / `metadata` / `figure` cases scope to the paper the case names
  (`_scope_to_paper`) — the mention names the right paper.
- `off_topic` cases scope to whichever paper holds the globally nearest
  chunk (`_scope_to_nearest_paper`) — this simulates a user @-mentioning a
  paper that turns out irrelevant to their question, which is exactly the
  scenario `intra_paper_ceiling` exists to contain. There is no "correct"
  paper to scope an off_topic case to, so the worst case (nearest wrong
  paper) is what's measured.

**A `paper_title_contains` needle must be unique.** Production's
single-paper policy (`single_paper = len(paper_infos) == 1` in
`chat_service._retrieve_paper_chunks`) assumes there really is only one
paper in scope — the delta cut is relative to that one paper's own nearest
chunk. If a case's `paper_title_contains` substring matches two or more
papers, `_scope_to_paper` would otherwise blend a second paper's chunks
into the scope, describing a measurement production can never actually
produce. `_targeted_case_status` catches this before it can happen silently:
an ambiguous case is routed to the existing `errors` list (same channel as
"no paper matching ..." in the global report) instead of into
`targeted_rows`, and prints under the `ERRORS (golden-set problems...)`
block naming how many distinct papers it hit. Fix is the same one "Adding a
case" below already asks for: pick a more distinctive substring.

`_production_cut` then applies the cut to that scoped, distance-sorted list
in production's exact order — SQL filters on the ceiling, LIMITs to
`max_context_chunks`, *then* the delta cut runs in Python. The order does
not actually change the result today: ceiling, budget and delta are all
prefix truncations of the same distance-ascending sort, and the delta cut
point depends only on `distances[0]` (the nearest chunk), which no earlier
truncation can move — any ordering yields the same
`min(n_ceiling, n_delta, budget)`. The order is still mirrored deliberately:
if either side ever adds a non-prefix operation (MMR, dedup, a rerank), a
harness that copies production's literal order will surface the divergence
immediately instead of hiding behind today's accidental equivalence. The cut
itself is `keep_within_paper`, **imported** from
`app.services.intra_paper_ranker` rather than reimplemented here, so the
harness can never measure a policy that has drifted from what production
actually ships.

**The metric is survival@cut**: of the positive cases, what fraction still
have their satisfying chunk after the single-paper cut runs
(`kept` chunks), not just somewhere in the paper's full chunk list
(`intra_rank`). A case can show a deep `intra_rank` and still `survive` —
that's the point of the looser ceiling — or show a shallow one and still get
cut, which is a real finding, not a bug to code around.

The report's columns:

- **chunks** — how many chunks the scoped paper contributed (its full
  chunk count for positives; the nearest-paper's chunk count for
  off_topic).
- **intra_rank** — the satisfying chunk's 1-based rank *within that single
  paper's* distance order, before any cut. `-` for off_topic (no satisfying
  chunk is defined for a negative).
- **kept** — how many chunks survive `_production_cut`. For off_topic rows
  this is the ceiling measurement, not a rank: it is what
  `intra_paper_ceiling` lets through when a mentioned paper turns out to be
  the wrong one.
- **survived** — whether the satisfying chunk is still present after the
  cut. `-` for off_topic, same reason as `intra_rank`.

**`kept = 0` on an off_topic row does not mean production returns nothing.**
It means the single-paper cut emptied the mentioned paper's scope — but
`chat_service._retrieve_mentioned_chunks` treats an empty result as forcing
`widened = True` and re-queries the whole project, so production still
answers, from global chunks, instead of returning nothing. This matters for
the "Open finding" below: raising `intra_paper_ceiling`'s scrutiny would push
more off-topic mentions toward `kept = 0`, i.e. toward *this* widen fallback
rather than toward an empty, ungrounded answer — the two are not the same
failure mode, and a tighter ceiling trades one for the other rather than
eliminating a risk outright.

`survival@cut` at the bottom is `survived == yes` count over scored
(non-off_topic) cases — the single number to watch when re-tuning
`intra_paper_delta`. The `ceiling check` line beneath it is the off_topic
side of the same coin: the worst (largest) `kept` count across off_topic
rows, flagged if it exceeds 2 — a large kept-count on a mis-targeted
off_topic case means the ceiling itself is too loose, independent of delta.

In `--json`, this is the `targeted` key (a list of the same per-case rows,
or `null` when `--targeted` wasn't passed).

### Measured — 2026-10-27 (new golden set, per retriever type)

The golden set was replaced on 2026-10-27: 110 cases typed by the retriever
each one stresses. Every number in the "old golden set" blocks below is
denominated in the previous golden set (42 cases in the August blocks, 51 from
2026-09-20) and is not comparable with this block.

| kind | cases | tune | test | what it stresses |
|---|---|---|---|---|
| `paraphrase` | 30 | 20 | 10 | question shares no rare token with its evidence (dense must carry it) |
| `paraphrase_keyword` | 30 | 20 | 10 | paraphrase plus one distinctive keyword |
| `keyword` | 30 | 20 | 10 | exact rare tokens (sparse should carry it) |
| `off_topic` | 20 | 13 | 7 | near-domain negatives |

Run: `docker compose exec -T backend python -m evals.retrieval.run_eval
--project-id fa2ab869-6b13-4b31-be5e-ff0c22652922 --hybrid --bm25 --sweep
--split all --json /tmp/sweep.json` (no rerank, k=60, ~6.5 min). Corpus at
measurement: 99,828 chunks across 2,024 papers, `text-embedding-3-small`.
Hybrid = weights 0.7/0.3, rrf_k=30 (production), fused over a dense pool of
200 and sparse pool of 100.

Per-kind recall@10/@20/@60 and MRR (split=all, 30 cases per kind):

| kind | arm | r@10 | r@20 | r@60 | MRR |
|---|---|---|---|---|---|
| paraphrase | dense | 0.40 | 0.57 | 0.67 | 0.133 |
| | sparse_sql | 0.00 | 0.00 | 0.00 | 0.000 |
| | sparse_bm25 | 0.10 | 0.13 | 0.30 | 0.068 |
| | hybrid_sql | 0.40 | 0.57 | 0.63 | 0.127 |
| | hybrid_bm25 | 0.50 | 0.63 | 0.67 | 0.185 |
| paraphrase_keyword | dense | 0.53 | 0.70 | 0.87 | 0.336 |
| | sparse_sql | 0.17 | 0.17 | 0.27 | 0.058 |
| | sparse_bm25 | 0.53 | 0.63 | 0.83 | 0.327 |
| | hybrid_sql | 0.60 | 0.77 | 0.87 | 0.362 |
| | hybrid_bm25 | 0.70 | 0.87 | 0.93 | 0.388 |
| keyword | dense | 0.57 | 0.67 | 0.77 | 0.375 |
| | sparse_sql | 0.37 | 0.47 | 0.60 | 0.106 |
| | sparse_bm25 | 0.97 | 1.00 | 1.00 | 0.747 |
| | hybrid_sql | 0.63 | 0.70 | 0.80 | 0.498 |
| | hybrid_bm25 | 0.70 | 0.80 | 0.93 | 0.477 |

Macro (unweighted mean over the three positive kinds):

| arm | r@60 | MRR |
|---|---|---|
| dense | 0.77 | 0.281 |
| sparse_sql | 0.29 | 0.054 |
| sparse_bm25 | 0.71 | 0.381 |
| hybrid_sql | 0.77 | 0.329 |
| hybrid_bm25 | 0.84 | 0.350 |

Reading it:

- **Low dense recall on `paraphrase` is by design.** Those questions were
  written to share no rare token with their evidence; 32 of the 60
  paraphrase-type questions are not in their own dense top-10. This is the
  set measuring what it was built to measure, not a retriever regression.
- **The sparse arm is the keyword retriever and the SQL FTS arm is not one**:
  `sparse_sql` (the OR-of-lexemes candidate query `SPARSE_TSQUERY_SQL`, not the
  AND-ed `websearch_to_tsquery` that production still runs) holds the evidence
  for 60% of keyword cases at r@60 against 100% for `sparse_bm25`. Fused,
  `hybrid_bm25` beats `hybrid_sql` on r@60 in every kind (0.67/0.93/0.93
  against 0.63/0.87/0.80), but on `keyword` the fused MRR (0.477) is far
  below bm25s alone (0.747): the 0.7 dense weight drags exact-match hits down.
- Aggregate (all 90 positives): dense r@60 0.77, hybrid_sql 0.77 (rescued
  0/90), bm25s 0.84 with 7 answers gained and 0 lost against sql-fts. The
  bm25s arm was run with weights and k tuned on ts_rank_cd, not on it.
- Threshold sweep and separation: the 0.75 `similarity_threshold` accepts 100%
  of the 20 off-topic cases, and no threshold separates (21 positives have
  no satisfying chunk in their own top-60). The best off-topic distance is
  0.4221; content recall is already 0.37 at threshold 0.40, so some positives
  sit farther out than the nearest off-topic question.

RRF weight x k sweep on the **tune split** (60 positives), macro MRR, bm25s
sparse arm, no rerank (rows w_dense, columns rrf_k):

| w_dense | 5 | 10 | 20 | 30 | 60 | 100 |
|---|---|---|---|---|---|---|
| 0.3 | **0.442** | 0.418 | 0.422 | 0.429 | 0.421 | 0.433 |
| 0.4 | 0.428 | 0.433 | 0.434 | 0.432 | 0.434 | 0.422 |
| 0.5 | 0.415 | 0.421 | 0.420 | 0.422 | 0.420 | 0.414 |
| 0.6 | 0.407 | 0.395 | 0.409 | 0.414 | 0.422 | 0.419 |
| 0.7 | 0.380 | 0.391 | 0.379 | 0.378 | 0.397 | 0.422 |
| 0.8 | 0.349 | 0.351 | 0.384 | 0.374 | 0.377 | 0.384 |

| point | split | macro MRR | macro r@60 | paraphrase MRR / r@60 | paraphrase_keyword MRR / r@60 | keyword MRR / r@60 |
|---|---|---|---|---|---|---|
| best tune (w_dense 0.3, k=5) | tune | 0.442 | 0.85 | 0.080 / 0.60 | 0.421 / 0.95 | 0.824 / 1.00 |
| best tune (w_dense 0.3, k=5) | **test** | 0.345 | 0.87 | 0.156 / 0.70 | 0.352 / 0.90 | 0.527 / 1.00 |
| current (0.7, 30) | tune | 0.378 | 0.87 | 0.187 / 0.65 | 0.467 / 0.95 | 0.479 / 1.00 |
| current (0.7, 30) | **test** | 0.294 | 0.80 | 0.180 / 0.70 | 0.229 / 0.90 | 0.473 / 0.80 |

The tuned point scores 0.051 higher macro MRR than the current setting on the
held-out test split (n=30 positives, best of 36 grid points; not established)
and 0.064 higher on tune. Per kind, on tune it gains on keyword only (0.824 vs
0.479) and loses on paraphrase (0.080 vs 0.187) and paraphrase_keyword (0.421
vs 0.467); on test it gains on paraphrase_keyword (0.352 vs 0.229) and
keyword (0.527 vs 0.473) and loses slightly on paraphrase (0.156 vs 0.180).
The grid is flat within ~0.02 across most of the w_dense 0.3-0.5 band, and
the argmax is not distinguishable from w_dense 0.3-0.4 at any k, so the
choice of k inside it is not resolved by 60 cases, and the test split's n=10
per kind makes every per-kind test cell coarse. No production setting was
changed by this measurement. Consistency check: the (0.7, 30) point
reproduces the `hybrid_bm25` row (macro MRR (2x0.378 + 0.294)/3 = 0.350,
r@60 0.84).

### Measured — 2026-10-27 (HNSW vs exact)

Run: `docker compose exec -T backend python -m evals.retrieval.run_eval
--project-id fa2ab869-6b13-4b31-be5e-ff0c22652922 --hybrid --bm25 --exact`,
with `-e HNSW_EF_SEARCH=<n>` on the exec for each value tried. The project
has 2,024 ready papers and 99,828 chunks; 90 positive cases (30 per kind).

`--exact` runs production's whole-project dense query
(`chat_service._dense_only_sql`, dense_pool 200, gate 0.75) twice per
positive case, once on HNSW and once with `enable_indexscan = off`, and
re-runs the hybrid arm exact. A **miss** is a case whose answering chunk
(`chunk_satisfies`) is in the exact 200-row dense pool and not in the HNSW
one; any miss exits 1. Id-set differences are reported but do not fail the
run, because rows nobody needs cost no answer. `max_scan_tuples` stayed at
100,000, and no HNSW scan fell back to exact in any run (0/90).

| ef_search | misses | cases whose ids differ | exact rows HNSW lacks, mean / max | dense p50 / p95 ms | exit |
|---|---|---|---|---|---|
| 200 | 3 (`subsurface-csqmi-planning`, `drrt-xeon-disks`, `myerson-auction-payment`) | 90/90 | 24.1 / 105 | 12.2 / 21.2 | 1 |
| 400 | 2 (`drrt-xeon-disks`, `myerson-auction-payment`) | 84/90 | 11.6 / 88 | 16.2 / 20.0 | 1 |
| **600** | **0** | 82/90 | 5.8 / 34 | 20.6 / 25.7 | **0** |

Exact search cost 376–391 ms p50 (p95 398–489) in every run, so HNSW at 600
is about 18x faster. Latency is per dense query, timed in the harness
(tracing was not used): the `SET LOCAL`s, the query, and any fallback.

Per-kind r@60 at ef_search 600, HNSW vs exact:

| kind | n | dense hnsw | dense exact | hybrid hnsw | hybrid exact |
|---|---|---|---|---|---|
| paraphrase | 30 | 0.67 | 0.67 | 0.63 | 0.63 |
| paraphrase_keyword | 30 | 0.90 | 0.87 | 0.87 | 0.87 |
| keyword | 30 | 0.77 | 0.77 | 0.83 | 0.80 |

HNSW can score above exact at r@60: when it skips a nearer non-answering
chunk, the answer moves up the list. The three misses at 200 sat in the tail
of the 200-row pool. Hybrid r@60 was the same on both scans at 200 too, so
the misses did not change what reached the 60-chunk budget on this set. The
pool is still the contract, because a miss there is an answer the fusion and
the reranker can never see.

**Shipped:** `hnsw_ef_search` 200 → **600** (`app/core/config.py`). This is
the first value that passes. It costs about 8 ms p50 per dense query over 200.
A confirmation run at the new default, with no env override, reproduced the
600 row exactly (0 misses, 82/90 differing, exit 0), at p50 21.6 / p95
26.8 ms against exact search's 387.7 / 489.1 ms.

ef_search 600 was validated at 100k chunks and 90 positives only. Re-run
`--exact` at scale before trusting it for a 1–2M-chunk project. The migration
that builds the index (`a1b2c3d4e5f7`) spends about 83 s rewriting the chunk
table and building HNSW, and it runs at backend startup, so deploy it while
chat is idle.

### Measured — 2026-08-12 [old golden set, pre-2026-10-27]

The delta sweep that set `intra_paper_delta`. Re-measure after any change to
`EMBEDDING_MODEL`, either `EMBEDDING_*_PREFIX`, or the corpus.

- corpus: 4527 chunks / 100 papers (project `fa2ab869…52922`)
- model: `text-embedding-3-small`; ceiling `0.85`; budget `max_context_chunks = 60`
- golden set: **30 positives** (20 of them in papers larger than the 60-chunk
  budget) and **12 negatives** — clears the harness's confidence gate
  (`_MIN_POSITIVES_FOR_CONFIDENCE = 20`, `_MIN_NEGATIVES_FOR_CONFIDENCE = 10`),
  no `ERRORS` block

| delta | survival@cut | mean kept chunks | mean kept tokens | worst off_topic kept |
|-------|--------------|------------------|------------------|----------------------|
| 0.15  | 0.93 (28/30) | 17.7             | ~7,770           | 28                   |
| **0.20** | **1.00 (30/30)** | **27.5**  | **~12,072**      | 52                   |
| 0.25  | 1.00 (30/30) | 36.2             | ~15,906          | 60                   |
| 0.30  | 1.00 (30/30) | 42.4             | ~18,614          | 60                   |
| 0.35  | 1.00 (30/30) | 46.8             | ~20,545          | 60                   |

**Chosen: 0.20** — the smallest delta losing no answer chunk, and delta is the
cost lever. The two cases that fail at 0.15 are `iot-lowpower-protocols`
(answer at intra-rank 18 of 97, 0.1651 from its paper's nearest chunk) and
`ground-control-station` (rank 11 of 18, 0.1640). 0.1651 is therefore the
exact floor, so 0.20 carries **0.035** of margin — thinner than the 0.05 a
fresh tuning would aim for. Every other positive needs ≤0.1212, and 16 of the
30 answer at intra-rank 1 (required delta 0.0).

**That margin is, if anything, optimistic.** Several of the added questions
are near-verbatim paraphrases of the substring they expect —
`iot-lowpower-protocols`, `episode-duration-obstacle-figure`,
`harvested-power-duration-figure`, `frontier-mesh-clustering` and
`jamming-policy-algorithm` — which biases their `intra_rank` low, because the
question and the answering chunk share surface wording a real user's phrasing
would not. `iot-lowpower-protocols` is one of them *and* is the binding
witness at 0.1651, so a more naturally-worded version of that question would
plausibly need a larger delta, not a smaller one. Treat 0.035 as an upper
bound on the true margin, and prefer questions phrased away from their
substring when adding cases.

**Delta is not the active constraint for every case.** At 0.20,
`marl-security-attacks`, `deadly-triad`, `lazy-agents-reward` and
`hnpfl-fair-comparison` keep exactly 60 chunks — the `max_context_chunks`
budget bound before the delta did. No delta value moves those rows; only the
budget does.

**Open finding — the ceiling, not the delta, is the loose one.** The
`ceiling check` line fires at every delta in the sweep. The 0.85 ceiling was
tuned against three trivially off-topic questions sitting at 0.75–0.86; the
near-domain negatives added here sit at **0.547–0.652**, comfortably inside
it, so at the chosen delta a mis-targeted near-domain question keeps 9–52
chunks of the wrong paper instead of the ≤2 the check wants. That range is the
`kept` column of the nine near-domain `off_topic` rows in the delta-0.20
per-case table — 9 (`offtopic-airworthiness`) to 52
(`offtopic-spray-nozzle`); the `ceiling check` summary line prints only the
worst of them. Delta bounds the damage (worst 28 chunks at 0.15, 52 at 0.20,
60 at 0.25) but cannot fix it — the ceiling is a separate constant and a
separate piece of work.

**Positives and near-domain negatives overlap on this corpus.** The worst
positive's top-60 distance is 0.5871 (`hnpfl-fair-comparison`), and six
negatives sit below it (0.547–0.585). Rewriting them further from the corpus
was attempted and measured: thirteen alternative phrasings all landed in
0.469–0.585, i.e. no genuinely near-domain question on a 100-paper
single-topic UAV library can be pushed above the hardest positive. The
nearest chunk of each was read and none answers its question, so these are
real negatives; the overlap is a property of the corpus, not a defect in the
cases. **Keeping them is a ratified deviation from the plan's Step 2 rule**
("drop or rewrite a negative whose best distance sits below the worst
positive"), signed off by the plan author on the grounds that the rule assumed
a separable corpus and 100 papers on one topic is not one — it is not an
oversight, and it should not be "fixed" back.

**What the closed-form section reports, and why.** That run prints
`NO SEPARATION POSSIBLE AT THIS k`, and the overlap above is *not* the cause.
`run_eval.py` prints that message only when `diagnosis.blocked_case_ids` is
non-empty, and `metrics.diagnose_separation` returns early on blocked cases
before `lo`/`hi` are ever computed — the negatives never enter that decision.
The cause is the four positives with no satisfying chunk inside a global
top-60 (listed below). Separately, and independently of those four, the
overlap *would* leave no interval either: `lo = 0.5871` (worst positive) is
already `>= hi = 0.5474` (closest negative), which is the condition for the
**different** message, `NO THRESHOLD SEPARATES CONTENT FROM NOISE`. Two
distinct findings — do not read the printed blocked-case message as a signal
about negatives quality.

Global report from the same run, for the record: `recall@60 = 0.87`,
`MRR = 0.527`, noise floor `0.5474`. Four positives
(`ground-control-station`, `drl-subagent-decomposition`,
`demand-algorithm-baselines`, `epec-stackelberg`) have no satisfying chunk
inside a *global* top-60 at all, yet all four survive the single-paper cut —
which is precisely the gap `--targeted` exists to measure.

**How to re-run the sweep.** `intra_paper_delta` is a pydantic setting, so
each sweep point is an env override on the exec — no code edit, no restart,
and nothing to remember to put back:

    for d in 0.15 0.20 0.25 0.30 0.35; do
      echo "delta=$d"
      docker compose exec -T -e INTRA_PAPER_DELTA=$d backend \
        python -m evals.retrieval.run_eval \
        --project-id <uuid> --targeted | tail -4
    done

Check the printed `targeted mode (ceiling=... delta=... budget=...)` header
changes across points. If it does not, the override is not reaching the
process and every row is the same delta measured five times. One run costs one
embedding API call per case, so a five-point sweep over ~40 cases is ~200
calls — cheap, but not free; do not re-run it to confirm a documentation edit.

### Measured — 2026-08-15 (hybrid: dense + sparse RRF) [old golden set, pre-2026-10-27]

The sweep that measures the hybrid arm (`--hybrid`). Re-measure after any
change to `EMBEDDING_MODEL`, either `EMBEDDING_*_PREFIX`, the corpus, or the
sparse arm's `tsquery` construction.

- corpus: **4527 chunks / 100 papers** (project `fa2ab869…52922`) — the same
  project the 2026-08-12 delta tuning used, so the two blocks are comparable
- model: `text-embedding-3-small`
- constants in play: `similarity_threshold 0.75`, `intra_paper_ceiling 0.85`,
  `max_context_chunks 60`, `hybrid_dense_pool 200`, `hybrid_sparse_pool 100`;
  swept: `hybrid_sparse_weight` / `hybrid_dense_weight`, `hybrid_rrf_k`,
  `intra_paper_rank_window`
- golden set: unchanged from 2026-08-12 — **30 positives**, **12 negatives**,
  no `ERRORS` block
- dense-only baseline on this set: `recall@60 = 0.87` (26/30), `MRR = 0.527`,
  noise floor `0.5474`

#### First: the dense arm is saturated, the sparse arm is nearly empty

Two corpus facts decide how every number below reads. Measured per golden-set
question against production's own gate (`distance < similarity_threshold`,
`LIMIT hybrid_dense_pool`) and production's own sparse predicate
(`c.tsv @@ websearch_to_tsquery('english', question)`):

| arm | per-question size, 30 positives |
|-----|---------------------------------|
| dense, pooled | **200 on all 30** (pool limit); ungated it is 1824–4146 chunks |
| sparse | **0 on 22 of 30**; 1–5 on the other 8; median **0** |

1. **The dense arm never returns fewer than the pool cap**, so the RRF
   arithmetic the plan worried about binds on every single question. A
   sparse-only chunk at sparse rank 1 scores `w_s/(k+1)`; the dense chunk at
   the budget edge scores `w_d/(k+60)`. Sparse-only admission into a 60-chunk
   budget therefore requires `w_s·(k+60) > w_d·(k+1)`. At the shipped
   `0.7 / 0.3` weights that inequality is `0.3(k+60) > 0.7(k+1)` →
   `17.3 > 0.4k` → **k < 43.25**, i.e. the largest usable integer k is 43.
   It is false for `k = 60` (36 vs 42.7) and true for `k ≤ 43`. The sweep
   below (rescued=2 at k=30, rescued=0 at k=60) is consistent with that
   crossover but does not by itself pin it — the arithmetic does.
   **`rescued = 0` at the default constants was a parameter artifact, not
   evidence against lexical retrieval** — see the sweep.
2. **`websearch_to_tsquery` ANDs every term**, so a full-sentence question
   requires a chunk containing all of its content words. That is why the
   sparse arm is empty on 22 of 30 questions. The answering chunk is present
   anywhere in the sparse arm on **6 of 30** cases — that number, not the
   weights and not `rrf_k`, is the hard ceiling on how much this arm can ever
   contribute on this corpus. Replacing the AND query with an OR-of-lexemes
   query (diagnostic only, not shipped) raises those two figures to **30 of
   30** matched and **26 of 30** with the answering chunk in the sparse
   top-100. The lexical signal exists; the shipped query construction is what
   discards it.

#### Sweep 1 — `hybrid_sparse_weight` × `hybrid_rrf_k` (global scope, `--k 60`)

`survival@cut` is 1.00 (30/30) and worst off_topic `kept` is 52 at **every**
point in this table — neither moves, for reasons given under "What this does
not establish". Only recall, MRR and `rescued` vary.

| w_dense / w_sparse | rrf_k | hybrid recall@60 | hybrid MRR | rescued (of 30 positives) | rescued (of 4 eligible) |
|--------------------|-------|------------------|------------|---------------------------|-------------------------|
| 1.0 / 0.0 (control) | 60 | 0.87 | 0.527 | 0 | 0 |
| 0.9 / 0.1 | 60 | 0.87 | 0.523 | 0 | 0 |
| 0.8 / 0.2 | 60 | 0.87 | 0.543 | 0 | 0 |
| **0.7 / 0.3 (shipped)** | **60** | **0.87** | **0.561** | **0** | **0** |
| 0.6 / 0.4 | 60 | 0.93 | 0.594 | 2 | 2 |
| 0.5 / 0.5 | 60 | 0.93 | **0.608** | 2 | 2 |
| 0.9 / 0.1 | 30 | 0.87 | 0.522 | 0 | 0 |
| 0.8 / 0.2 | 30 | 0.87 | 0.525 | 0 | 0 |
| **0.7 / 0.3** | **30** | **0.93** | **0.562** | **2** | **2** |
| 0.6 / 0.4 | 30 | 0.93 | 0.570 | 2 | 2 |
| 0.5 / 0.5 | 30 | 0.93 | 0.608 | 2 | 2 |
| 0.7 / 0.3 | 20 | 0.93 | 0.538 | 2 | 2 |
| 0.8 / 0.2 | 10 | 0.93 | 0.526 | 2 | 2 |
| 0.9 / 0.1 | 10 | 0.87 | 0.528 | 0 | 0 |
| 0.7 / 0.3 | 10 | 0.93 | 0.533 | 2 | 2 |
| 0.9 / 0.1 | 5 | 0.93 | 0.530 | 2 | 2 |
| 0.8 / 0.2 | 5 | 0.93 | 0.534 | 2 | 2 |
| 0.7 / 0.3 | 5 | 0.93 | 0.536 | 2 | 2 |

**`rescued` never exceeds 2 anywhere in the swept space**, and every point
that reaches 2 reaches it on the same two cases. The pattern matches the
admission inequality above exactly: `rescued` is 2 wherever
`w_s·(k+60) > w_d·(k+1)` holds and 0 wherever it does not. `hybrid_rrf_k` and
`w_sparse` are the same lever here, not two.

#### The binding witnesses

The eligible set is **exactly 4** on this corpus, not "at least 4": the
harness's `rescue_eligible_count` computes the dense arm from `_SQL`, which
applies no distance gate and no pool limit, so in general it can undercount.
It does not here — production's gated dense arm admits ≥200 chunks on every
positive, so its nearest 60 and the ungated nearest 60 are the same set by
construction. Verified per case, not assumed.

| eligible case | dense rank in top-60 | hybrid (0.7/0.3, k=30): fused rank, d_rank, s_rank | outcome |
|---------------|----------------------|----------------------------------------------------|---------|
| `ground-control-station` | absent | 43, `d_rank=None`, `s_rank=1` | **rescued** |
| `demand-algorithm-baselines` | absent | 43, `d_rank=None`, `s_rank=1` | **rescued** |
| `drl-subagent-decomposition` | absent | not in top-60 | not rescued |
| `epec-stackelberg` | absent | not in top-60 | not rescued |

Both rescues are genuine sparse-only admissions (`d_rank is None`) — the
chunk did not pass the dense gate at all and arrived purely on the lexical
arm. The two failures are not a tuning problem: `websearch_to_tsquery`
returns **zero** sparse matches for both of those questions, so no weight and
no `rrf_k` can rescue them. 2 of 4 is the maximum this arm can reach with its
current query construction.

#### Sweep 2 — `intra_paper_rank_window` (targeted / single-paper scope)

At `0.7 / 0.3`, `rrf_k = 30`, budget 60. Note `rrf_k` does **not** bind in
this scope: a single paper contributes 16–127 chunks, and the rescued-in-scope
chunks here are in *both* arms, so they gain from fusion rather than needing
sparse-only admission.

| rank window | survival@cut | mean kept chunks | mean kept tokens (~439/chunk) |
|-------------|--------------|------------------|-------------------------------|
| 1  | 0.63 (19/30) | 1.0  | ~439 |
| 2  | 0.80 (24/30) | 2.0  | ~878 |
| 3  | 0.90 (27/30) | 3.0  | ~1,317 |
| **5**  | **1.00 (30/30)** | **5.0** | **~2,195** |
| 8  | 1.00 (30/30) | 8.0  | ~3,512 |
| 10 | 1.00 (30/30) | 10.0 | ~4,390 |
| 15 | 1.00 (30/30) | 15.0 | ~6,585 |
| 20 | 1.00 (30/30) | 19.7 | ~8,648 |
| 25 | 1.00 (30/30) | 24.1 | ~10,580 |
| **30 (shipped)** | **1.00 (30/30)** | **28.4** | **~12,468** |
| 40 | 1.00 (30/30) | 36.6 | ~16,067 |
| 60 | 1.00 (30/30) | 51.8 | ~22,740 |

**Do not read this table as "ship window = 5."** The deepest fused intra-rank
under hybrid is 5, but that number is produced *by* the sparse arm, and the
sparse arm is silent on 22 of 30 questions. On those 22 the fused order is
literally the dense order — verified by running the control arm
(`w_sparse = 0.0`), whose fused intra-ranks match the dense delta path's
intra-ranks on all 30 cases — and the deepest dense intra-rank is **18**
(`iot-lowpower-protocols`). A window of 5 or 10 would cut that case's answer
on any question phrasing the AND-query misses. **18 is the safety floor;
`intra_paper_rank_window = 30` carries 12 ranks over it.** Windows 20 and 25
are defensible; anything below 20 is not, on this evidence.

#### Is the rank-53 class of failure fixed?

**Improved and, in single-paper scope, materially so — but not fixed.**
Where the sparse arm fires, fusion moves a deep answer to the top of the
paper. At `0.7 / 0.3`, single-paper scope, against the `w_sparse = 0.0`
control:

| case | dense intra-rank | fused intra-rank |
|------|------------------|------------------|
| `iot-lowpower-protocols` | 18 | **1** |
| `ground-control-station` | 11 | **1** |
| `u2o-collision-trigger` | 10 | **1** |
| `demand-algorithm-baselines` | 5 | **1** |
| `frontier-mesh-clustering` | 1 | 2 (slight regression) |

`iot-lowpower-protocols` was the exact binding witness of the 2026-08-12
delta tuning (intra-rank 18 of 97, forcing `intra_paper_delta = 0.20` with
only 0.035 of margin). Under hybrid it answers at rank 1. That is the class
of failure the branch exists to address, and on this corpus it is addressed
— **on the 8 of 30 questions where the sparse arm returns anything at all.**
On the other 22 the hybrid path is bit-for-bit the dense path, and any
rank-53-style failure among them is untouched. Globally, recall moves
0.87 → 0.93 and 2 of the 4 dense misses are recovered; 2 remain missed at
every point in the parameter space.

#### What this measurement does NOT establish

- **It does not establish that hybrid retrieval helps on this corpus in
  general.** 2 rescues on 30 positives, from 8 questions where the lexical
  arm was non-empty, is a small-sample result on a single 100-paper
  single-topic library. Both rescues rest on a single sparse rank-1 chunk
  each.
- **It says nothing about off_topic containment under hybrid.** The
  `hybrid targeted mode` report covers non-negative cases only, by
  construction (`_hybrid_targeted_row` is never built for a negative). The
  worst off_topic `kept = 52` printed in every run above is the **dense
  delta path**, unchanged from 2026-08-12 and unaffected by any hybrid
  constant. Nothing here measures what `intra_paper_rank_window` lets
  through on a mis-targeted paper.
- **`survival@cut = 1.00` is not evidence of hybrid quality.** It is 1.00 at
  every swept point including the `w_sparse = 0.0` control, so it separates
  nothing. It is a regression guard, not a signal.
- **The near-domain overlap of 2026-08-12 is untouched.** The closed-form
  section still prints `NO SEPARATION POSSIBLE AT THIS k` for the same four
  blocked positives; hybrid moves two of them into the budget but the
  harness's separation diagnosis runs on the dense arm only, so that message
  is unchanged by design.
- **Query reformulation is still not simulated** (see "What it measures vs.
  what production does"), and the sparse arm is *more* sensitive to phrasing
  than the dense arm is — an AND-query over a reformulated question can
  match a different number of chunks than over the raw one. The 8-of-30
  sparse hit rate is specific to these verbatim questions.

#### Recommendation (not applied — the constants are the owner's call)

- **`hybrid_rrf_k`: 60 → 30.** This is the only change the measurement
  actually demands. At the owner's stated `0.7 / 0.3` weights, `k = 60`
  blocks sparse-only admission arithmetically, which is what produced the
  `rescued = 0` reading; `k = 30` unblocks it and buys recall 0.87 → 0.93 and
  MRR 0.527 → 0.562 at zero cost. The admission inequality
  (`w_sparse·(k + max_context_chunks) > w_dense·(k + 1)`) flips at
  `k < 43.25`, i.e. the largest usable integer k is 43; 30 keeps 13 ranks of
  margin under that ceiling, not "around k≈35". 20 or 10 also work and are
  not better.
- **Weights: keep `0.7 / 0.3`.** For the record, `0.5 / 0.5` at any `k`
  reaches the same recall and the best MRR in the sweep (0.608 vs 0.562), and
  is the point to consider if MRR is worth more than staying with the stated
  weights. It rescues the same 2 cases — no additional recovery.
- **`intra_paper_rank_window`: keep 30.** Justified against the dense-only
  worst intra-rank of 18, not against hybrid's 5.
- **The real lever is not a constant.** The sparse arm's AND semantics
  discard the signal on 22 of 30 questions. Switching the sparse query from
  `websearch_to_tsquery` to an OR-of-lexemes form takes the arm from 8/30 to
  30/30 non-empty and from 6/30 to 26/30 with the answering chunk present.
  That is a one-line change to the query with a much larger measured
  headroom than any weight, and it must be swept and re-measured on its own
  before shipping — an OR query also admits far more noise, which nothing
  here measures. A BM25 base-image migration should not be evaluated until
  after that.

#### How to re-run

    # weight × rrf_k grid
    for w in 0.0 0.1 0.2 0.3 0.4 0.5; do
      d=$(python3 -c "print(round(1-$w,1))")
      for kk in 60 30 20 10 5; do
        docker compose exec -T \
          -e HYBRID_SPARSE_WEIGHT=$w -e HYBRID_DENSE_WEIGHT=$d -e HYBRID_RRF_K=$kk \
          backend python -m evals.retrieval.run_eval \
            --project-id <uuid> --hybrid --targeted | grep -E "recall|rescued"
      done
    done

    # rank-window sweep
    for win in 5 10 15 20 25 30 40 60; do
      docker compose exec -T -e INTRA_PAPER_RANK_WINDOW=$win backend \
        python -m evals.retrieval.run_eval \
        --project-id <uuid> --hybrid --targeted | grep -A1 "hybrid targeted mode"
    done

Check the printed `hybrid arm (w_dense=… w_sparse=… rrf_k=…)` and
`hybrid targeted mode (rank_window=…)` headers change across points — if they
do not, the override is not reaching the process and every row is one point
measured N times. The weights must sum to exactly 1.0 or `Settings` refuses
to start. One run is ~one embedding call per case plus one per targeted
positive (~72 calls on this set), so a full grid is not free.

### Measured — 2026-08-22 (fresh baseline, k=30 hybrid RRF in place) [old golden set, pre-2026-10-27]

The first full re-baseline since `hybrid_rrf_k` moved 60 → 30 on 2026-08-15.
Command: `--targeted --hybrid`, no env overrides, shipped constants.

- corpus: **4594 chunks / 102 papers** (project `fa2ab869…52922`) — the same
  project as every block above, two papers larger
- model: `text-embedding-3-small`; answering model `gpt-4.1-mini`
- golden set unchanged: 30 positives, 12 negatives, no `ERRORS` block

| arm | recall@60 | MRR | rescued |
|---|---|---|---|
| dense-only | 0.87 (26/30) | 0.527 | — |
| **hybrid** | **0.93 (28/30)** | 0.528 | **2/30 — 2 of the 4 cases dense actually missed** |

**The `rrf_k` change is confirmed live, and it is the whole story of this
run.** On 2026-08-15 the sparse arm measured `rescued = 0` at k=60 and the
README recorded why: with the dense arm saturating the pool, a sparse-only
chunk could only enter the budget if
`w_sparse·(k + max_context_chunks) > w_dense·(k + 1)`, which is false at k=60.
At k=30 it is true, and the arm now rescues 2 of the 4 positives dense misses
outright — recall 0.87 → 0.93 for one constant, with MRR unmoved (0.527 →
0.528, i.e. the rescues land near the budget edge, which is exactly where a
rescued chunk should land).

Unchanged and still the two open problems:

- `similarity_threshold = 0.75` accepts **75%** of off-topic questions (9 of
  12). Better than the 100% recorded on the 4-paper corpus, but not a guard
  rail. The closed form still reports `NO SEPARATION POSSIBLE AT THIS k`,
  blocked by the same four positives (`ground-control-station`,
  `drl-subagent-decomposition`, `demand-algorithm-baselines`,
  `epec-stackelberg`) — all four of which survive the single-paper cut.
- targeted mode: survival **1.00 (30/30)**, mean kept 27.6 chunks / ~12.1k
  tokens, worst off-topic kept **52** — the ceiling is still the loose
  constant, exactly as the 2026-08-12 block predicted. Hybrid targeted:
  survival 1.00, mean kept 28.4.

Companion harnesses on the same corpus, same day:

- `resolver_eval`: **4/4 resolved, 4/4 fell through** — the safety property
  holds on a corpus two papers larger than the one it was authored against.
- `mention_eval`, production arm: representation **1.00** (nearest pairing) /
  **0.97** (seeded), both-sides **1.00** / **0.93**, real comparisons **1.00**
  both-sides with zero shut-outs. The production arm reads 0.97/0.93 where the
  `mirror-0.75` arm reads 0.93/0.87 — that gap is the per-paper candidate
  guarantee, which the mirror cannot see, and it is the reason the production
  arm exists.
- `evals/metadata`: 5/6 correct, 1 wrong (authors), **0 hallucinated**.

### Measured — 2026-09-07 (rerank: Cohere cross-encoder over the fused candidates) [old golden set, pre-2026-10-27]

    docker compose exec -T backend python -m evals.retrieval.run_eval \
        --project-id <uuid> --hybrid --rerank
    docker compose exec -T backend python -m evals.retrieval.mention_eval --project-id <uuid>

100-paper project, 4,594 chunks, `text-embedding-3-small`, `rerank-v3.5`,
`rerank_candidates=100`, `max_context_chunks=60`.

**Global arm (30 positives):**

    dense-only   recall@60: 0.87    MRR: 0.527
    hybrid       recall@60: 0.93    MRR: 0.528
    reranked     recall@60: 0.93    MRR: 0.643
    rescued@60: 0/30    lost@60: 0/30

**Mention arm** — `production-rerank` against `production`, all three
pairings:

    pairing            repr   both   survival   mean kept   other share
    synthetic          1.00   1.00     1.00        57.6      0.42 -> 0.42
    seeded             0.97   0.93     1.00        56.4      0.28 -> 0.29
    real comparisons   1.00   1.00     1.00        55.6      0.39 -> 0.39

Every representation figure is IDENTICAL to `production`. Off-topic
containment is identical too (33.0 mean kept, 0.75 papers represented), which
is not a coincidence and not a bug: the stage reorders admitted candidates, so
it cannot change how many chunks clear the gate on an off-topic question.

**What this measures, and what it does not.** The rerank improves the ORDER
the model reads its excerpts in — a 22% relative MRR gain, so the answering
chunk sits higher in the catalog and takes a lower citation number — and
changes NOTHING about which chunks reach the model. Zero crossings in either
direction, on either harness.

Two mechanical reasons, both worth knowing before re-running this:

- **The budget is 60 of 100 scored candidates**, so there are only 40
  positions of headroom. A rescue requires the answering chunk to sit in fused
  ranks 61-100 AND to be promoted past 40 competitors.
- **The four missing cases are not reachable by ranking at all** at this k.
  `ground-control-station`, `drl-subagent-decomposition`,
  `demand-algorithm-baselines` and `epec-stackelberg` have no satisfying chunk
  anywhere in their own top-60; the closed-form section of the same run says
  no threshold recovers them either.

So a zero here is weaker evidence against the stage than the hybrid arm's zero
would have been: the experiment had little room to show an effect. Raising
`rerank_candidates` above 100, or measuring at a smaller `--k`, would give the
stage room to move something. Neither has been run.

**The interaction that was checked and did not fire.** The rerank reorders
exactly the candidates `apply_per_paper_floor` then pins, so the risk was that
a promoted chunk from one mentioned paper would crowd out the other paper's
floor. `repr` and `both` are unchanged across all three pairings, so it does
not — the floor pins per paper regardless of the order it is handed.

## Jev experiment arms (`--arms`)

Compares TypeSafe Jev, a pointwise "System One" decision model, with the
current ranking stages. Arms are defined in `arms.py`, and every one runs
through production's `rank_candidates`, so the harness and `ChatService` share
one composition.

    docker compose exec -T backend python -m evals.retrieval.run_eval \
      --project-id <uuid> --hybrid --arms A,B,C,D,E,E2 --jev-repeats 2

| Arm | Fusion | Rerank (top `RERANK_CANDIDATES`) |
|---|---|---|
| A | RRF | none |
| B | RRF | Cohere `rerank-v3.5` (the `config.py` default) |
| C | RRF | Jev noul (what the compose files run) |
| D | RRF | Jev score (4 ordered levels) |
| E | Jev noul over every candidate | none |
| E2 | Jev noul over every candidate | Cohere |

- Jev arms need `DECISIONS_API_KEY` (an OpenRouter key); B and E2 need
  `COHERE_API_KEY`. The harness refuses to run without the key an arm needs.
  Jev is called at `https://openrouter.ai/api/v1/systemone` with model
  `~typesafe/jev-latest`; `/chat/completions` rejects that model.
- Output starts with an **RRF ceiling recall@100** line: what the fused list
  holds at all. Fusion arms (E, E2) can only reorder it, so a low ceiling caps
  them.
- Then one row per (arm, repeat): recall@10, recall@20, recall@k, MRR, and
  **rescued/lost at the 60-chunk budget, always against arm A**.
- `--jev-repeats N` reruns every Jev arm N times with fresh Jev calls, because
  Jev is not deterministic (about 0.01 run to run). Cohere is memoised across
  repeats; E and E2 share Jev fusion answers within a repeat.
- **Health column, per arm and stage**, e.g.
  `fusion jev-noul no-opinion 0/38 distinct 0.41; rerank cohere no-opinion 0/38 distinct 0.98`.
  - `no-opinion > 0` means that stage failed open on those calls (the order
    fell back to the incoming one); read the `jev_rerank_failed_open` logs.
    An arm with failed-open calls measures a mix, not the scorer.
  - `distinct < 1.00` means tied scores. Jev answers at 2-decimal resolution
    and sorting is stable, so ties keep the incoming RRF order.

### Measured — 2026-11-07 (Jev in batches of 50)

150 answerable questions over `fa2ab869-…` (2,024 papers), run live and traced.
Candidates were dense + bm25s fused 1:1 at k=60, NOT `config.py`'s `postgres`
sparse arm at 0.7/0.3 and k=30. The dev compose file has used these search
settings since 2026-12-20; the prod one has not. No cutoff. Latency is the median of the rerank stage;
cost is per question. Batching is `JEV_BATCH_SIZE=50`.

| order | recall@60 | MRR | missed | latency | cost |
|---|---|---|---|---|---|
| no rerank | 0.913 | 0.451 | 13 | - | - |
| Cohere, top 100 | 0.920 | 0.673 | 12 | 0.75s | $0.0040 |
| Cohere, top 150 (2026-12-02) | 0.947 | 0.685 | 8 | 0.81s | $0.0053 |
| Cohere + Jev blend, top 100 | 0.933 | 0.727 | 10 | 0.72s | $0.0057 |
| Jev all, then Cohere | 0.953 | 0.687 | 7 | 1.26s | $0.0087 |
| Jev, top 100 | 0.933 | 0.737 | 10 | 0.47s | $0.0017 |
| **Jev, top 150** | **0.960** | **0.772** | **6** | **0.49s** | **$0.0026** |
| Jev, all (~277) | 0.967 | 0.783 | 5 | 0.51s | $0.0047 |

Jev top 150 is what the compose files run. Scoring every candidate finds one
more answer for 80% more cost.

Recall@60 / MRR by kind:

| order | paraphrase | paraphrase_keyword | keyword |
|---|---|---|---|
| Cohere, top 150 | 0.84 / 0.477 | 1.00 / 0.745 | 1.00 / 0.832 |
| Jev, top 150 | 0.88 / 0.723 | 1.00 / 0.827 | 1.00 / 0.765 |

- **Cohere still orders pure keyword questions better** (0.832 against 0.765).
- **Batching gained and lost no answer** against one request per chunk, on any
  pool. Jev all went from 4.68s to 0.51s and from $0.0077 to $0.0047. Top 150
  had no live one-per-chunk run (its 2.6s and $0.0042 are estimates).
- **Scores move with the rest of the batch** (median Spearman 0.76 against one
  request per chunk), so a cutoff belongs to one pool, batch size and model.
- All requests of a question must succeed (3 for the top 150), or the whole
  call fails open to the fused order.

Cutoffs on the top 150, batched, 50 off_topic questions:

| cutoff | recall@60 | kept | off_topic empty |
|---|---|---|---|
| none | 0.960 | 60.0 | 0/50 |
| 0.3 | 0.960 | 31.6 | 33/50 |
| 0.4 | 0.960 | 24.1 | 35/50 |
| 0.5 | 0.960 | 18.2 | 37/50 |
| 0.575 | 0.960 | - | at least 40/50 |

The lowest answering chunk scored 0.63. 0.45 was the value used for the answer
check (`evals/groundedness/README.md`, "Measured — 2026-11-07"). **No cutoff is
on**: a single-paper scope has no guaranteed rows, so a cutoff can drop every
chunk of an `@`-mentioned paper, and the turn then searches the whole library.
The golden set has no mentions, so nothing here measures that.

### Measured — 2026-11-04 (seven rank orders, off_topic only)

The golden set grew to 200 cases: 50 per kind, split 20 tune / 30 test, after
30 new `off_topic` questions joined the 20 already there. Run by a one-off
script, not in this repo, over `fa2ab869-…`: dense + bm25s fused at 1:1, k=60,
the same candidates as the on-topic comparison, NOT production's default
`postgres` sparse arm. Jev answered every candidate once, so the three Jev
windows share one set of scores. 0 fail-opens, 0 retries.

Recall and MRR do not exist here (no answering chunk), so this reports scores.
"Empty" = questions where nothing clears the threshold, out of 50.

| order | median top score | empty at a low cutoff | empty at a high cutoff |
|---|---|---|---|
| no rerank | no relevance score | - | - |
| Cohere | 0.160 | 30 at 0.2 | 38 at 0.3 |
| Cohere + Jev blend | no single score | - | - |
| Jev, then Cohere | 0.175 | 27 at 0.2 | 37 at 0.3 |
| Jev top 100 | 0.075 | 31 at 0.1 | 39 at 0.3 |
| Jev top 150 | 0.080 | 29 at 0.1 | 38 at 0.3 |
| Jev all | 0.120 | 23 at 0.1 | 37 at 0.3 |

- **Without a cutoff, every order sends the full 60 excerpts on all 50
  questions.** bm25s has no distance gate and always returns its 100, so the
  smallest candidate list is 100 even for "How do I start a sourdough starter".
  The dense gate only thins the dense half (under 60 rows on 12 questions).
- A wider Jev window exposes more false positives: at 0.5, 3 questions clear it
  on the top 100 and 6 on all candidates.

Paired with the on-topic Jev scores saved on 2026-11-02 (same candidates, 150
positives, t=0 reproduces the recorded recall). Scores are from two Jev runs;
Jev varies about 0.01 run to run. Kept = mean excerpts per on-topic question.

| Jev window | cutoff | recall@60 | kept | off_topic empty |
|---|---|---|---|---|
| top 100 | none | 0.933 | 60.0 | 0/50 |
| top 100 | 0.3 | 0.933 | 23.9 | 39/50 |
| top 150 | none | 0.960 | 60.0 | 0/50 |
| top 150 | 0.3 | 0.960 | 29.6 | 38/50 |
| all | none | 0.967 | 60.0 | 0/50 |
| all | 0.3 | 0.967 | 35.9 | 37/50 |
| all | 0.4 | 0.967 | 28.7 | 40/50 |
| all | 0.5 | 0.953 | 23.2 | 44/50 |

- Jev loses nothing on tune up to at least 0.7, which loses 3 of 86 answers on
  test (0.5 loses 2). The lowest answering chunk scores 0.40 across both splits.
  0.3 was picked after seeing test, so it has no clean held-out reading.
- Cosine distance does not get there: the dense sweep at 0.50 rejects 36/50
  off_topic and drops dense recall@60 from 0.83 to 0.79.

Cohere, scored on the same saved candidates (300 calls, 0 fail-opens). t=0
reproduces the recorded recall exactly and MRR within 0.003.

| arm | cutoff | recall@60 | answers lost | kept | off_topic empty |
|---|---|---|---|---|---|
| Cohere | none | 0.920 | - | 60.0 | 0/50 |
| Cohere | 0.07 | 0.920 | 0 | 52.5 | 12/50 |
| Cohere | 0.2 | 0.900 | 3 | 34.6 | 30/50 |
| Cohere | 0.3 | 0.880 | 6 | 24.2 | 38/50 |
| Jev, then Cohere | none | 0.953 | - | 60.0 | 0/50 |
| Jev, then Cohere | 0.1 | 0.953 | 0 | 48.5 | 11/50 |
| Jev, then Cohere | 0.3 | 0.920 | 5 | 26.1 | 37/50 |

Cohere's answering chunks reach as low as 0.039 (5th percentile 0.295), against
Jev's 0.40 (5th percentile 0.82), so its scores overlap off_topic far more. With
at least 40/50 off_topic emptied: Jev all 0.967, Jev top 150 0.960, Jev top 100
0.933, Jev then Cohere 0.893, Cohere 0.873.

Real answers, 2026-11-04: `evals.groundedness.run_eval` over all 200 cases on
production's path with `SPARSE_BACKEND=bm25s`, weights 0.5/0.5, k=60,
`FUSION_MODE=jev`, `RERANK_ENABLED=false`, with and without
`RERANK_MIN_SCORE=0.3`. gpt-5-mini answering, gemini-2.5-flash-lite judging, one
sampled run per arm, 0 errored cases, 0 fail-opens.

| | no cutoff | Jev 0.3 |
|---|---|---|
| off_topic refused | 47/50 | 47/50 |
| off_topic excerpts, mean | 60.0 | 0.6 |
| on-topic refused | 9/150 + 1 partial | 1/150 |
| on-topic evidence reached the model | 137/150 | 144/150 |
| on-topic excerpts, mean | 58.6 | 35.6 |
| on-topic unsupported claims | 9/673 | 9/651 |
| gpt-5-mini input tokens (uncached) | 13.8M (4.4M) | 11.5M (2.6M) |

- **The cutoff does not raise the refusal rate.** The model already refuses
  47/50 when handed 60 excerpts. Three different questions leak in each arm.
- **The on-topic gain is the paper resolver, not the cutoff.** The resolver
  scoped 9 of 50 paraphrase questions, all 9 to the wrong paper, on spans such as
  "a uav swarm with" and "for multi robot exploration". Without a cutoff that
  gave 8 refusals. With one, a wrong paper's chunks score below 0.3, the scope
  empties, and the turn falls back to global, which recovered 7 of the 9.
- On the other 141 on-topic questions the arms match: evidence 137 and 137,
  refusals 1 and 2, unsupported claims 9/623 and 9/671.
- `run_eval` skips the resolver, so its recall cannot see this.

Resolver fix, same day: a >=4-word title run now also has to cover 2/3 of its
title or hold a word no other title has (`paper_resolver._names_its_paper`).
Measured on the 2,024-paper library:

| | before | after |
|---|---|---|
| golden-set questions that scope to a paper | 9/200, all wrong | 0/200 |
| full-title questions: right / wrong / fell through (300) | 158 / 43 / 99 | 286 / 3 / 11 |
| first 6 title words: right / wrong / fell through (284) | 210 / 31 / 43 | 146 / 0 / 138 |

Those 9 questions rerun without a cutoff: 9/9 search globally and answer, and the
evidence reached the model on 8. That matches the cutoff arm's on-topic gain, so
the cutoff's on-topic advantage was the resolver bug. The two rule thresholds were
chosen after seeing every golden-set question, so the 0/200 is not held out.
`resolver_eval` now holds these 9 as negatives: 13/13 fall through, 2/4 positives
resolve. Both misses are author questions that also fell through before the fix.


## Multi-mention mode

    docker compose exec -T backend python -m evals.retrieval.mention_eval \
      --project-id <uuid> [--per-case] [--json /tmp/mention.json]

A SEPARATE module (`mention_eval.py`, with its pure helpers in
`mention_metrics.py`), because every code path in `run_eval.py` assumes a
scope of one paper. This one builds a TWO-mention scope for every golden-set
case and runs production's mention path end to end: it imports
`apply_per_paper_floor` from `app.services.mention_ranker`, `keep_within_paper`
/ `keep_within_rank_window` from the rankers, and mirrors
`chat_service._hybrid_rows` / `_dense_only_rows` exactly — same `<=>`
operator, same `WHERE c.model = :model` filter, same jsonb scope CTE, same
`max(hybrid_dense_pool, pool)` dense LIMIT against a fixed
`hybrid_sparse_pool`, same `pool = max_context_chunks + floor * len(scope)`,
same Python-side budget. It reads only; it never writes.

**The question it exists for.** `chat_service._retrieve_paper_chunks` picks
its SQL cutoff from the SIZE of the scope: `single_paper = len(paper_infos)
== 1` gets the loose `intra_paper_ceiling` (0.85), two or more mentions fall
back to the global `similarity_threshold` (0.75) applied to each paper
individually. A paper whose nearest chunk sits at 0.78 therefore contributes
everything when named alone and nothing when named beside a second paper, and
`apply_per_paper_floor` cannot repair it — the floor reorders candidates, it
cannot resurrect rows SQL never returned.

**The arms.**

| arm | gate | shape |
|---|---|---|
| `status-quo` | flat `similarity_threshold` (0.75) | what ships: one query over the merged scope, then the floor |
| `policy-A` | flat `intra_paper_ceiling` (0.85) | identical to the status quo except the cutoff |
| `policy-B` | per-paper | each mentioned paper queried ALONE (so it gets production's single-paper treatment: the 0.85 SQL ceiling and its own dense/sparse pools), ADMITTED only if its own nearest chunk clears 0.75, cut by production's own single-paper cut, then merged and floored |
| `policy-B*` | per-paper | policy B with the admission gate at 0.85 instead — separates "which gate admits the PAPER" from "which gate retains its CHUNKS", and costs no extra query |

**Policy B is SIMULATED in the harness.** It never shipped, so its admission
decision (`mention_metrics.admitted_papers`) and its merge
(`mention_metrics.merge_round_robin`) have no production function to import.
Everything else policy B uses is production's. The merge interleaves the
per-paper rankings by position rather than sorting the union by distance,
because under hybrid retrieval each paper's list is a fused RRF rank computed
against that paper's own pools and those ranks are not comparable across
papers; sparse-only admissions have no distance at all. Read every policy-B
number as "the design, as this harness reconstructs it", not as a measurement
of shipped code.

**Pair construction is deterministic — no RNG that varies between runs.** For
each of the golden set's 30 positives the first mention is the paper the case
names, and the second is either:

- `nearest` — the OTHER paper whose own nearest chunk is closest to the
  question. The hard, realistic "compare these two" case: the second paper is
  the one the question already drags in.
- `seeded` — a paper drawn from the project with `random.Random(case.id)`
  over a SORTED id list. The contrast case: a second mention the question has
  no reason to touch. Same paper on every re-run.

`off_topic` negatives have no answering paper, so their first mention is the
paper holding the globally nearest chunk (matching `run_eval`'s
`_scope_to_nearest_paper`) and their second is the next nearest — a user
mentioning two papers on a question the library cannot answer.

**The metrics.** `repr` is the fraction of MENTIONED papers contributing at
least one chunk, denominated in paper-slots rather than cases (with two
mentions, "one of the two vanished" is the failure, and a per-case boolean
hides which shape it had); `both` is the per-case version. `ans-zero` is the
fraction of cases where the paper that HOLDS the answer contributed nothing —
the harmful shape. `survival` uses the golden set's own predicate
(`golden_set.chunk_satisfies`, via `metrics.first_satisfying_rank`) against
the FINAL budget. `other share` is the mean fraction of the delivered budget
taken by the non-answering mentioned paper. The `gate band` table at the
bottom counts mentioned papers whose own nearest chunk lands in
`[similarity_threshold, intra_paper_ceiling)` — the only papers the status quo
and policy A can possibly treat differently, so it bounds the whole question.

### The REAL comparison arm (`comparison_set.json`)

The two pairings above are SYNTHETIC: the golden set's questions each ask
about one paper, and the second mention is bolted on. That left the regime
that actually motivates `@A ... @B` unmeasured — the 2026-08-18 block below
records it as its own biggest gap. `comparison_set.json` closes it. It holds
real "how do @A and @B differ" questions, authored from the corpus, whose
answer is genuinely SPLIT across two papers.

    docker compose exec -T backend python -m evals.retrieval.mention_eval \
      --project-id <uuid> --per-case            # comparisons run by default
    ... --comparison-set <path>                 # a different case file
    ... --skip-comparisons                      # synthetic pairings only

**It is a NEW file, not an addition to `golden_set.json`.** Every number in
this README's "Measured" blocks is denominated in that set's 30 positives and
12 negatives; adding cases to it would silently invalidate all of them. The
synthetic pairings are kept for the same reason — they are what the
2026-08-18 numbers were taken with.

**The schema** (loader: `comparison_set.py`, `load_comparison_set`). Each
case carries `id`, `question`, and then TWO of everything:
`paper_a_title_contains` / `expect_a_substrings` and
`paper_b_title_contains` / `expect_b_substrings`. Ground truth is per SIDE
because the question's answer is per side: "did paper A's half reach the
model" and "did paper B's" are different questions, and a comparison where
only one half arrived is exactly the failure this arm exists to catch.
`ComparisonCase.side("a")` projects one half into a `golden_set.Case`, so
`chunk_satisfies` / `first_satisfying_rank` score it unchanged — the matching
predicate is shared, never reimplemented. The loader rejects a case whose two
needles nest (`"Partial Replanning"` vs `"Partial Replanning for …"` name one
paper), and the harness additionally rejects at run time a case whose two
needles resolve to the same paper *in this corpus*, or whose named paper holds
no chunk containing its substrings — those reach `ERRORS`, never a score.

**Authoring rules.** Substrings are copied literally out of
`paper_chunk_embeddings.text` and every one must be verified against the
corpus before the case ships (`chunk_satisfies` needs ALL of a side's
substrings in ONE chunk, so multi-substring sides must be checked for
co-occurrence, not just presence). Prefer pairs that genuinely DISAGREE — a
question where retrieving only one paper produces a confidently wrong answer
is the one worth measuring. A shared title keyword is not evidence that two
papers discuss the same thing; read the chunks. Fewer real cases beat more
invented ones: a case whose "answer" is not in the paper poisons every future
measurement.

**The metrics** (its own table, because the synthetic arms' `ans-zero` /
`other share` have no meaning here — both papers are answering papers).
`repr` is unchanged. `both` is the fraction of questions where BOTH halves of
the answer reached the budget — the headline. `side surv` is the same thing
denominated in sides (2 per case), so one lost half reads as one lost side
rather than one lost case. `shut out` is the fraction of cases where a paper
the USER named contributed zero chunks — a distinct failure from the answer
being missed, because the user typed both mentions. `min share` is the share
of the delivered budget held by the LESS represented named paper: 0.0 means
one was shut out, 0.5 means an even split. Unlike `other share`, a small value
here is a defect, not a cost. The `gate band` table gains a
`comparison paper (real)` row: each named paper's own nearest chunk measured
against the BLENDED question that names both — the datum the synthetic arms
structurally cannot produce.

### Measured — 2026-08-18 (multi-mention gate) [old golden set, pre-2026-10-27]

- corpus: **4527 chunks / 100 papers** (project `fa2ab869…52922`) — the same
  project the 2026-08-12 and 2026-08-15 blocks used
- model: `text-embedding-3-small`; `hybrid_retrieval=True`
- constants: `similarity_threshold 0.75`, `intra_paper_ceiling 0.85`,
  `intra_paper_rank_window 30`, `mention_per_paper_floor 5`,
  `max_context_chunks 60`
- golden set: unchanged — **30 positives**, **12 negatives**, no `ERRORS` block
- 60 two-mention scopes per arm for positives (30 per pairing), 24 for negatives

**Positives, second mention = nearest OTHER paper (n=30):**

| arm | repr | both | ans-zero | survival | mean kept | other share |
|---|---|---|---|---|---|---|
| status-quo | 1.00 | 1.00 | 0.00 | 1.00 | 57.6 | 0.42 |
| policy-A | 1.00 | 1.00 | 0.00 | 1.00 | 58.9 | 0.42 |
| policy-B | 1.00 | 1.00 | 0.00 | 1.00 | 57.1 | 0.51 |
| policy-B* | 1.00 | 1.00 | 0.00 | 1.00 | 57.1 | 0.51 |

**Positives, second mention = seeded random paper (n=30):**

| arm | repr | both | ans-zero | survival | mean kept | other share |
|---|---|---|---|---|---|---|
| status-quo | 0.93 | 0.87 | 0.00 | 1.00 | 57.5 | 0.27 |
| policy-A | 0.95 | 0.90 | 0.00 | 1.00 | 59.7 | 0.28 |
| policy-B | 0.97 | 0.93 | 0.00 | 1.00 | 54.8 | 0.47 |
| policy-B* | 1.00 | 1.00 | 0.00 | 1.00 | 56.3 | 0.49 |

**`off_topic` negatives, scoped to two papers (n=12; containment, lower is
better):**

| arm | mean kept | worst kept | papers repr |
|---|---|---|---|
| status-quo | 33.0 | 60 | 0.75 |
| policy-A | **44.6** | 60 | 0.92 |
| policy-B | 43.2 | 60 | 0.75 |
| policy-B* | 43.6 | 60 | 0.92 |

**Gate band `[0.75, 0.85)` — where the status quo and policy A can differ at
all:**

| role | n | in band | worst nearest-chunk |
|---|---|---|---|
| answer paper | 30 | **0** | **0.6163** |
| second mention (nearest) | 30 | 0 | 0.5476 |
| second mention (seeded) | 30 | 2 | 0.7632 |
| off_topic anchor + second | 36 | 6 | 0.9467 |

#### What the numbers say

**1. The harm the policy change was proposed to fix does not occur on this
corpus.** `ans-zero` is 0.00 and `survival` is 1.00 in all four arms and both
pairings. The answering paper's own nearest chunk never exceeds **0.6163**,
i.e. it clears the strict 0.75 gate with 0.134 of headroom on the worst of 30
questions, and NO answering paper lands in the contested band. The paper that
holds the answer is never the one shut out.

**2. Policy A never displaced an answering chunk either.** No arm produced a
survival regression against the status quo (`survival_regressions` printed
nothing at any point). The finding that would have killed policy A outright
did not appear.

**3. The dominant cause of a mentioned paper getting nothing is the CANDIDATE
POOL, not the gate.** Four paper-slots came back empty under the status quo,
all in the seeded pairing, all second mentions. Their causes, from
`--json` plus a direct probe of the fused candidate list:

| case | second paper's nearest chunk | first fused rank of that paper | SQ | A | B | B* | cause |
|---|---|---|---|---|---|---|---|
| `hybrid-split-federated` | 0.6925 | 72 at BOTH gates | ✗ | ✗ | ✓ | ✓ | pool |
| `nemo-mobility` | 0.6837 | 91 at both gates | ✗ | ✗ | ✓ | ✓ | pool |
| `iot-lowpower-protocols` | 0.7557 | absent at 0.75, 89 at 0.85 | ✗ | ✗ | ✗ | ✓ | gate AND pool |
| `drl-subagent-decomposition` | 0.7632 | absent at 0.75, 57 at 0.85 | ✗ | ✓ | ✗ | ✓ | gate |

The pool is `max_context_chunks + floor * len(scope)` = **70** here. Two of
the four papers sit comfortably INSIDE the 0.75 gate (0.6925, 0.6837) and
still contribute nothing, because the other mentioned paper owns the first 72
and 91 fused ranks respectively. `apply_per_paper_floor` can only pin what
reached it. **The pool's `floor * len(scope)` headroom (10 rows) makes the
floor real only when the second paper's best chunk sits within that many ranks
of the budget edge; when it does not, the representation guarantee silently
does not hold.** That is a property of shipped code, measured here for the
first time, and no gate change addresses it — policy A fixes exactly ONE of
the four, and `iot-lowpower-protocols` shows a paper that policy A admits into
the SQL result and that still contributes nothing.

**4. What policy A actually buys is off-topic noise.** It moves representation
0.93 → 0.95 on the contrast pairing (one paper-slot in sixty) and changes
nothing at all on the realistic pairing. On the negatives it raises mean kept
from 33.0 to **44.6** chunks (≈ +5.1k tokens per turn at ~439 tokens/chunk)
and pulls the second mentioned paper into the context on 0.92 of slots instead
of 0.75. Six of the 36 off_topic-scoped papers sit in the band, against zero
answering papers — **the contested band on this corpus is populated almost
entirely by papers that do not answer the question.** That is the same open
finding the 2026-08-12 block records against `intra_paper_ceiling` itself
(near-domain negatives sit at 0.547–0.652, well inside 0.85), reaching the
multi-mention path.

**5. Policy B trades the answering paper's depth for representation.** B and
B* apply production's single-paper cut per paper, so the answering paper is
capped at `intra_paper_rank_window` = 30 chunks; `other share` therefore rises
0.27 → 0.47/0.49 on the seeded pairing, i.e. roughly half the budget goes to a
paper the question is not about. Survival is unaffected (the worst answering
chunk sits at intra-rank 18 — the 2026-08-12 measurement), so this is a cost
paid in context, not in answers. B* is the only arm that reaches repr 1.00,
and it does so by fixing the pool problem (a per-paper query gives each paper
its own pool), not by moving a threshold.

#### Recommendation (not applied — the constants are the owner's call)

**Keep the status quo.** Nothing here justifies policy A: it fixes one
paper-slot in sixty on a synthetic contrast pairing, changes nothing on the
realistic one, and costs +11.6 chunks of off-topic context per mis-mentioned
turn. The 0.85 ceiling was measured for single-paper scope (2026-08-12) and
this measurement gives no reason to extend it — the band it opens holds six
non-answering papers and zero answering ones on this corpus.

Policy B is not justified EITHER, on these numbers: it fixes two paper-slots
the status quo loses and loses two the status quo also loses, while handing
half the budget to the non-answering paper. Its useful half is the per-paper
QUERY (each paper gets its own candidate pool), not the per-paper admission
GATE — B* isolates that, but B* is policy A's gate plus policy B's shape and
inherits A's off-topic cost.

**The finding worth acting on is not a threshold at all**: the floor's
representation guarantee is defeated by pool exhaustion in 3 of 60 paper-slots
here, at a gate that admits the paper. If representation is worth defending,
the lever is the candidate pool (or a per-paper query), and it should be
measured on its own — this run does not sweep it.

#### What this measurement does NOT cover

- **No genuine two-paper QUESTION exists in the golden set.** Every positive
  is a question about ONE paper; the second mention is synthetic. A real
  "compare @A and @B" turn embeds a blended query, under which BOTH papers'
  nearest-chunk distances could sit higher than anything measured here — which
  is exactly the regime where the 0.75/0.85 band would start to matter. This
  is the single biggest gap, and closing it means adding comparison questions
  to the golden set, not re-running this.
- **Two mentions only.** The API caps `mentioned_paper_ids` at 10. A 5-paper
  scope divides the same 60-chunk budget five ways and has a pool of
  `60 + 5*5 = 85`; nothing here says how representation behaves there.
- **One corpus, one model.** 100 papers on a single topic (UAV/RL),
  `text-embedding-3-small`. Every distance in this block is model-specific in
  exactly the way `similarity_threshold` and `intra_paper_ceiling` are.
- **Query reformulation is still not simulated** (see "What it measures vs.
  what production does"). Multi-turn mention scoping is untouched.
- **The widen path is not measured.** Every arm runs
  `_retrieve_mentioned_chunks`'s NARROW branch (`widened=False`). The empty-
  scope fallback that forces `widened=True` was never triggered: no arm
  returned zero chunks for any case.
- **Nothing here measures answer QUALITY.** `survival` says the answering
  chunk reached the budget; it says nothing about whether the model used it,
  nor whether the extra off-topic chunks policy A admits degrade the answer.
- **`policy-B` is a reconstruction.** Its admission rule and merge are harness
  code; a shipped policy B could differ in both.

#### How to re-run

    docker compose exec -T backend python -m evals.retrieval.mention_eval \
      --project-id <uuid> --per-case --json /tmp/mention.json

Every gate is read from `settings` at call time, so the arms follow an env
override the same way production does — e.g.
`-e SIMILARITY_THRESHOLD=0.80` moves the status-quo arm AND the band table's
lower bound together. Check the printed `gates:` header changes across points,
or every row is one configuration measured N times. One run costs one
embedding call per case (~42) and ~14 queries per case.

### Measured — 2026-08-18b (REAL two-paper comparisons) [old golden set, pre-2026-10-27]

Same corpus, model, gates and arms as the 2026-08-18 block above; the
synthetic pairings re-ran identically, so these rows are directly comparable
to that block's. New input: **10 real comparison questions**
(`comparison_set.json`), each naming two papers that genuinely differ on the
thing asked, with per-paper ground truth for each half. Zero `ERRORS` — every
case's two papers resolved uniquely and every substring was found in a chunk
of the paper it was attributed to.

| arm | repr | both | side surv | shut out | mean kept | min share |
|---|---|---|---|---|---|---|
| status-quo (0.75 flat) | 1.00 | **1.00** | 1.00 | 0.00 | 55.6 | 0.39 |
| policy-A (0.85 flat) | 1.00 | **1.00** | 1.00 | 0.00 | 56.4 | 0.39 |
| policy-B (per-paper, admit 0.75) | 1.00 | **1.00** | 1.00 | 0.00 | 55.8 | 0.47 |
| policy-B\* (per-paper, admit 0.85) | 1.00 | **1.00** | 1.00 | 0.00 | 55.8 | 0.47 |

Gate band, the row the synthetic arms could not produce:

| role | n | in band | worst nearest-chunk |
|---|---|---|---|
| answer paper (single-paper question) | 30 | 0 | 0.6163 |
| **comparison paper (real, blended query)** | **20** | **0** | **0.4364** |

**1. The hypothesis behind the gap was wrong, in the safe direction.** The
2026-08-18 block reasoned that a real comparison question "embeds a blended
query under which BOTH papers' nearest-chunk distances could sit higher than
anything measured here — exactly the regime where the 0.75/0.85 band would
start to matter." The opposite happens. Across 20 named-paper slots the worst
nearest chunk is **0.4364**, against 0.6163 for the single-paper questions:
naming both papers in one question pulls BOTH of them *closer*, because the
question text carries vocabulary from each. Zero comparison papers land in the
band, so the gate choice is even more academic on real comparisons than on the
synthetic pairs. This does not generalize beyond a single-topic corpus — every
pair here shares a research area, which is why a blended query still lands
near both — but the specific worry that motivated the gap is not what happens.

**2. No named paper was ever shut out, and no half of an answer was ever
lost.** `shut out` 0.00 and `both` 1.00 in all four arms. The failure this arm
was built to detect — the user names two papers, one of them contributes
nothing, and the model answers half the question with total confidence — did
not occur once on this corpus.

**3. Real comparisons split the budget far more evenly than synthetic pairs,
without any policy change.** `min share` 0.39 under the status quo means the
less-represented named paper still holds ~22 of 60 chunks; the synthetic
`seeded` pairing's non-answering paper held 0.27 of the budget and the
`nearest` pairing's 0.42. The floor is not what produces this — the raw
ranking does, because both papers are genuinely relevant to the query. Policy
B's per-paper query raises it to 0.47 (near-even) at no measured benefit,
since both halves already survive everywhere.

**4. The deepest surviving half sat at rank 35 of 60** (`coverage-area-
decomposition`, side A), with `drl-map-input-representation` next at 28. Two
cases therefore have less than half the budget in reserve; a smaller
`max_context_chunks` would start losing halves of comparisons well before it
started losing single-paper answers (worst intra-rank there is 18, per
2026-08-12). That is the margin worth watching, not the gate.

**What this arm still does not cover.** Ten questions on one 100-paper,
single-topic corpus with one embedding model. Every pair shares a research
area — cross-domain comparisons ("compare @a UAV paper and @a compiler
paper") are not represented and are exactly where a blended query could
plausibly land far from both. Answer QUALITY is not measured: `both` says both
halves reached the model, not that the model used them or attributed them
correctly. Only two mentions, as with the synthetic arms. And the floor policy
itself is still not isolated — the arm measures the whole path, so it cannot
say which chunks the floor pinned versus which the ranking would have
delivered anyway.

## Scoping is no longer measured here

This section used to document `shortlist_eval.py`: a harness that measured
whether an LLM (`PaperTargeterAgent`) picked the right paper to scope
retrieval to, from a two-arm (dense + lexical-title) candidate shortlist.
That whole layer — the shortlist, the titles-only targeter call, and its
eval harness and fixture — was deleted on 2026-08-18. Retrieval scope is now
set only by explicit `@` mentions the user picks, plus a binary widen/don't
-widen decision (`ScopeWidenerAgent`) — see `respond()` in
`app/services/chat_service.py` and `app/agents/scope_widener.py`. There is no
longer an inference step to score.

**The numbers that killed the targeter (measured 2026-08-18, 30-question
golden set):**

| approach | correct | wrong paper (holds no answer) | abstained |
|---|---|---|---|
| `PaperTargeterAgent` | 9/30 | **11/30** | 10/30 |
| nearest dense chunk, rank 1, unconditionally | 22/30 | 8/30 | 0/30 |

The targeter saw titles only — a title is a lossy index of contents — and on
more than a third of content questions it confidently scoped retrieval to a
paper that did not hold the answer, which is worse than not scoping at all:
an empty target falls through to unscoped global retrieval, but a *wrong*
target actively excludes the paper that does hold the answer. Simply always
taking the nearest chunk's paper was a better blind guess (22/30) and was
still wrong on 8/30 — good enough to show a title- or embedding-based guess
has a real ceiling, not good enough to ship. Both blind signals were dropped
rather than arbitrated between; see CLAUDE.md and
`docs/superpowers/specs/2026-08-18-paper-mentions-design.md` for the full
argument.

`run_eval.py` below still measures whether the answering chunk reaches the
context budget once a scope is chosen (global, or SINGLE-paper via
`--targeted` — see "Targeted mode" below; `_scope_to_paper` and
`_scope_to_nearest_paper` only ever scope to one paper). Multi-mention scope,
including the `apply_per_paper_floor` round-robin policy, is measured by a
SEPARATE module in this package — `mention_eval.py`, added 2026-08-18; see
"Multi-mention mode" below. `run_eval.py` itself still does not import
`mention_ranker` and is not the place to add it: its every code path assumes a
scope of one paper. There is no longer a paper-scoping layer above either of
them to measure separately.

## Adding a case

Edit `golden_set.json`. Ground truth is **substrings, not chunk ids** — ids are
regenerated on every re-index, so id-based truth would rot immediately.

    {"id": "unique-slug", "kind": "paraphrase", "split": "tune",
     "question": "...",
     "paper_title_contains": "distinctive part of the title",
     "expect_substrings": ["phrase that must appear in a correct chunk"]}

`kind` is named for the retriever the case exercises: `paraphrase` (dense
should win), `paraphrase_keyword` (a paraphrase that also carries a
distinctive term; hybrid should win), `keyword` (a bare keyword query) or
`off_topic`. `split` is required and is `tune` or `test`: the RRF sweep
chooses its point on `tune` only and `test` checks it afterwards. `keyword`
(the distinctive term, which must appear in the question) is required on
`paraphrase_keyword` cases and rejected on every other kind. A case passes
when a retrieved chunk is from the expected paper **and** contains **every**
listed substring.

Before committing, run the validator against the dev project. It checks that
exactly one paper holds all the substrings (across every chunk, whatever its
title), that this paper's title contains `paper_title_contains`, and that the
question does not leak the evidence's rare tokens:

    docker compose exec -T backend python -m evals.retrieval.validate_golden_set \
      --project-id <uuid> --set evals/retrieval/golden_set.json

**Do not add two-paper comparison questions here.** They go in
`comparison_set.json`, which has its own loader, its own schema (two title
needles, two substring lists) and its own arm — see "The REAL comparison arm"
above. Editing `golden_set.json` changes the denominator of every "Measured"
block in this file.

**Verify your substring exists in the target paper before adding it** — not
just anywhere in the corpus. A count across the whole corpus can be nonzero
while your case is still unwinnable, if every hit is in a *different* paper
than the one `paper_title_contains` names — `chunk_satisfies` requires both
conditions on the *same* chunk. Join through `papers` to check the real
condition:

    docker compose exec -T db psql -U researcherx -d researcherx -c \
      "select count(*) from paper_chunk_embeddings c join papers p on p.id = c.paper_id \
       where p.title ilike '%distinctive part of the title%' and c.text ilike '%your phrase%';"

**Prefer a tight substring over a loose one.** A phrase that appears in a
large fraction of the paper's own chunks (e.g. a word like "segmentation" in
a paper that's *about* segmentation) can pass at k=5 by pure luck, no matter
which 5 chunks retrieval happens to return — hypergeometric odds, not
retrieval quality. Roughly: for a paper with `N` chunks and `K` of them
containing your substring, the probability a *random* 5-chunk draw already
contains a hit is `1 - C(N-K, 5) / C(N, 5)`. Aim for a phrase specific to the
actual answering passage (a named dataset, a distinctive multi-word phrase),
not any word that happens to recur throughout the paper.

`off_topic` cases carry no expectations — they assert that nothing relevant
exists, and they are what make a separating threshold measurable at all. The
runner refuses to compute one without usable negatives.

## Reading the output

- **the per-case table** (`case  kind  rank  best_dist`):
  - **rank** is the chunk's 1-based position in `simulate_retrieval`'s
    distance-sorted global top-`k`, so a non-`-` rank is always `<= --k` —
    there's no larger pool to rank within. (Before 2026-08-10, when this
    simulated top-k *per paper*, a legitimate rank could exceed `--k`; a
    global top-k has no such headroom, by construction.)
  - **`-`** means three different things depending on the column and row: for
    a positive/metadata/figure case, a `-` rank means no satisfying chunk
    survived this case's own top-`k` (it may still exist elsewhere in the
    corpus — see `best_dist` on that same row); for an `off_topic` case,
    `rank` is always `-` because negatives have no "satisfying chunk" to
    rank; and `best_dist` is `-` only when a case retrieved zero chunks at
    all (corpus empty for that model). Don't read a `-` as "zero" or as
    "identical to the row above" — check which column and which kind.
  - **best_dist** is the closest distance among *all* chunks in the whole
    corpus that satisfy the case — **not top-k-aware**. It ignores whether
    nearer chunks crowd the satisfying chunk out of the top-`k` that
    production (and `rank`) actually use, so it can report a small,
    encouraging number for a case whose rank is `-`. Do not read a small
    `best_dist` next to a `-` rank as "so lower the threshold" — that's
    precisely the inference the closed-form section below refuses to make
    (see "NO SEPARATION POSSIBLE AT THIS k"). The `--json` dump's per-case
    `topk_distance` field is the top-k-aware equivalent, and `blocked` says
    outright whether that number exists.
- **recall@k** / **MRR** — the retrieval *ceiling*: no distance cutoff is
  applied, only the global top-k. The LLM can ignore an irrelevant chunk but
  cannot use one that never arrived, so this is the metric that matters most
  — but pair it with the closed-form section below for what a real
  `similarity_threshold` cutoff actually leaves production with, and see the
  console's own printed caveat (no cutoff; `k` is a global budget matching
  production's `max_context_chunks`).
- **noise floor** — the closest distance any off-topic question achieved. A
  threshold is only meaningful below this and above the content distances.
- **threshold sweep grid** — a fixed 0.05-step table, kept as a coarse visual
  aid and cross-check. It is **not** the authoritative answer: a real
  separating interval can be narrower than the grid step and fall entirely
  between two sampled points, in which case the grid reports "no row
  achieves separation" even though an exact one exists (this happened on
  this harness's own first live corpus — see "Findings" below). Read
  "no row in the swept grid achieves separation" as exactly that claim about
  the grid, not as "no absolute cutoff can work for this model" — for that,
  read the closed-form section. In `--json`, this is the `sweep` key, whose
  `note` field repeats this in-band; `sweep.rows` is the raw grid.
- **closed-form separating interval** — the exact, authoritative computation
  the grid was only approximating: the precise `(lo, hi]` interval within
  which every threshold achieves full content recall and zero off-topic
  acceptance, computed directly rather than sampled. In `--json`, this is the
  `separation` key (`lo`, `hi`, `lo_case_id`, `hi_case_id`,
  `blocked_case_ids`, `k`); it is `null` when there was nothing to diagnose
  (no usable negatives, or no scored positives). Three outcomes:
  - **NO SEPARATION POSSIBLE AT THIS k** — a positive case's satisfying
    chunk doesn't survive its own top-k at all, for any threshold. The fix
    is `--k` or retrieval ranking, not the threshold.
  - **NO THRESHOLD SEPARATES CONTENT FROM NOISE** — a genuine, exactly
    computed non-separation (the worst content distance is >= the closest
    off-topic distance). The next lever is reranking or hybrid retrieval,
    not a better constant.
  - **SEPARATION FOUND** — an interval exists. It prints as **PROVISIONAL,
    DO NOT SHIP** unless there are at least 20 positives *and* at least 10
    negatives *and* the margin exceeds the spread of the negatives that
    define it. A narrow interval on a small golden set is usually set by one
    case on each side (the report shows a leave-one-out check: what the
    interval becomes if the deciding positive case is dropped) and can
    evaporate the moment the set grows — the printed order-statistics odds
    quantify exactly how fragile it is. If `--k` isn't production's own
    operating point (`max_context_chunks`), the report also names that
    divergence explicitly (see "What it measures vs. what production does").
- **ROBUST FINDING** — the current `similarity_threshold`'s off-topic
  acceptance rate on this set, printed unconditionally. Unlike the
  interval above, this survives resampling: it doesn't depend on finding an
  exact boundary, only on whether today's threshold already admits noise.

Results are model-specific. Re-baseline after any change to
`EMBEDDING_MODEL` or either `EMBEDDING_*_PREFIX`.

## `sparse_backend` and the harness guard

Chat's lexical arm is selected by `SPARSE_BACKEND`. The dev compose file sets
`bm25s` with `HYBRID_DENSE_WEIGHT=0.5`, `HYBRID_SPARSE_WEIGHT=0.5` and
`HYBRID_RRF_K=60` (since 2026-12-20); `config.py` and the prod compose file keep
`postgres` at 0.7/0.3 and k=30. `run_eval --hybrid` and the `mention_eval`
mirror arms execute the Postgres `tsv` SQL directly, so under `bm25s` they would
report a backend that is not serving. `arms.sparse_backend_refusal` makes them
refuse to run unless `sparse_backend == postgres`, so in the dev container every
`--hybrid` command in this file now needs:

    docker compose exec -T -e SPARSE_BACKEND=postgres \
      -e HYBRID_DENSE_WEIGHT=0.7 -e HYBRID_SPARSE_WEIGHT=0.3 -e HYBRID_RRF_K=30 \
      backend python -m evals.retrieval.run_eval --project-id <uuid> --hybrid

The `--bm25` arm is NOT chat's bm25s path: it fuses through its own
`fuse_with_bm25`, a second implementation, so `run_eval` still has no arm that
measures what dev chat serves. Routing it through `ChatService._hybrid_rows` is
open work. The dev switch was an operator decision, to run Jev on the search
settings it was measured with. `evals/groundedness` does run the real path.

## Findings

Dated measurements from the live dev corpus at the time this branch's final
review was fixed: **2026-08-05**, corpus **122 chunks / 4 papers** (the dev
corpus has since grown to 100 papers — see the warning at the top of this
file), model **nomic-embed-text**. These numbers also predate the
2026-08-10 move to a global top-k (see "What it measures vs. what production
does") and are not comparable to a current run for either reason. Re-baseline
(re-run and update this section) after any change to `EMBEDDING_MODEL`,
either `EMBEDDING_*_PREFIX`, or the corpus.

- **Per-paper top-k was chunk-count-blind — the biggest finding this harness
  produced, and the direct motivation for removing the per-paper ceiling on
  2026-08-10.** `segmentation-datasets`'s answering chunk sat at distance
  0.2048 — among the closest in the entire corpus — but at within-paper rank
  18 of 67, so it never surfaced at `--k` 5, 8, or 12; it needed `--k 20`.
  Seventeen chunks from its own 67-chunk paper outranked it. A 67-chunk paper
  and a 12-chunk paper received the same per-paper budget of `k`, so large
  papers were starved in proportion to their size. No threshold could fix
  this: threshold-filtering and top-k-selection are both nearest-prefix
  operations on the same distance-sorted list (see
  `metrics.topk_satisfying_distance`'s docstring for the proof), so a chunk
  already excluded from the unfiltered top-k could never be recovered by any
  threshold. Production now applies no per-paper ceiling at all, which
  removes this failure mode outright rather than just tuning around it.
- **Robust finding**: `similarity_threshold = 0.75` (the shipped default)
  accepted **100%** of off-topic questions in this golden set — the opposite
  of a working guard rail. Survives resampling in the sense that it doesn't
  depend on finding an exact separating boundary, only on whether the
  threshold already admits noise, which it did for every negative case in
  the set at the time.
- **Measured baseline** (`--k 5` per paper — this harness's old semantics,
  this corpus, this model): `recall@5 = 0.88`, `MRR = 0.589`, noise floor
  `0.4749`. Not comparable to a `recall@5` from this harness post-2026-08-10
  (see the warning at the top of this file); read it only as what the
  per-paper simulation reported at the time.

This section records a historical finding; it does not change retrieval
behavior. The per-paper ceiling it describes has since been removed from
production; a fresh baseline against the current (100-paper) corpus, at
`--k = max_context_chunks`, is separate work.
