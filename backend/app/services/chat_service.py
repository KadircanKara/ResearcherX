"""ChatService — orchestrates the RAG chat pipeline for one user message.

Yields SSE event dicts: {event, data} where data is a JSON string.
All DB sessions are created internally (called from a streaming HTTP handler
whose FastAPI session closes immediately after yielding the EventSourceResponse).
"""

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from datetime import datetime, timezone

from pydantic import BaseModel
from sqlalchemy import TextClause, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.chat_agent import ChatAgent, ChatAgentInput, ChunkContext, PaperMetaContext
from app.agents.query_reformulator import QueryReformulatorAgent, ReformulatorInput
from app.agents.scope_widener import ScopeWidenerAgent, WidenerInput
from app.core import observability
from app.core.config import settings
from app.core.logging import log
from app.db.models import Bm25IndexState, Paper, PaperStatus, _now
from app.db.session import SessionLocal
from app.services import bm25_store
from app.services.citation_attribution import (
    expand_grouped_citations,
    split_prose_segments,
    strip_misattributed_citations,
)
from app.services.conversation_service import ConversationService
from app.services.embedding_service import EmbeddingService
from app.services.hybrid_ranker import fuse_rrf, keep_within_rank_window
from app.services.intra_paper_ranker import keep_within_paper
from app.local_rag.rerank import CohereReranker
from app.services.mention_ranker import apply_per_paper_floor
from app.services.jev_reranker import JevReranker, build_jev_reranker
from app.services.rerank_ranker import Reranker, rank_candidates
from app.services.paper_resolver import ResolvablePaper, resolve_papers_with_evidence

_HISTORY_TOP_K = 5

_CITATION_RE = re.compile(r"\[(\d+)\]")

# Words that make a question possibly about a paper's authors, year or venue.
# Deliberately over-broad: "who" and "when" fire on plenty of ordinary content
# questions, and that is the correct bias. A false positive costs 3,158 tokens
# — what every turn paid before this routing existed. A false negative makes
# the model report that a paper does not state its authors, because the block
# it was given had none.
#
# "cit" and "dat" are truncated stems, not typos. The whole words "cite" and
# "date" miss real inflections in exactly the harmful direction: "citing" and
# "dating" diverge from them one letter after the stem (a vowel change, not a
# suffix), so no boundary fix closes the gap — only a shorter stem does.
# Truncating costs more over-firing ("cit" also matches "city"/"citizen",
# "dat" also matches "data"/"database" — the latter common in these papers
# anyway) which is the harmless direction under this module's own rule.
#
# "newest"/"latest"/"oldest"/"recent"/"earliest" ask for a paper by its
# relative year without naming a year, or any word above ("which paper is
# the newest?") -- the same false-negative risk, so the same word-start-only
# anchoring applies and "recent" also catches "recently".
#
# "citation" was removed: "cit" above already matches it as a prefix, so
# keeping both listed the same signal twice, not two signals.
_METADATA_KEYWORDS = (
    "author",
    "wrote",
    "written",
    "who",
    "year",
    "when",
    "dat",
    "publish",
    "publication",
    "venue",
    "journal",
    "conference",
    "proceeding",
    "cit",
    "newest",
    "latest",
    "oldest",
    "recent",
    "earliest",
)
# Anchored at word START only, with no trailing boundary. A trailing \b would
# stop "author" matching "authors", "cite" matching "citations" and "publish"
# matching "published" — each a real metadata question falling silently into
# the false-negative case. The cost is over-firing on words that merely begin
# the same way ("whole" fires "who"), which is harmless.
_METADATA_RE = re.compile(r"\b(?:" + "|".join(_METADATA_KEYWORDS) + ")", re.IGNORECASE)

# A bare year ("Summarize the 2023 paper") names a paper by a field with no
# English synonym -- there is no word that means "year" the way "who" means
# "author", so no keyword could ever catch this. Anchored at BOTH ends,
# unlike every pattern above: a 4-digit run embedded in a longer number (an
# arXiv id, a page range, a version string) is not a year and carries no
# metadata intent, so the deliberate over-firing the rest of this module
# trades on does not apply to bare digits -- this pattern is precise on
# purpose, not broad on purpose.
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


def _matches_keyword_or_year(text: str) -> bool:
    return bool(_METADATA_RE.search(text) or _YEAR_RE.search(text))


def needs_paper_metadata(question: str, prior_messages: list[dict]) -> bool:
    """Whether this turn should carry paper authors, year and venue.

    Those three fields are 57% of the PAPERS block's tokens (3,158 of 5,529 at
    100 papers) and exist solely to answer questions about them — the block is
    their only permitted source, and the chat prompt forbids reading them out
    of excerpts.

    Two ways a question can ask for them: an English keyword ("who wrote")
    or a bare year ("the 2023 paper"). The superlatives in
    _METADATA_KEYWORDS ("newest", "latest", ...) are a special case of the
    first: they name a paper by relative year without naming a year, or any
    other keyword, at all.

    KNOWN LIMITATION, accepted on purpose: a question that REFERENCES a
    paper's metadata without using any of these words -- "What does Kara's
    paper say...", "the ICRA paper" -- does not fire. A corpus-derived token
    check (author surnames, venue acronyms) was built and then reverted: it
    collided with ordinary language in three separate rounds -- first
    word-y venue tokens that turned out to be this domain's own subject
    vocabulary ("learning", "networks", "control"), then author surnames
    themselves (measured: 10 of 266 real surnames on the live corpus collide
    with a common English word -- "how", "park", "chen", "wang", among
    others -- and "how" alone opens a large share of all questions). The
    list of collisions grows with every paper added, silently, with nothing
    to flag when a new author erodes the saving again. It also bought less
    than it cost: naming the author in the ANSWER-TIME block never scoped
    anything; it only let the model repeat a name for chunks it had already
    been handed some other way. The retrieval-layer half of that problem is
    now solved by `paper_resolver`, which does resolve "Kara's paper" to a
    paper id -- and note how: on the ATTRIBUTION CONSTRUCTION ("by X",
    "X et al.", "X's paper"), never on a bare corpus token, which is exactly
    what makes it survive the collisions this list could not. Do not
    reintroduce corpus tokens here to "fix" the remaining gap, or the same
    three collision classes return.

    A pronoun-only follow-up such as "and that one?" carries no keyword or
    year at all, so the previous USER message is consulted. One turn only:
    two turns later the intent has lapsed, and widening the window trades a
    growing number of false positives for a shrinking set of real cases.
    """
    if _matches_keyword_or_year(question):
        return True
    for message in reversed(prior_messages):
        # .get, not [] — a malformed entry (missing a key) must not raise and
        # fail the whole chat turn over a token optimisation. Not reachable
        # today (every construction site here supplies both keys), but this
        # runs on the hot path of every turn, so it degrades instead of
        # trusting the caller.
        if message.get("role") == "user":
            # Only the most recent user turn — assistant text does not carry
            # intent, and an answer that happens to mention authors must not
            # keep the full block alive.
            return _matches_keyword_or_year(message.get("content") or "")
    return False


def conversation_context(
    question: str, prior_messages: list[dict], history_hits: list[dict], *, max_chars: int
) -> list[dict]:
    """The earlier messages one turn carries: older hits, then a recent window.

    The window is the newest run of whole messages within `max_chars`, so its
    size never depends on how long the conversation is. It is contiguous: an
    oversized message ends it instead of leaving a gap that reads as if two
    distant turns followed each other. The newest message always stays, even
    over the cap, because a follow-up is usually about it.

    `history_hits` is how anything older still reaches the model, when it is
    similar to the question. Hits already in the window are dropped, and so is
    the question itself, whose just-saved row can come back at distance ~0.
    The rest go BEFORE the window because they are older than all of it.
    """
    window: list[dict] = []
    used = 0
    for message in reversed(prior_messages):
        used += len(message["content"])
        if window and used > max_chars:
            break
        window.append(message)
    window.reverse()

    seen = {(m["role"], m["content"]) for m in window} | {("user", question)}
    older = [h for h in history_hits if (h["role"], h["content"]) not in seen]
    return older + window


def renumber_citations(text: str, max_n: int) -> tuple[str, dict[int, int]]:
    """Renumber an answer's citation markers to 1..N by first appearance.

    The model cites by position in the retrieval catalog it was handed, so an
    answer with four sources arrives reading "[8], [14], [21], [27]". Those
    positions are invisible to the reader and mean nothing — papers carry no
    number of their own. Renumbering by order of appearance, rather than
    ascending, is what stops the prose reading "as shown in [2] ... and [1]".

    Markers inside code are left completely alone. This is load-bearing, not
    tidiness: renumbering rewrites every in-range marker, so an unguarded pass
    would turn `arr[8]` in a snippet into `arr[3]`. The same guard fixes a
    pre-existing bug where an out-of-range `arr[99]` became
    `arr[source unavailable]` inside a fenced block.

    What counts as code — ``` and ~~~ fences, unterminated fences, inline
    spans, and the deliberate four-space-indented gap — is decided by
    `citation_attribution.segment_offsets`, which owns that guard for every
    pass that rewrites markers. Its docstring records why fences and inline
    spans are located in two passes rather than one alternation.

    Returns the rewritten text and the old→new map, ordered by new number.
    """
    # The code guard is shared with strip_misattributed_citations, never
    # duplicated: it is subtle enough that two copies will diverge, and a
    # divergence corrupts exactly the bytes the backend and frontend must
    # agree are code.
    segments = split_prose_segments(text)

    # First pass: assign numbers in order of appearance across prose only, so
    # a marker buried in a code block cannot claim a number.
    mapping: dict[int, int] = {}
    for body, is_code in segments:
        if is_code:
            continue
        for match in _CITATION_RE.finditer(body):
            n = int(match.group(1))
            if 0 < n <= max_n and n not in mapping:
                mapping[n] = len(mapping) + 1

    def _rewrite(match: re.Match[str]) -> str:
        n = int(match.group(1))
        # An out-of-range marker points at nothing, so it never earns a number.
        return f"[{mapping[n]}]" if n in mapping else "[source unavailable]"

    rewritten = "".join(
        body if is_code else _CITATION_RE.sub(_rewrite, body) for body, is_code in segments
    )
    return rewritten, mapping


