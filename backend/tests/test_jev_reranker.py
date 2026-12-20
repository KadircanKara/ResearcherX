"""JevReranker: one OpenRouter /systemone request per document, fail-open as a whole.

Network-free: every test injects an httpx.MockTransport client."""

import json
import math

import httpx
import pytest

from app.services import jev_reranker as jr
from app.services.jev_reranker import JevReranker


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _reranker(handler, **kw) -> JevReranker:
    args = dict(
        api_key="k",
        model="~typesafe/jev-latest",
        base_url="https://openrouter.test/api/v1/systemone",
        question="noul",
        concurrency=4,
        timeout_s=1.0,
        client=_client(handler),
    )
    args.update(kw)
    return JevReranker(**args)


def _noul(p: float, cost: float = 0.00001) -> dict:
    return {
        "model": "typesafe/jev-1.13-20260917",
        "answers": {"relevant": {"type": "noul", "noul": p}},
        "usage": {"input_tokens": 300, "output_tokens": 20, "cost": cost},
    }


def test_payload_puts_question_and_passage_in_state_and_one_noul():
    p = jr.build_payload("m", "noul", "how do swarms stay connected?", "relay chain")
    assert p["model"] == "m"
    assert p["state"] == {"question": "how do swarms stay connected?", "passage": "relay chain"}
    q = p["questions"]["relevant"]
    assert q["type"] == "noul"
    assert "`passage`" in q["instructions"] and "`question`" in q["instructions"]
    assert set(q["criteria"]) == {"true", "false"}


def test_score_payload_has_four_ordered_levels():
    q = jr.build_payload("m", "score", "q", "d")["questions"]["relevant"]
    assert q["type"] == "score"
    assert len(q["criteria"]) == 4


def test_parse_noul_and_score():
    assert jr.parse_relevance(_noul(0.8), "noul") == 0.8
    body = {"answers": {"relevant": {"type": "score", "score": 1.5}}}
    assert jr.parse_relevance(body, "score") == pytest.approx(0.5)


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"answers": {}},
        {"answers": {"relevant": {"type": "score", "score": 2}}},  # asked noul
        {"answers": {"relevant": {"type": "noul", "noul": "high"}}},
        {"answers": {"relevant": {"type": "noul", "noul": math.nan}}},
        {"answers": {"relevant": {"type": "noul", "noul": 1.4}}},
    ],
)
def test_parse_rejects_malformed_bodies(body):
    with pytest.raises(ValueError):
        jr.parse_relevance(body, "noul")


async def test_scores_every_document_and_sorts_best_first():
    scores = {"a": 0.2, "b": 0.9, "c": 0.5}
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append((request.headers["authorization"], payload["state"]["passage"]))
        return httpx.Response(200, json=_noul(scores[payload["state"]["passage"]]))

    out = await _reranker(handler).rerank("q", ["a", "b", "c"], top_n=3)
    assert [(r.index, r.relevance_score) for r in out] == [(1, 0.9), (2, 0.5), (0, 0.2)]
    assert sorted(p for _, p in seen) == ["a", "b", "c"]
    assert all(auth == "Bearer k" for auth, _ in seen)


async def test_top_n_truncates_after_sorting():
    def handler(request):
        return httpx.Response(200, json=_noul(0.1 if b"x" in request.content else 0.7))

    out = await _reranker(handler).rerank("q", ["x", "y"], top_n=1)
    assert [r.index for r in out] == [1]


async def test_documents_are_capped_like_cohere():
    lengths = []

    def handler(request):
        lengths.append(len(json.loads(request.content)["state"]["passage"]))
        return httpx.Response(200, json=_noul(0.5))

    await _reranker(handler).rerank("q", ["z" * 5000], top_n=1)
    assert lengths == [2000]


async def test_empty_documents_make_no_call():
    def handler(request):
        raise AssertionError("no request expected")

    assert await _reranker(handler).rerank("q", [], top_n=5) == []


async def test_no_key_is_no_opinion():
    def handler(request):
        raise AssertionError("no request expected")

    assert await _reranker(handler, api_key="").rerank("q", ["a"], top_n=1) is None


