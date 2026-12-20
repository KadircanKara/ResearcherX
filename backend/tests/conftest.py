"""Test bootstrap.

The env overrides MUST happen before any `app.*` import: settings are read
at import time, and inside the dev container the process env points at the
real postgres (and real LLM/embedding keys). Tests run on a throwaway sqlite
file and never touch the network — every agent/LLM/search/embedding call is
faked.
"""

import os
import tempfile

_TMPDIR = tempfile.mkdtemp(prefix="rx-tests-")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{_TMPDIR}/test.db?timeout=30"
os.environ["ENVIRONMENT"] = "dev"
os.environ["LLM_API_KEY"] = "test-key-never-used"
os.environ["LLM_BASE_URL"] = "http://localhost:1/v1"  # unroutable: fail fast if hit
os.environ["EMBEDDING_API_KEY"] = "test-key-never-used"
os.environ["EMBEDDING_BASE_URL"] = "http://localhost:1/v1"  # unroutable: fail fast if hit
# Overriding the primary key is not enough: LLM_FALLBACKS carries its own
# base_url/api_key/model per entry, and pydantic-settings reads it straight
# from .env when it is not overridden here. Without this line a populated
# fallback chain puts live credentials into every test run — and pytest
# prints the whole Settings repr, keys included, in an assertion failure.
os.environ["LLM_FALLBACKS"] = "[]"
# Same leak, second source: the eval judge reads JUDGE_BASE_URL/JUDGE_API_KEY,
# and a dev .env that points the judge at another vendor puts that vendor's
# live key into Settings here too. Empty is the shipped default ("share the
# LLM's endpoint"), which is also what the judge config tests assert against.
os.environ["JUDGE_BASE_URL"] = ""
os.environ["JUDGE_API_KEY"] = ""
# Paired with JUDGE_BASE_URL: an OpenRouter id from .env would otherwise reach
# the default --judge-model while the endpoint above is blanked.
os.environ["JUDGE_MODEL"] = "gpt-4.1-mini"
# Jev's OpenRouter key: same repr-leak rule as the judge pair.
os.environ["DECISIONS_API_KEY"] = ""
# The paper-summary OpenRouter key: same repr-leak rule as the judge pair.
os.environ["SUMMARY_API_KEY"] = ""
# A dev .env carrying a Jev arm (RERANK_PROVIDER=jev, FUSION_MODE=jev, ...)
# must not change the stage defaults the suite assumes, or trip the Jev
# validator at import.
os.environ["RERANK_PROVIDER"] = "cohere"
os.environ["FUSION_MODE"] = "rrf"
os.environ["RERANK_ENABLED"] = "true"
os.environ["JEV_QUESTION"] = "noul"
os.environ["JEV_BATCH_SIZE"] = "1"
# docker-compose.yml sets this to 150 for the Jev setup, and `make test` runs
# inside that container.
os.environ["RERANK_CANDIDATES"] = "100"
os.environ.pop("RERANK_MIN_SCORE", None)
# Same for the dev search settings (bm25s, 1:1, k=60): the suite asserts on
# the config.py values.
os.environ["SPARSE_BACKEND"] = "postgres"
os.environ["HYBRID_DENSE_WEIGHT"] = "0.7"
os.environ["HYBRID_SPARSE_WEIGHT"] = "0.3"
os.environ["HYBRID_RRF_K"] = "30"
# Tracing stays OFF under test (no exporter, no network), and the Langfuse
# secret must not reach Settings for the same repr-leak reason as above.
# Tests that assert on spans install an in-memory provider themselves.
os.environ["LANGFUSE_PUBLIC_KEY"] = ""
os.environ["LANGFUSE_SECRET_KEY"] = ""
# Auth stays on the dev seam under test; a dev .env pointing at Supabase must
# not route identity through the network.
os.environ["AUTH_MODE"] = "dev"
os.environ["SUPABASE_URL"] = ""
os.environ["REQUIRE_AUTH"] = "false"
os.environ["DEMO_MAX_USERS"] = "0"
# The bm25 rebuild scheduler needs Postgres advisory locks; the scheduler's
# tests drive `tick` directly with the lock and the subprocess faked.
os.environ["BM25_SCHEDULER_ENABLED"] = "false"
for _feature in ("LATEX", "RESEARCH", "PAPER_URL", "SHARING", "MANUAL_PAPERS"):
    os.environ[f"FEATURE_{_feature}"] = "true"
for _limit in (
    "USER_MAX_PAPERS",
    "USER_CHAT_TURNS_PER_DAY",
    "USER_LLM_ASSISTS_PER_DAY",
    "USER_INGESTS_PER_DAY",
    "GLOBAL_CHAT_TURNS_PER_DAY",
):
    os.environ[_limit] = "0"

import asyncio  # noqa: E402
from unittest.mock import patch  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402

from app.api.v1.research import cancel_watchers  # noqa: E402
from app.core.security import _storage as limiter_storage  # noqa: E402
from app.db import models  # noqa: F401, E402 — register models on metadata
from app.db.base import Base  # noqa: E402
from app.db.session import engine  # noqa: E402
from app.llm.client import reset_pool  # noqa: E402
from app.services.task_registry import registry  # noqa: E402


@pytest.fixture(autouse=True)
def no_paper_summary_task():
    """Ingest and manual-paper creation schedule a background summary (an LLM
    call and an embedding, on a session of its own). Stubbed for every test
    so none spawns one; `test_paper_summary_service.py` keeps the real
    `schedule_summary` and drives it directly."""
    with patch("app.services.paper_summary_service.schedule_summary") as stub:
        yield stub


@pytest_asyncio.fixture(autouse=True)
async def fresh_db():
    """Empty schema + clean limiter windows per test.

    The rate limiter is in-memory and module-global: without the reset,
    API-level tests share per-IP budgets across the session and trip
    3/hour limits in unrelated tests.

    cancel_all() runs in the teardown (after yield) so it executes in the
    SAME event loop that spawned the background tasks. pytest-asyncio uses
    a per-function event loop by default; cancelling from a different loop
    (setup of the next test) is a no-op and the aiosqlite file handle stays
    open, causing DROP TABLE to deadlock. Teardown-placement guarantees
    same-loop cancellation, so the next test's drop_all sees no open handles.
    """
    limiter_storage.reset()
    reset_pool()  # provider failover index is sticky module state
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield
    await registry.cancel_all()
    registry.closing = False  # module-global: reopen it for the next test
    await cancel_watchers()  # grace-window watchers aren't in the registry
    # Give aiosqlite worker threads time to drain after task cancellation.
    # asyncio.gather returns once the coroutine is done, but the underlying
    # SQLite thread may still be finishing its last operation + closing the
    # file handle.  A brief sleep lets those threads exit before the next
    # test's drop_all acquires the writer lock.
    await asyncio.sleep(0.1)  # give aiosqlite threads time to release file handle


import httpx  # noqa: E402

from app.db.session import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402


@pytest_asyncio.fixture
async def db_session():
    async with SessionLocal() as session:
        yield session


@pytest_asyncio.fixture
async def client():
    # raise_app_exceptions=False: an unhandled exception in a route still gets
    # Starlette's default 500 response (ServerErrorMiddleware sends it before
    # re-raising) — without this flag httpx re-raises the exception instead of
    # returning that response, so tests asserting on `resp.status_code` for a
    # genuine server error can never see it.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