class PaperInfo(BaseModel):
    """Just enough about a paper to scope retrieval and label a citation."""

    paper_id: str
    title: str


def build_chat_reranker() -> Reranker | None:
    """The chat path's rerank stage, or None when it is off.

    `rerank_enabled` is the kill switch; `rerank_provider` picks Cohere or
    Jev. An absent key for the chosen provider is the same None the client
    returns on failure, so every "off" degrades through one code path.

    Deliberately not `local_rag.rag.build_reranker`, which would be a
    circular import (`rag` imports `chat_service` for `renumber_citations`)
    and which ignores `rerank_enabled` because that flag is this path's
    kill switch, not local_rag's.
    """
    if not settings.rerank_enabled:
        return None
    if settings.rerank_provider == "jev":
        return build_jev_reranker()
    if not settings.cohere_api_key:
        return None
    return CohereReranker(api_key=settings.cohere_api_key, model=settings.cohere_rerank_model)


def build_fusion_scorer() -> Reranker | None:
    """Jev over every fused candidate (FUSION_MODE=jev), or None for plain RRF."""
    if settings.fusion_mode != "jev":
        return None
    return build_jev_reranker()


def _section_tuple(raw) -> tuple[str, ...]:
    """A retrieval row's `section` column as a tuple, whatever shape it lands in.

    Three shapes are all legitimate and all reach here:
    - a `list`, which is what asyncpg gives back for a JSON column in prod;
    - a `str`, which is what sqlite gives back in tests (it stores JSON as
      text and the raw `text()` queries bypass the ORM's type decoding);
    - `None` or `""`, which is every row indexed before structured chunking
      landed — those must render exactly as a chunk with no section does,
      with no crash and no empty "Section: " fragment.

    Anything else degrades to `()` rather than raising. A section path is a
    label on an excerpt; a malformed one is worth losing, never worth losing
    the answer it was attached to. That policy is why the empty elements are
    dropped too: a `None` inside the list would otherwise be stringified and
    reach the model as the literal heading "None".

    A `tuple` is accepted alongside a `list` because `ChunkContext.section` is
    itself a tuple, and the eval harnesses hand this method rows they built by
    hand from ChunkContexts. Rejecting the shape the rest of the read path
    uses would silently blank the section on exactly those rows.
    """
    if raw is None or raw == "":
        return ()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return ()
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(s) for s in raw if s)


def _vec_str(embedding: list[float]) -> str:
    """Format Python list as pgvector string: [0.1, 0.2, ...]"""
    return "[" + ",".join(str(x) for x in embedding) + "]"


async def _fetch_traced(name: str, db: AsyncSession, sql, params: dict) -> list:
    """`db.execute(...).fetchall()` inside a RETRIEVER span carrying the row
    count, so each query's latency shows in the turn's trace."""
    with observability.span(name, kind="retriever") as span:
        rows = (await db.execute(sql, params)).fetchall()
        observability.set_metadata(span, rows=len(rows))
    return rows


# pgvector's upper bound on hnsw.ef_search. A larger pool is still served in
# full: the iterative scan keeps returning rows past ef_search.
_HNSW_EF_SEARCH_MAX = 1000