async def test_a_429_is_retried(monkeypatch):
    monkeypatch.setattr(jr, "_BACKOFF_S", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(429)
        return httpx.Response(200, json=_noul(0.6))

    out = await _reranker(handler).rerank("q", ["a"], top_n=1)
    assert out is not None and out[0].relevance_score == 0.6
    assert calls["n"] == 3


async def test_a_499_is_retried(monkeypatch):
    monkeypatch.setattr(jr, "_BACKOFF_S", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(499)
        return httpx.Response(200, json=_noul(0.7))

    out = await _reranker(handler).rerank("q", ["a"], top_n=1)
    assert out is not None and out[0].relevance_score == 0.7
    assert calls["n"] == 2


async def test_one_exhausted_request_fails_the_whole_call_open(monkeypatch):
    """Partial scores would put the failed chunk at the tail: never used."""
    monkeypatch.setattr(jr, "_BACKOFF_S", 0.0)

    def handler(request):
        if b'"passage": "bad"' in request.content or b'"passage":"bad"' in request.content:
            return httpx.Response(429)
        return httpx.Response(200, json=_noul(0.5))

    assert await _reranker(handler).rerank("q", ["ok", "bad", "ok2"], top_n=3) is None


async def test_a_malformed_200_fails_open():
    def handler(request):
        return httpx.Response(200, json={"answers": {"relevant": {"type": "score", "score": 1}}})

    assert await _reranker(handler).rerank("q", ["a"], top_n=1) is None


async def test_a_400_is_not_retried():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(400, json={"error": "bad"})

    assert await _reranker(handler).rerank("q", ["a"], top_n=1) is None
    assert calls["n"] == 1


async def test_concurrency_is_bounded():
    import asyncio

    state = {"now": 0, "peak": 0}

    async def handler(request):
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        return httpx.Response(200, json=_noul(0.5))

    await _reranker(handler, concurrency=3).rerank("q", [str(i) for i in range(12)], top_n=12)
    assert state["peak"] <= 3


def test_build_returns_none_without_key(monkeypatch):
    monkeypatch.setattr(jr.settings, "decisions_api_key", "")
    assert jr.build_jev_reranker() is None


def test_build_uses_settings(monkeypatch):
    monkeypatch.setattr(jr.settings, "decisions_api_key", "k")
    monkeypatch.setattr(jr.settings, "jev_question", "score")
    r = jr.build_jev_reranker()
    assert isinstance(r, JevReranker) and r.question == "score"


@pytest.mark.parametrize(
    "usage",
    [{"input_tokens": "lots", "cost": "n/a"}, "not-a-dict", ["x"]],
)
async def test_unparseable_usage_never_costs_the_scores(usage):
    """Telemetry must not be able to fail the call: every answer was valid."""
    scores = {"a": 0.2, "b": 0.9}

    def handler(request):
        passage = json.loads(request.content)["state"]["passage"]
        body = _noul(scores[passage])
        body["usage"] = usage
        return httpx.Response(200, json=body)

    out = await _reranker(handler).rerank("q", ["a", "b"], top_n=2)
    assert [(r.index, r.relevance_score) for r in out] == [(1, 0.9), (0, 0.2)]


async def test_a_hanging_request_hits_the_deadline_and_fails_open():
    import asyncio
    import time

    async def handler(request):
        await asyncio.sleep(30)
        return httpx.Response(200, json=_noul(0.5))

    r = _reranker(handler, deadline_s=0.2, timeout_s=60.0)
    start = time.monotonic()
    assert await r.rerank("q", ["a", "b"], top_n=2) is None
    assert time.monotonic() - start < 2.0


async def test_a_terminal_failure_aborts_the_remaining_requests():
    calls = {"n": 0}

    async def handler(request):
        import asyncio

        calls["n"] += 1
        await asyncio.sleep(0.01)  # a real request yields; a sync mock never would
        return httpx.Response(400, json={"error": "bad"})

    out = await _reranker(handler, concurrency=1).rerank("q", [str(i) for i in range(10)], top_n=10)
    assert out is None
    assert calls["n"] < 10


async def test_retry_after_is_capped(monkeypatch):
    import time

    monkeypatch.setattr(jr, "_MAX_RETRY_AFTER_S", 0.05)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "600"})
        return httpx.Response(200, json=_noul(0.6))

    start = time.monotonic()
    out = await _reranker(handler).rerank("q", ["a"], top_n=1)
    assert time.monotonic() - start < 2.0
    assert out is not None and out[0].relevance_score == 0.6


class CountingPacer:
    def __init__(self) -> None:
        self.waits = 0

    async def wait(self) -> None:
        self.waits += 1


async def test_every_request_waits_on_the_pacer_including_retries(monkeypatch):
    monkeypatch.setattr(jr, "_BACKOFF_S", 0.0)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429)
        return httpx.Response(200, json=_noul(0.5))

    pacer = CountingPacer()
    out = await _reranker(handler, pacer=pacer).rerank("q", ["a", "b"], top_n=2)
    assert out is not None
    assert pacer.waits == calls["n"] == 3


def test_the_default_pacer_is_the_shared_jev_pacer():
    def handler(request):
        raise AssertionError("no request expected")

    assert _reranker(handler)._pacer is jr.jev_pacer()


# --- batch mode -------------------------------------------------------------


def _batch_answer(scores: list[float], cost: float = 0.0001) -> dict:
    return {
        "model": "typesafe/jev-1.13-20260917",
        "answers": {
            q: {"type": "noul", "noul": s} for (_, q), s in zip(jr.batch_keys(len(scores)), scores)
        },
        "usage": {"input_tokens": 400 * len(scores), "output_tokens": 20, "cost": cost},
    }


@pytest.mark.parametrize(
    ("n", "size", "expected"),
    [
        (0, 50, []),
        (1, 50, [1]),
        (50, 50, [50]),
        (51, 50, [26, 25]),
        (113, 50, [38, 38, 37]),
        (150, 50, [50, 50, 50]),
        (5, 1, [1, 1, 1, 1, 1]),
    ],
)
def test_split_evenly_never_leaves_a_tiny_tail(n, size, expected):
    ranges = jr.split_evenly(n, size)
    assert [hi - lo for lo, hi in ranges] == expected
    assert [lo for lo, _ in ranges] == [hi for _, hi in [(0, 0), *ranges[:-1]]][: len(ranges)]


