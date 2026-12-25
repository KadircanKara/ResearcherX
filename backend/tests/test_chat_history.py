"""What a chat turn carries of its own conversation, and how a follow-up
survives an embedding failure after the query rewrite."""

import json
from unittest.mock import AsyncMock, patch

import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import ChatConversation, ChatMessage, Paper, Project, ProjectMember, User
from app.db.seed import seed_users
from app.services.chat_service import ChatService, conversation_context


def _m(role: str, content: str) -> dict:
    return {"role": role, "content": content}


def test_a_conversation_under_the_cap_is_sent_whole():
    prior = [_m("user", "one"), _m("assistant", "two")]

    assert conversation_context("q", prior, [], max_chars=100) == prior


def test_the_oldest_messages_are_dropped_past_the_cap():
    prior = [_m("user", "a" * 10), _m("assistant", "b" * 10), _m("user", "c" * 10)]

    assert conversation_context("q", prior, [], max_chars=20) == prior[1:]


def test_an_oversized_message_ends_the_window_rather_than_leaving_a_gap():
    prior = [_m("user", "old"), _m("assistant", "b" * 50), _m("user", "new")]

    assert conversation_context("q", prior, [], max_chars=20) == [_m("user", "new")]


def test_the_newest_message_is_kept_even_when_it_alone_exceeds_the_cap():
    """A follow-up is about the answer just given; dropping it would leave
    "explain that" with nothing to refer to."""
    prior = [_m("user", "old"), _m("assistant", "b" * 50)]

    assert conversation_context("q", prior, [], max_chars=20) == prior[1:]


def test_a_history_hit_already_in_the_window_is_not_repeated():
    prior = [_m("user", "one"), _m("assistant", "two")]

    assert conversation_context("q", prior, [prior[1]], max_chars=100) == prior


def test_the_current_question_coming_back_as_a_hit_is_dropped():
    assert conversation_context("q", [], [_m("user", "q")], max_chars=100) == []


def test_a_hit_from_before_the_window_goes_ahead_of_it():
    """It is older than everything in the window, so placed last it would read
    as the turn the question follows on from."""
    prior = [_m("user", "a" * 10), _m("assistant", "b" * 10)]

    got = conversation_context("q", prior, [prior[0]], max_chars=10)

    assert got == [prior[0], prior[1]]


@pytest_asyncio.fixture
async def seeded(db_session: AsyncSession):
    await seed_users(db_session)
    await db_session.commit()


@pytest_asyncio.fixture
async def you(db_session: AsyncSession, seeded):
    return (
        await db_session.execute(select(User).where(User.email == "you@researcherx.dev"))
    ).scalar_one()


@pytest_asyncio.fixture
async def project(db_session: AsyncSession, you: User) -> Project:
    p = Project(owner_id=you.id, title="Chat Svc Test", topic_keywords=[])
    db_session.add(p)
    await db_session.flush()
    db_session.add(ProjectMember(project_id=p.id, user_id=you.id, role="owner"))
    await db_session.commit()
    await db_session.refresh(p)
    return p


@pytest_asyncio.fixture
async def follow_up(db_session: AsyncSession, project: Project, you: User) -> ChatConversation:
    """A conversation whose last row is the just-saved follow-up question."""
    conv = ChatConversation(project_id=project.id, title="c", created_by=you.id)
    db_session.add(conv)
    db_session.add(Paper(project_id=project.id, title="Paper A", source="manual", status="ready"))
    await db_session.flush()
    for role, content in (
        ("user", "first question"),
        ("assistant", "first answer"),
        ("user", "and the other one?"),
    ):
        db_session.add(ChatMessage(conversation_id=conv.id, role=role, content=content))
        await db_session.flush()
    await db_session.commit()
    return conv


async def _run_turn(conv: ChatConversation, embed: AsyncMock):
    """Drive one follow-up turn; returns (events, retrieval mock, stream mock)."""

    async def fake_stream():
        yield "answer"

    svc = ChatService()
    retrieve = AsyncMock(return_value=[])
    with (
        patch.object(svc._embedding_svc, "embed", embed),
        patch.object(svc, "_retrieve_history", AsyncMock(return_value=[])),
        patch.object(svc._reformulator, "run", AsyncMock(return_value="rewritten query")),
        patch.object(svc, "_retrieve_paper_chunks", retrieve),
        patch.object(svc._chat_agent, "stream", return_value=fake_stream()) as stream,
        patch.object(svc._conv_svc, "save_message", AsyncMock()),
    ):
        events = [e async for e in svc.respond(conv.id, "and the other one?")]
    return events, retrieve, stream


async def test_a_failed_embedding_of_the_rewrite_falls_back_to_the_question(follow_up):
    """The question's own embedding is already in hand, so losing the second
    call costs the turn some recall and never the answer."""
    question_vector = [0.5] * 768

    async def embed(text, **_):
        if text == "rewritten query":
            raise RuntimeError("embedding endpoint down")
        return question_vector

    events, retrieve, _ = await _run_turn(follow_up, AsyncMock(side_effect=embed))

    assert [e["event"] for e in events][-1] == "done"
    _db, _papers, vector, query_text = retrieve.await_args.args
    assert vector == question_vector
    # The rewrite still drives keyword search and the reranker, neither of
    # which needs the embedding endpoint.
    assert query_text == "rewritten query"


async def test_respond_caps_the_history_it_sends_to_the_model(follow_up):
    embed = AsyncMock(return_value=[0.0] * 768)

    with patch.object(settings, "chat_history_max_chars", len("first answer")):
        events, _, stream = await _run_turn(follow_up, embed)

    assert json.loads(events[-1]["data"]) == {"citations": []}
    assert stream.call_args.args[0].prior_messages == [_m("assistant", "first answer")]