def _sql_int(value) -> int:
    """`value` if it is a real int, else TypeError. The HNSW settings are
    spliced into SQL text because SET takes no bind parameters, so nothing
    but an int may ever reach that f-string."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"expected an int, got {type(value).__name__}")
    return value


# Requires pgvector >= 0.8: the extension reserves the `hnsw.` prefix, so on
# an older version `SET LOCAL hnsw.iterative_scan` raises an ERROR.
def _hnsw_settings_sql(pool: int) -> list[str]:
    """The four `SET LOCAL` statements every HNSW dense candidate query runs
    first.

    `enable_indexscan = on` leads: an exact query earlier in the same
    transaction (the fallback, a harness arm) sets it off, and without the
    reset this query would quietly run exact too.

    Without them an HNSW scan stops after `ef_search` candidates (pgvector's
    default is 40) and THEN applies the project/model/paper filter, so a
    filtered query returns fewer rows than exact search -- silently, since a
    short candidate list looks like a strict distance gate. `relaxed_order`
    keeps scanning until the LIMIT is met or `hnsw_max_scan_tuples` tuples
    were visited; it may return rows slightly out of order, which is why the
    dense SQL re-sorts outside the scan.

    SET LOCAL lasts until the transaction ends, so these run on the same
    session immediately before each dense query, never once per process.
    """
    ef_search = min(max(_sql_int(settings.hnsw_ef_search), _sql_int(pool)), _HNSW_EF_SEARCH_MAX)
    max_scan = _sql_int(settings.hnsw_max_scan_tuples)
    return [
        "SET LOCAL enable_indexscan = on",
        "SET LOCAL hnsw.iterative_scan = relaxed_order",
        f"SET LOCAL hnsw.ef_search = {ef_search}",
        f"SET LOCAL hnsw.max_scan_tuples = {max_scan}",
    ]


# Disables plain index scans (HNSW is one) for the rest of the transaction.
# Bitmap scans stay on, so the (project_id, paper_id) btree still serves the
# scope filter and the sort over its rows is exact.
_EXACT_SCAN_SQL = "SET LOCAL enable_indexscan = off"


async def _apply_dense_path(db: AsyncSession, pool: int, *, exact: bool) -> None:
    """Pick the dense scan for this transaction: exact, or HNSW with the
    iterative-scan settings. Runs immediately before each dense query."""
    for statement in [_EXACT_SCAN_SQL] if exact else _hnsw_settings_sql(pool):
        await db.execute(text(statement))


_SCOPE_CTE = """
            scope AS (
                SELECT value AS paper_id
                FROM jsonb_array_elements_text(CAST(:ids AS jsonb))
            )"""


def _dense_ctes(*, exact: bool) -> str:
    """The dense candidate CTEs, shared by `_dense_only_rows` and
    `_hybrid_rows` so the two arms cannot drift. Needs `scope` before it.

    `dense_raw` is a bare `ORDER BY distance LIMIT dense_pool`, MATERIALIZED
    so the planner cannot inline it into the outer gate.

    - HNSW (`exact=False`, the whole-project scope): `dense_raw` filters on
      project and model ONLY. A scope semi-join inside it steers the planner
      to the (project_id, paper_id) btree -- measured live: a nested loop
      over 2,024 papers, linear in project size, the ANN never ran. Chunks
      outside the scope (papers not `ready`, e.g. a failed re-upload that
      kept its old rows) are dropped OUTSIDE, in `dense_scoped`.
    - Exact (`exact=True`, an explicit paper scope): the scope filter is
      inside `dense_raw`, served by the btree and bitmap scans. The outer
      filter is then a no-op, kept so both shapes expose one interface.

    `dense_n` carries both counts out. The caller's fallback reads the
    scoped one, which is never larger: rows that survive the scope filter
    but are fewer than `dense_pool` mean the scan was cut short or ate its
    pool on out-of-scope chunks.
    """
    inner_scope = (
        "\n                  AND c.paper_id IN (SELECT paper_id FROM scope)" if exact else ""
    )
    return f"""
            dense_raw AS MATERIALIZED (
                SELECT c.id, c.paper_id, c.chunk_index, c.text, c.section, c.page,
                       c.embedding <=> CAST(:qvec AS halfvec(768)) AS distance
                FROM paper_chunk_embeddings c
                WHERE c.project_id = :project_id AND c.model = :model{inner_scope}
                ORDER BY c.embedding <=> CAST(:qvec AS halfvec(768))
                LIMIT :dense_pool
            ),
            dense_scoped AS (
                SELECT * FROM dense_raw
                WHERE paper_id IN (SELECT paper_id FROM scope)
            ),
            dense_n AS (
                SELECT (SELECT COUNT(*) FROM dense_raw) AS dense_raw_n,
                       (SELECT COUNT(*) FROM dense_scoped) AS dense_scoped_n
            )"""


def _dense_counts(rows) -> tuple[int, int]:
    """(rows the scan returned, rows that survived the scope filter), both
    before the distance gate. Every row of a dense query carries them
    (`dense_n` is LEFT JOINed, so even an all-gated result returns one
    placeholder row); no rows at all reads as (0, 0)."""
    if not rows:
        return 0, 0
    return rows[0].dense_raw_n, rows[0].dense_scoped_n


# The sparse arm's query in production: the AND of the question's terms.
_WEBSEARCH_TSQUERY_SQL = "websearch_to_tsquery('english', :qtext)"


def _dense_only_sql(exact: bool) -> TextClause:
    """The kill-switch path's candidate query (`_dense_only_rows`).

    Module-level, like `_hybrid_sql`, so the retrieval harnesses run this
    exact text rather than a copy of it."""
    return text(
        "WITH"
        + _SCOPE_CTE
        + ","
        + _dense_ctes(exact=exact)
        + """
            SELECT d.id, d.paper_id, d.chunk_index, d.text, d.section, d.page,
                   d.distance, n.dense_raw_n, n.dense_scoped_n
            FROM dense_n n
            LEFT JOIN dense_scoped d ON d.distance < :threshold
            ORDER BY d.distance ASC, d.id
        """
    )


def _hybrid_sql(exact: bool, *, tsquery_sql: str = _WEBSEARCH_TSQUERY_SQL) -> TextClause:
    """The hybrid candidate query (`_hybrid_rows`); see that method.

    `tsquery_sql` exists for `evals/retrieval/run_eval.py`, whose candidate
    arm measures the OR-of-lexemes query against this same SQL. Production
    always takes the default."""
    return text(
        "WITH"
        + _SCOPE_CTE
        + f""",
            q AS (
                SELECT {tsquery_sql} AS tsq
            ),"""
        + _dense_ctes(exact=exact)
        + """,
            dense AS (
                SELECT *, ROW_NUMBER() OVER (ORDER BY distance, id) AS d_rank
                FROM dense_scoped
                WHERE distance < :threshold
            ),
            sparse AS (
                SELECT c.id, c.paper_id, c.chunk_index, c.text, c.section, c.page,
                       ROW_NUMBER() OVER (
                           ORDER BY ts_rank_cd(c.tsv, q.tsq) DESC, c.id
                       ) AS s_rank
                FROM paper_chunk_embeddings c
                JOIN scope s ON s.paper_id = c.paper_id
                CROSS JOIN q
                WHERE c.model = :model
                  AND c.tsv @@ q.tsq
                ORDER BY ts_rank_cd(c.tsv, q.tsq) DESC, c.id
                LIMIT :sparse_pool
            )
            SELECT COALESCE(d.id, sp.id)                   AS id,
                   COALESCE(d.paper_id, sp.paper_id)       AS paper_id,
                   COALESCE(d.chunk_index, sp.chunk_index) AS chunk_index,
                   COALESCE(d.text, sp.text)               AS text,
                   -- Both arms carry these for the same reason both carry
                   -- `text`: the FULL OUTER JOIN admits a chunk that only
                   -- one arm found, and a sparse-only chunk with a NULL
                   -- section would reach the model as an excerpt that has
                   -- lost the heading it sits under. d and sp are the same
                   -- physical row whenever both are present, so the
                   -- COALESCE can never pick one chunk's section for
                   -- another chunk's text.
                   COALESCE(d.section, sp.section)         AS section,
                   COALESCE(d.page, sp.page)               AS page,
                   d.distance                              AS distance,
                   d.d_rank                                AS d_rank,
                   sp.s_rank                                AS s_rank,
                   n.dense_raw_n                           AS dense_raw_n,
                   n.dense_scoped_n                        AS dense_scoped_n
            FROM dense_n n
            LEFT JOIN (dense d FULL OUTER JOIN sparse sp ON sp.id = d.id) ON true
        """
    )


# The bm25s backend's two Postgres reads. Both carry `model` and the scope,
# so an id the index still holds but this scope or model no longer does --
# a deleted or re-chunked chunk, a paper that stopped being `ready` -- is
# never fetched and so never reaches the model.
_SCOPE_CHUNK_IDS_SQL = text(
    "WITH"
    + _SCOPE_CTE
    + """
            SELECT c.id FROM paper_chunk_embeddings c
            WHERE c.project_id = :project_id
              AND c.model = :model
              AND c.paper_id IN (SELECT paper_id FROM scope)
        """
)

_SPARSE_ROWS_SQL = text(
    "WITH"
    + _SCOPE_CTE
    + """
            SELECT c.id, c.paper_id, c.chunk_index, c.text, c.section, c.page
            FROM paper_chunk_embeddings c
            WHERE c.id IN (
                    SELECT value FROM jsonb_array_elements_text(CAST(:chunk_ids AS jsonb))
                  )
              AND c.project_id = :project_id
              AND c.model = :model
              AND c.paper_id IN (SELECT paper_id FROM scope)
        """
)


@dataclass(frozen=True)
class _Candidate:
    """One hybrid candidate in the shape `_hybrid_sql` returns: a NULL
    `distance`/`d_rank` for a chunk only the sparse arm found."""

    id: str
    paper_id: str
    chunk_index: int
    text: str
    section: object
    page: int | None
    distance: float | None
    d_rank: int | None
    s_rank: int | None


async def _index_freshness(db: AsyncSession, project_id: str) -> datetime | None:
    """`dirty_since` of the project's bm25 index state: when the oldest chunk
    change the live index does not hold yet happened, or None if it is current."""
    return (
        await db.execute(
            select(Bm25IndexState.dirty_since).where(Bm25IndexState.project_id == project_id)
        )
    ).scalar_one_or_none()


def _seconds_since(moment: datetime) -> int:
    if moment.tzinfo is None:  # sqlite hands back naive UTC
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0, int((_now() - moment).total_seconds()))


async def _dense_query(
    db: AsyncSession, name: str, sql, params: dict, *, exact: bool
) -> tuple[list, bool]:
    """Run a dense candidate query on the scan the caller chose.

    `sql(exact)` builds the query for a scan. HNSW (`exact=False`) re-runs
    the EXACT shape when fewer than `dense_pool` rows survived the scope
    filter: see `_retrieve_paper_chunks`. Either way the `dense_n`
    placeholder row is dropped before returning.

    Returns (rows, whether the HNSW scan fell back to exact). Module-level so
    the retrieval harnesses run the same path, fallback included.
    """
    pool = params["dense_pool"]
    await _apply_dense_path(db, pool, exact=exact)
    rows = await _fetch_traced(name, db, sql(exact), params)
    fell_back = False
    if not exact:
        raw, scoped = _dense_counts(rows)
        if min(raw, scoped) < pool:
            # Info, not debug: each fallback is a whole-project exact scan,
            # linear in project size, so a run of them is worth seeing.
            log.info(
                "hnsw_short_scan_exact_fallback",
                query=name,
                project_id=params.get("project_id"),
                rows=raw,
                scoped_rows=scoped,
                dense_pool=pool,
            )
            observability.set_attributes(
                observability.current_span(), {"retrieval.dense.fallback": True}
            )
            await _apply_dense_path(db, pool, exact=True)
            rows = await _fetch_traced(f"{name}.exact", db, sql(True), params)
            fell_back = True
    return [row for row in rows if row.id is not None], fell_back


def stage_labels(reranker: Reranker | None, fusion_scorer: Reranker | None) -> tuple[str, str]:
    """(reranker, fusion) trace labels from what was BUILT, never from settings.

    A configured stage whose key is missing builds to None; labelling from
    settings would name a stage that never ran.
    """
    if isinstance(reranker, JevReranker):
        rerank_label = "jev"
    elif isinstance(reranker, CohereReranker):
        rerank_label = "cohere"
    else:
        rerank_label = "none"
    return rerank_label, "jev" if fusion_scorer is not None else "rrf"


class ChatService:
    def __init__(self) -> None:
        self._embedding_svc = EmbeddingService()
        self._reformulator = QueryReformulatorAgent()
        self._widener = ScopeWidenerAgent()
        self._chat_agent = ChatAgent()
        self._conv_svc = ConversationService()
        self._reranker = build_chat_reranker()
        self._fusion_scorer = build_fusion_scorer()

    async def respond(
        self,
        conversation_id: str,
        user_content: str,
        mentioned_paper_ids: list[str] | None = None,
    ) -> AsyncGenerator[dict, None]:
        """Yield SSE event dicts for one user message.

        The turn is one trace: `turn` is its root span, and it is NEVER the
        current span across a yield (see `app/core/observability.py`). Each
        await that opens spans of its own runs `under(turn)` or inside a
        stage span parented to it explicitly.
        """
        rerank_label, fusion_label = stage_labels(self._reranker, self._fusion_scorer)
        turn = observability.start_span(
            "chat.turn",
            root=True,
            attributes={
                "langfuse.trace.name": "chat.turn",
                "langfuse.session.id": conversation_id,
                "langfuse.trace.metadata.mentions": len(mentioned_paper_ids or []),
                "langfuse.trace.metadata.fusion": fusion_label,
                "langfuse.trace.metadata.reranker": rerank_label,
            },
        )
        observability.set_content(turn, "langfuse.trace.input", user_content)
        try:
            yield {"event": "thinking", "data": "{}"}

            async with SessionLocal() as db:
                with observability.span("chat.load", parent=turn):
                    conv = await self._conv_svc.get_conversation(db, conversation_id)
                    # This project's READY papers. A pending or failed paper
                    # is not searchable (a failed RE-upload may even keep its
                    # old chunks), so it is out of retrieval scope AND out
                    # of the PAPERS block: listing it would invite questions
                    # that have no evidence. A mention of one still validates
                    # (it is in the project) and widens like a deleted one.
                    paper_rows = (
                        []
                        if conv is None
                        else (
                            await db.execute(
                                select(Paper).where(
                                    Paper.project_id == conv.project_id,
                                    Paper.status == PaperStatus.READY,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                if conv is None:
                    observability.set_attributes(turn, {"langfuse.observation.level": "WARNING"})
                    yield {
                        "event": "error",
                        "data": json.dumps({"message": "Conversation not found"}),
                    }
                    return
                observability.set_attributes(
                    turn,
                    {
                        "langfuse.trace.metadata.project_id": conv.project_id,
                        "langfuse.trace.metadata.papers": len(paper_rows),
                    },
                )

                # Format prior messages (all except the user's current message)
                prior_messages = [
                    {"role": m.role, "content": m.content}
                    for m in conv.messages[:-1]  # exclude the last (just-saved user msg)
                ]

                # Authors, year and venue are 57% of the PAPERS block's tokens
                # and are only ever needed to answer a question about them.
                # Titles always ship: they are what lets the model say what is
                # in the library, and what disambiguation lists.
                wants_metadata = needs_paper_metadata(user_content, prior_messages)
                # Built inside the session: the attributes are loaded, but
                # building it here keeps it independent of session lifetime.
                paper_metas = [
                    PaperMetaContext(
                        title=p.title,
                        authors=list(p.authors or []) if wants_metadata else [],
                        year=p.year if wants_metadata else None,
                        venue=p.venue if wants_metadata else None,
                    )
                    for p in paper_rows
                ]

            # Embed the query — fail-open: if embedding unavailable, skip retrieval
            history_hits: list[dict] = []
            paper_chunks: list = []
            query_embedding: list[float] | None = None
            reformulated = False

            try:
                with observability.under(turn):
                    query_embedding = await self._embedding_svc.embed(
                        user_content, task_type="RETRIEVAL_QUERY"
                    )
            except Exception:
                log.warning("chat_embedding_unavailable_fallback", conversation_id=conversation_id)

            # This project's paper ids + titles: scopes the global top-k chunk
            # query below to this project and labels citations by title.
            paper_infos = [PaperInfo(paper_id=p.id, title=p.title) for p in paper_rows]
            # The resolver's own view of the library. Adapted here, at the
            # boundary, because `paper_resolver` is pure by contract: it takes
            # no ORM row and no PaperInfo, so the eval harness can import it.
            resolvables = [
                ResolvablePaper(
                    paper_id=p.id,
                    title=p.title,
                    authors=tuple(p.authors or []),
                    year=p.year,
                )
                for p in paper_rows
            ]

            # Deduped, order-preserving. The API layer already dedupes before
            # calling respond(), so this is unreachable today -- but a
            # duplicated id would double-join the jsonb scope CTE (every
            # chunk returned twice) and flip `single_paper` to False,
            # silently swapping the distance gate. apply_per_paper_floor is
            # already defensive about this; retrieval should be too.
            mentioned = list(dict.fromkeys(mentioned_paper_ids or []))
            scope = paper_infos
            widened = False
            mentioned_infos = []
            # Papers the QUESTION named outright, when the user named none.
            # `scope_source` is what the SSE event and the SCOPE block report;
            # `resolved_evidence` is the reader's receipt for a scope nobody
            # clicked.
            resolved_infos: list[PaperInfo] = []
            resolved_evidence: list[str] = []
            scope_source = "mention"
            # The papers actually scoped to, whichever way they were named.
            # Everything downstream of the retrieval call reads this, so a
            # resolved turn gets the same SCOPE block, the same empty-paper
            # reporting and the same event shape as a mentioned one.
            scope_infos: list[PaperInfo] = []

            if query_embedding is not None:
                async with SessionLocal() as db:
                    with observability.under(turn):
                        history_hits = await self._retrieve_history(
                            db, conversation_id, query_embedding
                        )

                if paper_infos:
                    retrieval_query = user_content
                    if prior_messages:
                        with observability.under(turn):
                            retrieval_query = await self._reformulator.run(
                                ReformulatorInput(
                                    query=user_content,
                                    prior_messages=conversation_context(
                                        user_content,
                                        prior_messages,
                                        history_hits,
                                        max_chars=settings.chat_history_max_chars,
                                    ),
                                )
                            )

                    retrieval_embedding = query_embedding
                    reformulated = retrieval_query != user_content
                    if reformulated:
                        # Fail-open, like the first embed: the question's own
                        # vector is already in hand, so dense search falls
                        # back to it. The rewrite still drives keyword search
                        # and the reranker, which need no embedding.
                        try:
                            with observability.under(turn):
                                retrieval_embedding = await self._embedding_svc.embed(
                                    retrieval_query, task_type="RETRIEVAL_QUERY"
                                )
                        except Exception as exc:
                            log.warning(
                                "chat_rewrite_embedding_failed_open",
                                conversation_id=conversation_id,
                                error=str(exc)[:200],
                            )

                    by_id = {p.paper_id: p for p in paper_infos}
                    mentioned_infos = [by_id[pid] for pid in mentioned if pid in by_id]

                    if not mentioned:
                        # AN "@" MENTION ALWAYS WINS, so the resolver is
                        # consulted only when the user picked nothing at all.
                        # Keyed on `mentioned`, not `mentioned_infos`: a turn
                        # whose every mention was deleted still expressed an
                        # explicit choice, and the "mentions unavailable"
                        # path below owns it. The two are never merged — a
                        # resolved id may not widen or narrow a picked scope.
                        #
                        # Run against `user_content`, NEVER the reformulated
                        # query. Every guard in the resolver reads the words
                        # and the capitalisation the USER typed; the
                        # reformulation is model output, and resolving from it
                        # would put an LLM back in charge of scope through the
                        # side door.
                        resolution = resolve_papers_with_evidence(
                            user_content,
                            resolvables,
                            max_papers=settings.max_resolved_papers,
                        )
                        resolved_infos = [
                            by_id[pid] for pid in resolution.paper_ids if pid in by_id
                        ]
                        resolved_evidence = list(resolution.evidence)
                        if resolved_infos:
                            scope_source = "resolved"

                    # One path for both, because the retrieval MECHANICS are
                    # identical once a scope exists: same per-paper floor, same
                    # candidate guarantee, same budget ceiling. Only the
                    # provenance differs, and that is carried in scope_source.
                    scope_infos = mentioned_infos or resolved_infos

                    if scope_infos:
                        # The widener may only ADD the library. It has no vote
                        # on whether the named papers are retrieved.
                        #
                        # IT RUNS FOR A RESOLVED SCOPE TOO. Its contract is
                        # "the question named these papers; does the turn ALSO
                        # need the rest of the library", and a resolved scope
                        # satisfies the premise as literally as a mention does
                        # — the user typed the identifying words. The asymmetry
                        # settles it: the widener can only make a turn wider,
                        # and failing open makes it narrower-by-default anyway,
                        # so its worst case is a slightly broader search. A
                        # scope the user never clicked is exactly where a
                        # too-narrow turn does the damage that got the LLM
                        # targeter deleted, so denying it the one mechanism
                        # that adds the library back would make a resolved
                        # scope STRICTER than the same question with an "@"
                        # mention. That is backwards.
                        with observability.under(turn):
                            widened = await self._widener.run(
                                WidenerInput(
                                    query=user_content,
                                    mentioned_titles=[p.title for p in scope_infos],
                                )
                            )
                        with observability.span("chat.retrieve", kind="retriever", parent=turn):
                            paper_chunks, widened = await self._retrieve_mentioned_chunks(
                                scope_infos,
                                paper_infos,
                                retrieval_embedding,
                                retrieval_query,
                                widened,
                                project_id=conv.project_id,
                                reranker=self._reranker,
                                fusion_scorer=self._fusion_scorer,
                            )
                        scope = paper_infos if widened else scope_infos
                    else:
                        async with SessionLocal() as db:
                            with observability.span("chat.retrieve", kind="retriever", parent=turn):
                                paper_chunks = await self._retrieve_paper_chunks(
                                    db,
                                    paper_infos,
                                    retrieval_embedding,
                                    retrieval_query,
                                    project_id=conv.project_id,
                                    exact=False,
                                    reranker=self._reranker,
                                    fusion_scorer=self._fusion_scorer,
                                )

            if mentioned and not mentioned_infos:
                # The user named papers and NONE of them could be scoped to:
                # every one was deleted between validation and this turn, the
                # embedding call failed so retrieval never ran, or the project
                # holds no papers at all. Whatever reached the model is the
                # whole library (or nothing), never the named papers -- so the
                # event reports widened, consistent with every other
                # fall-back-to-global path. Reporting `scoped` with
                # widened=False would tell the UI a scope was applied that was
                # not.
                widened = True

            # Papers the user named that contributed NOTHING. One cause is
            # left, now that the candidate guarantee has removed rank
            # domination as the other: a mentioned paper whose nearest chunk
            # falls outside the distance gate returns zero rows from every
            # query, guaranteed or not. Silence about it is the harm -- the answer
            # reads as a confident one-paper reply to a two-paper question --
            # so it is named to the model and to the user rather than dropped.
            contributing = {c.paper_id for c in paper_chunks}
            empty_titles = [p.title for p in scope_infos if p.paper_id not in contributing]

            yield {
                "event": "retrieving",
                "data": json.dumps(
                    {
                        "paper_count": len(scope),
                        "history_hits": len(history_hits),
                        "scoped": bool(mentioned or resolved_infos),
                        # How many papers were NAMED — not len(scope), which
                        # becomes the whole project once widening fires.
                        "scoped_count": len(scope_infos),
                        "widened": widened,
                        "empty_mentions": empty_titles,
                        # HOW the scope was set. A turn scoped without the user
                        # clicking anything has to say so, and say what in
                        # their own words caused it — otherwise it is the
                        # "why did it only search that paper?" complaint that
                        # got the LLM targeter deleted, with no way to act on
                        # it. Empty evidence on a mention turn: the user
                        # already knows, they picked them.
                        "scope_source": scope_source,
                        "scope_evidence": resolved_evidence,
                    }
                ),
            }

            # Build context for ChatAgent
            all_prior = conversation_context(
                user_content,
                prior_messages,
                history_hits,
                max_chars=settings.chat_history_max_chars,
            )
            agent_input = ChatAgentInput(
                query=user_content,
                prior_messages=all_prior,
                paper_chunks=paper_chunks,
                papers=paper_metas,
                # The papers NAMED, always — never `scope`, which is the whole
                # project once widening fires. A SCOPE block listing 100 titles
                # would say nothing and cost ~2k tokens.
                scope_titles=[p.title for p in scope_infos],
                scope_widened=widened,
                scope_empty_titles=empty_titles,
                # Provenance, so the block cannot claim the user restricted a
                # turn they never restricted.
                scope_source=scope_source,
            )

            # Stream response
            full_response = []
            # The answer's generation span nests under the turn; the turn is
            # current only while each token is PRODUCED, never across the
            # yield below.
            async for token in observability.iterate_under(
                self._chat_agent.stream(agent_input), turn
            ):
                full_response.append(token)
                yield {"event": "delta", "data": json.dumps({"text": token})}

            response_text = "".join(full_response)

            # Renumber the answer's citations to 1..N by order of appearance.
            # The model cites by catalog position, which the reader never
            # sees. This also replaces out-of-range markers, so it subsumes
            # the validation pass that used to live here.
            max_n = len(paper_chunks)

            # Expand grouped markers FIRST, before anything counts or rewrites
            # them. "[8, 14]" is how the model writes two sources for one
            # claim, and every later pass — the strip, renumbering, and the
            # frontend's own marker regex — reads one number per bracket, so
            # an unexpanded group reaches the reader carrying raw catalog
            # positions and renders as prose with no chips.
            response_text = expand_grouped_citations(response_text, max_n)

            # Strip BEFORE renumbering — the order is load-bearing.
            # renumber_citations assigns 1..N by first appearance and the chip
            # list is built from `renumbered`, so a marker stripped afterwards
            # would leave a chip pointing at a claim that no longer cites it,
            # and would consume a number in the visible sequence.
            attributed_response, misattributed = strip_misattributed_citations(
                response_text,
                chunk_papers={c.n: c.paper_id for c in paper_chunks},
                paper_titles={p.paper_id: p.title for p in paper_infos},
            )
            if misattributed:
                log.info(
                    "citation_misattributed",
                    conversation_id=conversation_id,
                    stripped=len(misattributed),
                )

            clean_response, renumbered = renumber_citations(attributed_response, max_n)

            # Ordered by the NEW number so the chip row reads 1, 2, 3 left to
            # right. `renumbered` maps catalog position → new number, which is
            # what still resolves each citation back to its chunk.
            by_old = {c.n: c for c in paper_chunks}
            citations = [
                {
                    "n": new_n,
                    "paper_id": by_old[old_n].paper_id,
                    "title": by_old[old_n].title,
                    "chunk_index": by_old[old_n].chunk_index,
                    "snippet": by_old[old_n].text[:200],
                    # SNAPSHOTS, like chunk_index and snippet: they describe
                    # where the text the model was actually shown came from.
                    # Only `title` resolves on read (conversation_service.
                    # retitle_citations), because a title labels a paper that
                    # still exists while these locate a specific excerpt. A
                    # re-index that re-chunks a paper does not retroactively
                    # move the excerpt this answer was written against.
                    "section": list(by_old[old_n].section),
                    "page": by_old[old_n].page,
                }
                for old_n, new_n in sorted(renumbered.items(), key=lambda kv: kv[1])
                if old_n in by_old
            ]

            # Persist assistant message
            # The background message embedding it starts inherits this span.
            async with SessionLocal() as db:
                with observability.span("chat.persist", parent=turn):
                    await self._conv_svc.save_message(
                        db, conversation_id, "assistant", clean_response, citations
                    )

            observability.set_content(turn, "langfuse.trace.output", clean_response)
            observability.set_attributes(
                turn,
                {
                    "langfuse.trace.metadata.scope_source": scope_source
                    if scope_infos
                    else "global",
                    "langfuse.trace.metadata.scoped_papers": len(scope_infos),
                    "langfuse.trace.metadata.widened": widened,
                    "langfuse.trace.metadata.history_hits": len(history_hits),
                    "langfuse.trace.metadata.reformulated": reformulated,
                    "langfuse.trace.metadata.chunks": len(paper_chunks),
                    "langfuse.trace.metadata.citations": len(citations),
                    "langfuse.trace.metadata.misattributed_stripped": len(misattributed),
                },
            )
            yield {"event": "done", "data": json.dumps({"citations": citations})}

        except Exception as exc:
            log.exception("chat_service_error", conversation_id=conversation_id)
            observability.mark_error(turn, exc)
            yield {
                "event": "error",
                "data": json.dumps({"message": "Chat failed. Please try again."}),
            }
        except BaseException as exc:
            # The reader went away (cancellation, or the generator closed
            # mid-stream). Recorded as a warning, then re-raised untouched.
            observability.mark_error(turn, exc)
            raise
        finally:
            turn.end()

    async def _retrieve_mentioned_chunks(
        self,
        scope: list[PaperInfo],
        all_papers: list[PaperInfo],
        embedding: list[float],
        query_text: str,
        widened: bool,
        *,
        project_id: str,
        reranker: Reranker | None = None,
        fusion_scorer: Reranker | None = None,
    ) -> tuple[list[ChunkContext], bool]:
        """Retrieve chunks for a turn scoped to explicitly NAMED papers.

        One path for both provenances — "@" mentions the user picked and the
        papers `paper_resolver` found named in the question itself — because
        the mechanics are identical once a scope exists. Only the wording of
        the SCOPE block and of the SSE event differs, and neither is decided
        here. Do not fork a parallel path for the resolver.

        Scopes to `scope` (the papers that were named) and guarantees each a
        floor via `apply_per_paper_floor`. Then folds in the rest of
        `all_papers` when `widened` is True OR the scoped query comes back
        completely empty -- a paper can be mentioned before its ingest
        finished, and answering from nothing is worse than answering wider
        than asked; that empty-scope case FORCES widened True regardless of
        what the caller passed in, which is why the flag is returned, not
        just consumed.

        THE FLOOR CAN ONLY PIN WHAT WAS FETCHED, so the fetch -- not the
        floor -- is where the representation guarantee has to live.
        `apply_per_paper_floor` reorders CANDIDATES; a paper whose chunks the
        candidate query never returned cannot be pinned at all. Handing it a
        candidate list truncated to the budget makes it a strict no-op: 60
        candidates all from paper A, scope [A, B], floor 5, budget 60 -> 60
        kept, papers ['A'] -- "compare @A and @B" returning nothing from B,
        the exact failure the floor exists for.

        A BIGGER POOL WAS THE FIRST ATTEMPT AND IT IS NOT A GUARANTEE. Asking
        for `max_context_chunks + floor * len(scope)` candidates only rescues
        a second paper whose best chunk happens to sit within `floor *
        len(scope)` ranks of the budget edge. Measured on the 100-paper corpus
        (2026-08-18, .superpowers/multi-mention-measurement.md): with a pool of
        70, `hybrid-split-federated`'s second mentioned paper first appears at
        fused rank 72 and `nemo-mobility`'s at rank 91 -- both comfortably
        INSIDE the 0.75 distance gate, both contributing zero chunks. The
        headroom is a function of how badly one paper dominates the ranking,
        which is not a quantity anything controls.

        THE GUARANTEE IS STRUCTURAL INSTEAD: `guarantee_per_paper` makes
        `_retrieve_paper_chunks` fetch every scoped paper's OWN nearest
        `floor` chunks as candidates whatever their global rank, and append
        them AFTER the ranked pool so they are present without outranking
        anything. Rank domination therefore cannot defeat the floor, and the
        pool goes back to exactly the budget: the extra cost is bounded at
        `floor * len(scope)` rows -- a function of the CONTEXT WINDOW and of
        how many papers the USER named (capped at 10 by
        `ChatRequest.mentioned_paper_ids`, so <= 60 + 50 = 110 rows), never of
        library size. Per-paper allocation keyed on library size is what once
        pulled 191 chunks and killed every turn on `context_length_exceeded`.
        Both numbers are CANDIDATE bounds only; the final ceiling is still
        exactly `settings.max_context_chunks`, applied here in Python.

        The guarantee does NOT reopen the distance gate: a guaranteed row
        still has to clear the same cutoff, so a paper whose nearest chunk
        misses the gate still contributes nothing. That is the gate's
        decision, measured separately and deliberately left alone.

        WIDENING PINS THE FLOOR, NOT EVERYTHING THE SCOPED QUERY RETURNED.
        Pinning the whole scoped result leaves `max_context_chunks - len(...)`
        == 0 whenever the named papers fill the budget on their own (four
        golden-set questions do exactly that -- evals/retrieval/README.md), so
        no library chunk ever lands while the SCOPE block still tells the model
        "Excerpts from other papers are also provided". The returned flag
        therefore reports what ACTUALLY happened: widened is True only when a
        chunk from OUTSIDE the mention scope landed, or when the scope was
        empty and the turn genuinely ran over the whole library.

        Returns the final chunks, renumbered over their FINAL order (`n`
        must follow what the model is actually shown -- two lists pinned +
        filled both start their own `n` at 1, so skipping this step lets two
        excerpts share a citation marker), and the widened flag as it was
        ACTUALLY applied.
        """
        floor = settings.mention_per_paper_floor
        budget = settings.max_context_chunks
        scope_ids = [p.paper_id for p in scope]

        async with SessionLocal() as db:
            candidates = await self._retrieve_paper_chunks(
                db,
                scope,
                embedding,
                query_text,
                project_id=project_id,
                # The named papers, never the whole project: exact.
                exact=True,
                pool_limit=budget,
                guarantee_per_paper=floor,
                reranker=reranker,
                fusion_scorer=fusion_scorer,
            )

        if not (widened or not candidates):
            # Narrow: floor first, then the rest of the budget by relevance,
            # all inside the papers the user named.
            return self._renumber_chunks(
                apply_per_paper_floor(
                    candidates,
                    paper_of=lambda c: c.paper_id,
                    scope=scope_ids,
                    floor=floor,
                    budget=budget,
                )
            ), False

        # Widened: pin ONLY the floor, so the global fill has room to land.
        # `min(...)` keeps the pin inside the budget when floor * papers would
        # exceed it (reachable only with a small max_context_chunks).
        pinned = apply_per_paper_floor(
            candidates,
            paper_of=lambda c: c.paper_id,
            scope=scope_ids,
            floor=floor,
            budget=min(floor * len(scope), budget),
        )
        pinned_keys = {(c.paper_id, c.chunk_index) for c in pinned}
        remaining = budget - len(pinned)
        extra: list[ChunkContext] = []
        if remaining > 0:
            async with SessionLocal() as db:
                # `+ len(pinned)`: the fill spans the whole library, so up to
                # len(pinned) of its rows are the already-pinned chunks and get
                # dropped below. Asking for that many extra rows is what stops
                # the budget coming back short. Bounded by the same reasoning as
                # the scoped pool above.
                fill = await self._retrieve_paper_chunks(
                    db,
                    all_papers,
                    embedding,
                    query_text,
                    project_id=project_id,
                    # The whole library: HNSW, with the exact fallback.
                    exact=False,
                    pool_limit=budget + len(pinned),
                    reranker=reranker,
                    fusion_scorer=fusion_scorer,
                )
            extra = [c for c in fill if (c.paper_id, c.chunk_index) not in pinned_keys][:remaining]

        named = set(scope_ids)
        widened = not candidates or any(c.paper_id not in named for c in extra)
        return self._renumber_chunks(pinned + extra), widened

    async def _retrieve_history(
        self,
        db: AsyncSession,
        conversation_id: str,
        query_embedding: list[float],
    ) -> list[dict]:
        """Semantic search over conversation_message_embeddings."""
        qvec = _vec_str(query_embedding)
        sql = text("""
            SELECT cm.role, cm.content,
                   (cme.embedding <=> CAST(:qvec AS vector)) AS distance
            FROM conversation_message_embeddings cme
            JOIN chat_messages cm ON cm.id = cme.message_id
            WHERE cm.conversation_id = :conv_id
              AND cme.model = :model
              AND (cme.embedding <=> CAST(:qvec AS vector)) < :threshold
            ORDER BY distance ASC
            LIMIT :top_k
        """)
        rows = await _fetch_traced(
            "retrieval.history",
            db,
            sql,
            {
                "qvec": qvec,
                "conv_id": conversation_id,
                "model": settings.embedding_model,
                "threshold": settings.similarity_threshold,
                "top_k": _HISTORY_TOP_K,
            },
        )
        return [{"role": r.role, "content": r.content} for r in rows]

    async def _retrieve_paper_chunks(
        self,
        db: AsyncSession,
        paper_infos: list[PaperInfo],
        query_embedding: list[float],
        query_text: str,
        *,
        project_id: str,
        exact: bool,
        pool_limit: int | None = None,
        guarantee_per_paper: int = 0,
        reranker: Reranker | None = None,
        fusion_scorer: Reranker | None = None,
    ) -> list[ChunkContext]:
        """Retrieve the nearest chunks from `paper_infos`, ranked by distance.

        `paper_infos` is the retrieval SCOPE the caller decided on -- the
        whole project's papers by default, or the paper(s) the user explicitly
        @-mentioned. This method has no opinion on which; it just ranks
        whatever scope it is given.

        ONE query, and no per-paper ceiling. Cosine similarity spreads the
        result across papers by itself when scope is the whole library:
        measured on a 100-paper library, a global top-40 spanned 14-25
        distinct papers and no paper ever took more than 11 of the 40 slots
        — and that case was the correct paper going deep on a question about
        its own contents.

        A ceiling could only ever REDUCE the right paper's share, never raise
        it. On the EA-operators question the target paper earns 6 chunks by
        distance, where the old unallocated fallback would have capped it at 2.

        The budget must stay a function of the CONTEXT WINDOW, never of
        library size. Per-paper allocation made it the latter, and a 100-paper
        project pulled 191 chunks (~118.5k tokens) until every turn died on
        `context_length_exceeded`.

        SINGLE-PAPER SCOPE IS DIFFERENT, and it is detected here rather than
        passed in: one paper in `paper_infos` means the user already named the
        paper (an explicit @ mention, or the project holds only that one), so
        an absolute cosine cutoff tuned for beating OTHER papers is the wrong
        instrument. Two changes apply, and only together:
          - the SQL cutoff becomes `intra_paper_ceiling` (looser, a noise
            floor), because `similarity_threshold` silently drops answering
            chunks -- measured, one sat at 0.7293 against 0.75, and the drop
            is invisible because 13 other chunks still return, so respond()'s
            empty-result fallback never fires;
          - a relative cut keeps only chunks within `intra_paper_delta` of
            this paper's own nearest chunk, because the looser ceiling alone
            keeps far more of a targeted paper than a question needs -- at
            delta 0.20, four cases (marl-security-attacks, deadly-triad,
            lazy-agents-reward, hnpfl-fair-comparison) keep the entire
            60-chunk max_context_chunks budget, budget-bound before the delta
            even bites (evals/retrieval/README.md, "Measured — 2026-08-12").
        A relative cut alone would be no guard at all: an off-topic question's
        distances are compressed, so the delta alone -- measured at delta
        0.25, the then-current value -- kept 24/24, 44/44 and 64/64 chunks of
        the nearest paper (see the CEILING measurement on intra_paper_ceiling
        in app/core/config.py).

        HYBRID (settings.hybrid_retrieval, default on): the query grows a
        second, LEXICAL arm and the two are fused by weighted RRF. Admission
        is DISJUNCTIVE -- a chunk qualifies by passing the dense distance gate
        OR by landing in the sparse arm's top-N -- because the failure this
        fixes is a chunk the dense gate rejects. Gating on dense distance
        before fusing would make the sparse arm decorative.

        The cut changes with it. `intra_paper_delta` is a distance-space rule
        (`best + delta`) and has no meaning against a fused rank, so under
        hybrid the single-paper cut is `intra_paper_rank_window`. The delta
        survives for `hybrid_retrieval=False`, which reproduces the
        pre-2026-08-15 path exactly and is both the eval harness's control arm
        and production's kill switch.

        A stopword-only question degrades for free: websearch_to_tsquery
        returns an empty query, `@@` matches nothing, the sparse arm is empty,
        and RRF collapses to the dense ordering.

        `pool_limit` bounds the RANKED candidate list and defaults to
        `settings.max_context_chunks`, i.e. every existing caller is unchanged
        byte for byte.

        `guarantee_per_paper` adds a REPRESENTATION guarantee on top of that
        ranked list: every paper in `paper_infos` contributes its own nearest
        `guarantee_per_paper` chunks as candidates whatever their global rank.
        It exists because a global ranking is free to be owned end to end by
        one paper -- measured at fused ranks 72 and 91 for a second mentioned
        paper well inside the distance gate (see `_retrieve_mentioned_chunks`)
        -- and `apply_per_paper_floor` cannot pin a row this method never
        returned.

        Three properties of the guarantee, all load-bearing:

        - IT IS PRESENCE, NOT PROMOTION. The guaranteed rows are appended
          AFTER the ranked list, in per-paper rank order, so the floor can pin
          them while the relevance fill still reaches every genuinely
          better-ranked chunk first. Injecting them INTO the ranking would
          need a rank they have not earned: under hybrid the ranking is a
          fused RRF score, and a synthetic rank there would either outrank
          real candidates or be arbitrary. Leaving them out of `fuse_rrf`
          entirely is the only honest option -- a paper's own top chunk by
          distance says nothing about how it compares to another paper's
          chunks after fusion.
        - IT DOES NOT TOUCH THE GATE. The guarantee query carries the same
          `threshold` as the ranked query, so it can rescue a paper losing to
          rank domination and never one losing to the distance cutoff. Zero of
          30 golden-set answer papers sit in the contested [0.75, 0.85) band,
          so the gate is measured as not being the problem.
        - IT IS INERT FOR A SINGLE-PAPER SCOPE, and must be: with one paper
          in scope nothing can starve it, its own top chunks already ARE the
          top of the ranking, and the single-paper cut
          (`intra_paper_rank_window` / `intra_paper_delta`) is a deliberate
          policy the guarantee has no business overriding.

        This method never returns more than `pool_limit + guarantee_per_paper
        * len(paper_infos)` rows, so a caller that passes neither still cannot
        exceed the context budget.

        `exact` picks the dense scan and is the CALLER's statement of scope,
        never inferred from `len(paper_infos)`. The HNSW index spans every
        project and its filters apply after the graph walk, which stops at
        `hnsw_max_scan_tuples`; a small explicit scope (one paper of ~100
        chunks among millions) could then come back short with nothing
        anywhere saying so. So:
          - `exact=True` for any scope narrower than the project's ready
            papers (mentions, resolver scopes): an exact scan, no HNSW.
          - `exact=False` only for the whole project: HNSW over project and
            model alone (the scope, i.e. ready papers, is filtered outside the
            scan), and if fewer than `dense_pool` rows survive that filter the
            query re-runs in its exact shape -- the project is smaller than
            the pool (exact is cheap), or the scan was cut short or spent on
            non-ready papers' chunks (exact is correct). A full pool costs one
            query, as before.
        """
        if not paper_infos:
            return []
        pool = pool_limit if pool_limit is not None else settings.max_context_chunks
        # See the docstring: scope size, not a flag, decides the policy.
        single_paper = len(paper_infos) == 1
        threshold = settings.intra_paper_ceiling if single_paper else settings.similarity_threshold
        guarantee = 0 if single_paper else max(0, guarantee_per_paper)
        qvec = _vec_str(query_embedding)
        paper_title_map = {p.paper_id: p.title for p in paper_infos}
        ids = json.dumps([p.paper_id for p in paper_infos])

        if not settings.hybrid_retrieval:
            rows = await self._dense_only_rows(
                db, project_id, ids, qvec, threshold, pool, exact=exact
            )
            # Re-applied in Python on purpose. LIMIT bounds what crosses the wire;
            # this bounds what reaches the model. The budget is the single
            # invariant that keeps chat working at any library size, so it must
            # not depend on a SQL clause surviving a future edit to the query.
            rows = rows[:pool]
            if single_paper:
                rows = rows[
                    : keep_within_paper(
                        [row.distance for row in rows], delta=settings.intra_paper_delta
                    )
                ]
            rows = await self._with_guaranteed_rows(db, rows, ids, qvec, threshold, guarantee)
            return self._to_chunk_contexts(rows, paper_title_map)

        rows = await self._hybrid_rows(
            db, project_id, ids, qvec, query_text, threshold, pool, exact=exact
        )
        by_id = {row.id: row for row in rows}
        dense_ranked = [
            row.id
            for row in sorted((r for r in rows if r.d_rank is not None), key=lambda r: r.d_rank)
        ]
        sparse_ranked = [
            row.id
            for row in sorted((r for r in rows if r.s_rank is not None), key=lambda r: r.s_rank)
        ]
        fused = fuse_rrf(
            dense_ranked,
            sparse_ranked,
            w_dense=settings.hybrid_dense_weight,
            w_sparse=settings.hybrid_sparse_weight,
            k=settings.hybrid_rrf_k,
        )
        # Cut FIRST, then rerank, then budget. The cut moved ahead of the
        # budget when the rerank landed, and the move is provably a no-op:
        # `keep_within_rank_window` is `min(len, window)`, so at
        # intra_paper_rank_window 30 against max_context_chunks 60 it returns
        # 30 whether it sees the fused list or the budgeted prefix of it. It
        # has to run first because it is a RANK-SPACE policy -- it reads
        # positions in the fused order, and a reranked list no longer carries
        # that order. The budget still runs last: LIMIT bounds what crosses
        # the wire, this bounds what reaches the model.
        if single_paper:
            fused = fused[
                : keep_within_rank_window(
                    [score for _, score in fused], window=settings.intra_paper_rank_window
                )
            ]
        keys = await self._reranked_keys(
            [key for key, _ in fused], by_id, query_text, reranker, fusion_scorer
        )
        ranked = [by_id[key] for key in keys[:pool]]
        ranked = await self._with_guaranteed_rows(db, ranked, ids, qvec, threshold, guarantee)
        return self._to_chunk_contexts(ranked, paper_title_map)

    async def _reranked_keys(
        self,
        keys: list,
        by_id: dict,
        query_text: str,
        reranker: Reranker | None,
        fusion_scorer: Reranker | None = None,
    ) -> list:
        """`keys` reordered by a cross-encoder pass, or `keys` unchanged.

        Runs between the fusion and the budget cut, which is the only
        position where it can change WHICH chunks reach the model rather
        than merely their order: the hybrid query already returns ~200 dense
        plus 100 sparse candidates and the budget throws all but 60 away, so
        this spends a surplus that already exists. No pool widens.

        Three things it deliberately does NOT do:

        - IT NEVER REOPENS THE DISTANCE GATE. Only admitted candidates are
          in `keys`, so a chunk the 0.75 cutoff dropped cannot come back --
          the same rule `_guaranteed_rows` holds, and for the same reason:
          the gate is a measured decision this stage has no vote on.
        - IT NEVER SEES THE GUARANTEED ROWS. `_with_guaranteed_rows` appends
          those AFTER this, so they keep their tail position and stay
          "presence, not promotion". Scoring them here would let a row that
          entered on a per-paper guarantee outrank candidates that earned a
          fused rank.
        - IT NEVER FILTERS by default. `apply_rerank` keeps every unscored
          candidate at the tail; shrinking the list here would turn an
          ordering stage into an admission stage and could return fewer
          chunks than the budget allows. The opt-in exception is
          `rerank_min_score`, which does exactly that on purpose.

        The head/tail split, the fail-open and the "score everything sent"
        rule all live in `rank_candidates`, which the eval harnesses call too --
        a hand-rolled copy here would be a second implementation of the
        policy under measurement.

        With FUSION_MODE=jev, `fusion_scorer` first scores the WHOLE fused list
        (see `rank_candidates`); it still never sees the guaranteed rows and
        never filters.
        """
        return await rank_candidates(
            keys,
            query=query_text,
            text_of=lambda key: by_id[key].text,
            fusion_scorer=fusion_scorer,
            reranker=reranker,
            limit=settings.rerank_candidates,
            min_score=settings.rerank_min_score,
        )

    async def _with_guaranteed_rows(
        self, db: AsyncSession, ranked: list, ids: str, qvec: str, threshold: float, guarantee: int
    ) -> list:
        """`ranked` plus each scoped paper's own nearest `guarantee` chunks.

        A no-op at `guarantee <= 0`, which is every non-mention turn: the
        global path issues exactly the query it always did and this method
        returns its argument unchanged.

        The extras go at the TAIL, ordered by their own per-paper rank so a
        truncation further down starves no paper before any other -- the same
        round-robin fairness `apply_per_paper_floor` applies to the pins, for
        the same reason. Tail position is what keeps the guarantee honest:
        being a candidate is not being a good candidate.

        The per-paper cap is re-applied here even though the SQL already
        enforces it, for the reason the budget is re-applied in Python above:
        the bound on how much context a mention turn can pull must not depend
        on a SQL clause surviving a future edit.
        """
        if guarantee <= 0:
            return ranked
        rows = await self._guaranteed_rows(db, ids, qvec, threshold, guarantee)
        seen = {row.id for row in ranked}
        taken: dict[str, int] = {}
        extras = []
        for row in rows:
            if row.id in seen or taken.get(row.paper_id, 0) >= guarantee:
                continue
            taken[row.paper_id] = taken.get(row.paper_id, 0) + 1
            extras.append(row)
        return list(ranked) + extras

    async def _guaranteed_rows(
        self, db: AsyncSession, ids: str, qvec: str, threshold: float, guarantee: int
    ):
        """Each scoped paper's own nearest `guarantee` chunks, whatever their
        global rank.

        `PARTITION BY c.paper_id` is the whole point: the window restarts per
        paper, so the result is bounded at `guarantee * len(scope)` rows and is
        completely independent of how much of the global ranking any one paper
        owns. That independence is the guarantee -- a bigger global pool only
        ever buys a bounded amount of rank domination, and rank domination has
        no bound.

        A SEPARATE query from the ranked one, deliberately. Folding the window
        function into `_dense_only_rows` / `_hybrid_rows` would make every
        un-mentioned turn -- the default, and the overwhelming majority -- pay
        to rank-number a whole 4,500-chunk library per partition for a
        guarantee it never asked for, and would put the two shapes one edit
        away from diverging. This runs only when a caller names papers (<= 10
        of them, `ChatRequest.mentioned_paper_ids`), returns <= 50 rows, and
        hits the same index over the same scope as the ranked query. One extra
        round trip on a mention turn is not measurable next to the LLM call it
        feeds.

        `< :threshold` is the SAME cutoff the ranked query used. The guarantee
        rescues a paper from losing the RANKING, never from failing the gate.
        """
        sql = text("""
            WITH scope AS (
                SELECT value AS paper_id
                FROM jsonb_array_elements_text(CAST(:ids AS jsonb))
            ),
            ranked AS (
                SELECT c.id, c.paper_id, c.chunk_index, c.text, c.section, c.page,
                       (c.embedding <=> CAST(:qvec AS halfvec(768))) AS distance,
                       ROW_NUMBER() OVER (
                           PARTITION BY c.paper_id
                           ORDER BY c.embedding <=> CAST(:qvec AS halfvec(768)), c.id
                       ) AS p_rank
                FROM paper_chunk_embeddings c
                JOIN scope s ON s.paper_id = c.paper_id
                WHERE c.model = :model
                  AND (c.embedding <=> CAST(:qvec AS halfvec(768))) < :threshold
            )
            SELECT id, paper_id, chunk_index, text, section, page, distance, p_rank
            FROM ranked
            WHERE p_rank <= :guarantee
            ORDER BY p_rank ASC, distance ASC
        """)
        rows = await _fetch_traced(
            "retrieval.guaranteed",
            db,
            sql,
            {
                "qvec": qvec,
                "ids": ids,
                "model": settings.embedding_model,
                "threshold": threshold,
                "guarantee": guarantee,
            },
        )
        return rows

    def _renumber_chunks(self, chunks: list[ChunkContext]) -> list[ChunkContext]:
        """Re-number after the floor and the fill have reordered the list.

        `n` is the marker the model cites, so it must follow the order the
        model is shown — same invariant `_to_chunk_contexts` documents.
        """
        return [chunk.model_copy(update={"n": i}) for i, chunk in enumerate(chunks, start=1)]

    def _to_chunk_contexts(self, rows, paper_title_map: dict[str, str]) -> list[ChunkContext]:
        """Number citations contiguously over the FINAL order.

        `n` is the marker the model cites, so it must follow the order the
        model sees -- after fusion and after every cut, never the row order.

        This is the ONE place a retrieval row becomes a ChunkContext, which is
        why `section`/`page` are read with `getattr`: all three row-producing
        queries (`_dense_only_rows`, `_hybrid_rows`, `_guaranteed_rows`) do
        select them, but this method is also handed hand-built rows by the
        eval harnesses and the tests, and a missing column there should
        degrade to "no section" rather than take the whole turn down.

        The TITLE still comes from `paper_title_map`, not from the row --
        composing the header at read time from `papers.title` is what stops a
        rename making thousands of stored rows lie (see chunk_header.py).
        """
        return [
            ChunkContext(
                n=i,
                paper_id=row.paper_id,
                title=paper_title_map.get(row.paper_id, ""),
                chunk_index=row.chunk_index,
                text=row.text,
                section=_section_tuple(getattr(row, "section", None)),
                page=getattr(row, "page", None),
            )
            for i, row in enumerate(rows, 1)
        ]

    async def _dense_only_rows(
        self,
        db: AsyncSession,
        project_id: str,
        ids: str,
        qvec: str,
        threshold: float,
        pool: int,
        *,
        exact: bool,
    ):
        """Dense candidates for the kill-switch path.

        `_dense_ctes` is the scan. The distance gate runs OUTSIDE it, over
        a re-sort: under `relaxed_order` the scan may return rows slightly out
        of order, and a gate inside it would cut the scan instead of the
        result. Top-`pool` then gate is the same set as gate then top-`pool`,
        because the gate keeps a prefix of the distance order.

        `paper_chunk_embeddings` is global, so the query MUST be scoped:
        `project_id` keeps the scan inside one project and the ids (one jsonb
        param rather than an IN list of 100 binds) narrow it to the scope.
        `dense_n` is LEFT JOINed so the scan's row count survives a gate that
        rejects everything (a placeholder row with a NULL id, dropped by
        `_dense_query`).
        """
        # Every path's dense scan runs inside one `retrieval.dense` span, so
        # `_dense_query`'s `retrieval.dense.fallback` always lands there.
        with observability.span("retrieval.dense", kind="retriever") as dense_span:
            rows, _ = await _dense_query(
                db,
                "retrieval.dense.sql",
                _dense_only_sql,
                {
                    "qvec": qvec,
                    "ids": ids,
                    "project_id": project_id,
                    "model": settings.embedding_model,
                    "threshold": threshold,
                    "dense_pool": pool,
                },
                exact=exact,
            )
            observability.set_attributes(dense_span, {"retrieval.hits": len(rows)})
        return rows

    async def _hybrid_rows(
        self,
        db: AsyncSession,
        project_id: str,
        ids: str,
        qvec: str,
        qtext: str,
        threshold: float,
        pool: int,
        *,
        exact: bool,
    ):
        """Both arms in ONE round trip, each carrying its own rank.

        The dense arm keeps the absolute distance gate exactly as tuned. The
        sparse arm's admission is its top-N (`hybrid_sparse_pool`), because
        `ts_rank_cd` has no cross-query-comparable magnitude to threshold on.
        The FULL OUTER JOIN is what makes admission disjunctive: a chunk in
        either arm reaches Python, with a NULL rank for the arm that missed
        it.

        Ranking stops at the ranks. Fusion, the budget and the cut are Python,
        so `evals/retrieval/run_eval.py --hybrid` can import and measure the
        exact policy that ships.

        `pool` is the caller's candidate bound, and only the DENSE arm's LIMIT
        rises to meet it: that arm is a candidate pool (already gated by an
        absolute distance cutoff), so capping it below what the caller asked
        for would silently shrink the pool mid-query. The sparse LIMIT stays
        exactly `hybrid_sparse_pool` because it is not a candidate bound at
        all -- it IS the sparse arm's entire admission rule, since ts_rank_cd
        has no cross-query-comparable magnitude to threshold on, so raising it
        would change which lexical chunks are admitted. At the shipped
        constants (dense 200 against a <= 110 pool) the `max()` returns 200
        unchanged and nothing about the tuned fusion moves.

        The dense arm is `_dense_ctes`, with the gate and `d_rank`
        assigned outside it over a re-sort (`distance, id`, so ties rank
        deterministically). `dense_n` is LEFT JOINed onto the FULL OUTER JOIN
        so the scan's row count survives both arms coming back empty.
        """
        dense_pool = max(settings.hybrid_dense_pool, pool)
        if settings.sparse_backend == "bm25s":
            return await self._bm25s_rows(
                db, project_id, ids, qvec, qtext, threshold, dense_pool, exact=exact
            )

        # Both arms are one statement here, so the dense span times both and
        # the sparse span only reports what its arm contributed.
        with observability.span("retrieval.dense", kind="retriever") as dense_span:
            rows, _ = await _dense_query(
                db,
                "retrieval.hybrid",
                _hybrid_sql,
                {
                    "qvec": qvec,
                    "qtext": qtext,
                    "ids": ids,
                    "project_id": project_id,
                    "model": settings.embedding_model,
                    "threshold": threshold,
                    "dense_pool": dense_pool,
                    "sparse_pool": settings.hybrid_sparse_pool,
                },
                exact=exact,
            )
            observability.set_attributes(
                dense_span,
                {
                    "retrieval.backend": "postgres",
                    "retrieval.hits": sum(1 for r in rows if r.d_rank is not None),
                },
            )
        with observability.span("retrieval.sparse", kind="retriever") as sparse_span:
            observability.set_attributes(
                sparse_span,
                {
                    "retrieval.backend": "postgres",
                    "retrieval.hits": sum(1 for r in rows if r.s_rank is not None),
                    "retrieval.in_dense_query": True,
                },
            )
        return rows

    async def _bm25s_rows(
        self,
        db: AsyncSession,
        project_id: str,
        ids: str,
        qvec: str,
        qtext: str,
        threshold: float,
        dense_pool: int,
        *,
        exact: bool,
    ) -> list[_Candidate]:
        """`_hybrid_rows` with the lexical arm served by the project's bm25s
        index, returning the same row shape.

        (a) The dense arm is `_dense_only_sql` -- the same scan, gate and
        HNSW fallback as the kill switch, at the hybrid dense pool -- and its
        order is `d_rank`, exactly the `ROW_NUMBER() OVER (distance, id)` of
        the hybrid statement. (b) The store ranks the question text; an
        explicit scope (`exact`) masks the index to the scope's chunk ids so
        ranking happens inside the scope, while the whole-project scope ranks
        unmasked. (c) Ids the dense arm did not return are fetched in one
        query filtered on model AND scope, so a stale index entry, a chunk of
        a paper that is not `ready`, or a chunk past the distance gate is
        handled the way the hybrid statement handles it: dropped when it is
        no longer in scope, otherwise kept as a sparse-only row with a NULL
        distance. `s_rank` is the position in the bm25s result.

        No index yet (or a broken one) means the sparse arm is empty and the
        turn is dense-only, never an error.
        """
        with observability.span("retrieval.dense", kind="retriever") as dense_span:
            dense, _ = await _dense_query(
                db,
                "retrieval.dense.sql",
                _dense_only_sql,
                {
                    "qvec": qvec,
                    "ids": ids,
                    "project_id": project_id,
                    "model": settings.embedding_model,
                    "threshold": threshold,
                    "dense_pool": dense_pool,
                },
                exact=exact,
            )
            observability.set_attributes(
                dense_span, {"retrieval.backend": "bm25s", "retrieval.hits": len(dense)}
            )

        with observability.span("retrieval.sparse", kind="retriever") as sparse_span:
            store = bm25_store.store
            idx = await store.get(db, project_id)
            hits: list[str] = []
            if idx is not None:
                allowed = None
                if exact:
                    scope_rows = await _fetch_traced(
                        "retrieval.sparse.scope",
                        db,
                        _SCOPE_CHUNK_IDS_SQL,
                        {"ids": ids, "project_id": project_id, "model": settings.embedding_model},
                    )
                    allowed = [row.id for row in scope_rows]
                try:
                    hits = await asyncio.to_thread(
                        store.search, idx, qtext, settings.hybrid_sparse_pool, allowed
                    )
                except Exception as exc:
                    # Fail open to the neutral value: an index that breaks at
                    # query time costs this turn its lexical arm, never the turn.
                    log.warning(
                        "bm25_search_failed",
                        project_id=project_id,
                        version=idx.version,
                        error=str(exc),
                    )
                    observability.set_attributes(sparse_span, {"retrieval.sparse.failed": True})
                    hits = []

            s_rank = {cid: rank for rank, cid in enumerate(hits, 1)}
            rows = [
                _Candidate(
                    id=row.id,
                    paper_id=row.paper_id,
                    chunk_index=row.chunk_index,
                    text=row.text,
                    section=row.section,
                    page=row.page,
                    distance=row.distance,
                    d_rank=rank,
                    s_rank=s_rank.get(row.id),
                )
                for rank, row in enumerate(dense, 1)
            ]
            in_dense = {row.id for row in dense}
            sparse_only = [cid for cid in hits if cid not in in_dense]
            fetched: dict = {}
            if sparse_only:
                fetched = {
                    row.id: row
                    for row in await _fetch_traced(
                        "retrieval.sparse.rows",
                        db,
                        _SPARSE_ROWS_SQL,
                        {
                            "chunk_ids": json.dumps(sparse_only),
                            "ids": ids,
                            "project_id": project_id,
                            "model": settings.embedding_model,
                        },
                    )
                }
            rows += [
                _Candidate(
                    id=row.id,
                    paper_id=row.paper_id,
                    chunk_index=row.chunk_index,
                    text=row.text,
                    section=row.section,
                    page=row.page,
                    distance=None,
                    d_rank=None,
                    s_rank=s_rank[cid],
                )
                for cid in sparse_only
                if (row := fetched.get(cid)) is not None
            ]

            attributes = {
                "retrieval.backend": "bm25s",
                "retrieval.hits": len(hits),
                "retrieval.dropped": len(sparse_only) - len(fetched),
                "retrieval.index_version": idx.version if idx is not None else 0,
            }
            # A trace attribute must never cost an untraced turn a query.
            if sparse_span.is_recording():
                dirty_since = await _index_freshness(db, project_id)
                attributes["retrieval.dirty"] = dirty_since is not None
                attributes["retrieval.stale_s"] = (
                    _seconds_since(dirty_since) if dirty_since is not None else 0
                )
            observability.set_attributes(sparse_span, attributes)
        return rows