def test_batch_payload_names_each_passage_in_its_own_question():
    p = jr.build_batch_payload("m", "noul", "what?", ["d1", "d2"])
    assert p["state"] == {"question": "what?", "passage_01": "d1", "passage_02": "d2"}
    assert list(p["questions"]) == ["relevant_01", "relevant_02"]
    q2 = p["questions"]["relevant_02"]
    assert q2["type"] == "noul"
    assert "`passage_02`" in q2["instructions"] and "`passage`" not in q2["instructions"]
    assert all("`passage_02`" in v for v in q2["criteria"].values())
    # The single-passage wording is unchanged apart from the key.
    assert q2["instructions"] == jr._NOUL["instructions"].replace("`passage`", "`passage_02`")


def test_batch_payload_renames_score_levels_too():
    p = jr.build_batch_payload("m", "score", "q", ["d"])
    levels = p["questions"]["relevant_01"]["criteria"]
    assert len(levels) == 4 and all("`passage_01`" in lv for lv in levels)


def test_parse_batch_is_all_or_nothing():
    assert jr.parse_batch(_batch_answer([0.1, 0.9]), "noul", 2) == [0.1, 0.9]
    body = _batch_answer([0.1, 0.9])
    del body["answers"]["relevant_02"]
    with pytest.raises(ValueError):
        jr.parse_batch(body, "noul", 2)


def test_batch_size_below_one_is_refused():
    with pytest.raises(ValueError):
        _reranker(lambda r: httpx.Response(200), batch_size=0)


async def test_batch_mode_sends_even_batches_and_keeps_document_order():
    docs = [f"d{i}" for i in range(7)]
    relevance = {d: i / 10 for i, d in enumerate(docs)}
    batches = []

    def handler(request):
        state = json.loads(request.content)["state"]
        passages = [state[p] for p, _ in jr.batch_keys(len(state) - 1)]
        batches.append(passages)
        return httpx.Response(200, json=_batch_answer([relevance[d] for d in passages]))

    out = await _reranker(handler, batch_size=3).rerank("q", docs, top_n=7)
    assert sorted(len(b) for b in batches) == [2, 2, 3]
    assert sorted(d for b in batches for d in b) == docs
    assert [(r.index, r.relevance_score) for r in out] == [(i, i / 10) for i in range(6, -1, -1)]


async def test_one_failed_batch_fails_the_whole_call_open(monkeypatch):
    monkeypatch.setattr(jr, "_BACKOFF_S", 0.0)

    def handler(request):
        state = json.loads(request.content)["state"]
        if "bad" in state.values():
            return httpx.Response(503)
        n = len(state) - 1
        return httpx.Response(200, json=_batch_answer([0.5] * n))

    out = await _reranker(handler, batch_size=2).rerank("q", ["a", "b", "bad", "c"], top_n=4)
    assert out is None


async def test_batch_documents_are_capped_like_cohere():
    seen = []

    def handler(request):
        state = json.loads(request.content)["state"]
        seen.extend(v for k, v in state.items() if k != "question")
        return httpx.Response(200, json=_batch_answer([0.5] * (len(state) - 1)))

    await _reranker(handler, batch_size=2, max_doc_chars=3).rerank("q", ["abcdef", "xy"], top_n=2)
    assert sorted(seen) == ["abc", "xy"]


async def test_batch_mode_is_recorded_on_the_span_with_summed_usage():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from app.core import observability

    def handler(request):
        n = len(json.loads(request.content)["state"]) - 1
        return httpx.Response(200, json=_batch_answer([0.5] * n, cost=0.001))

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    observability.install_provider(provider)
    try:
        await _reranker(handler, batch_size=50).rerank("q", [str(i) for i in range(113)], 113)
        await _reranker(handler).rerank("q", ["a"], 1)
    finally:
        observability.install_provider(None)

    batch, single = [s for s in exporter.get_finished_spans() if s.name == "jev.rerank"]
    meta = "langfuse.observation.metadata."
    assert batch.attributes[meta + "mode"] == "batch"
    assert batch.attributes[meta + "batch_size"] == 50
    assert batch.attributes[meta + "n_requests"] == 3
    assert json.loads(batch.attributes["langfuse.observation.cost_details"]) == {
        "total": pytest.approx(0.003)
    }
    assert json.loads(batch.attributes["langfuse.observation.usage_details"])["input"] == 400 * 113
    assert single.attributes[meta + "mode"] == "single"
    assert single.attributes[meta + "batch_size"] == 1
    assert single.attributes[meta + "n_requests"] == 1


def test_build_passes_the_batch_size(monkeypatch):
    monkeypatch.setattr(jr.settings, "decisions_api_key", "k")
    monkeypatch.setattr(jr.settings, "jev_batch_size", 50)
    r = jr.build_jev_reranker()
    assert r is not None and r.batch_size == 50
