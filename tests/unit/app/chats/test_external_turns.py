# -*- coding: utf-8 -*-
"""Host-appended external turns against real per-chat transcript stores."""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from qwenpaw.app.chats.external_turns import EXTERNAL_MERGE_SEQ_KEY
from qwenpaw.app.chats.session import DatabaseSession
from qwenpaw.app.chats.transcript_catalog import TranscriptCatalog
from qwenpaw.app.chats.transcript_recorder import TranscriptRecorder
from qwenpaw.hooks.session.session_hook import SessionLoadHook, SessionSaveHook
from qwenpaw.plugins.conversations import ConversationService
from qwenpaw.schemas import AgentRequest, AgentResponse, Message, TextContent

IDENTITY = {"session_id": "chat", "user_id": "user", "channel": "console"}
VOICE_IDS = ["external:v1:user", "external:v1:assistant"]


def _msg(message_id: str, role: str, text: str) -> dict:
    return {
        "id": message_id,
        "name": role,
        "role": role,
        "content": [{"type": "text", "text": text}],
        "metadata": {},
        "created_at": "2026-12-17T00:00:00+00:00",
    }


def _state(*messages: dict) -> dict:
    return {"agent": {"state": {"session_id": "chat", "context": [*messages]}}}


def _context(state: dict) -> list[dict]:
    return state["agent"]["state"]["context"]


def _ids(state: dict) -> list[str]:
    return [item["id"] for item in _context(state)]


def _page_ids(catalog: TranscriptCatalog) -> list[str]:
    page = catalog.get_page(**IDENTITY, limit=100)
    return [message.id for message in page.messages]


def _commit(catalog, turn_id, state, *messages):
    catalog.commit_turn(
        **IDENTITY,
        turn_id=turn_id,
        status="completed",
        messages=[
            (
                Message(
                    id=item["id"],
                    role=item["role"],
                    content=[TextContent(text=item["content"][0]["text"])],
                ).completed(),
                ordinal,
            )
            for ordinal, item in enumerate(messages)
        ],
        runtime={"state": state, "reset_context": False},
    )


def _append(catalog, generation=0, turn_id="v1", **texts):
    return catalog.append_external_turn(
        **IDENTITY,
        context_generation=generation,
        turn_id=turn_id,
        user_text=texts.get("user_text", "现在几点"),
        assistant_text=texts.get("assistant_text", "三点"),
    )


def _rebuild(catalog):
    with catalog._lease(**IDENTITY, create=False) as handle:
        handle.store.rebuild_projections()


def _seed(catalog):
    catalog.start_turn(**IDENTITY, turn_id="t0")
    first = (_msg("u0", "user", "hi"), _msg("a0", "assistant", "hello"))
    _commit(catalog, "t0", _state(*first), *first)


def test_old_snapshot_commit_keeps_concurrent_external_turn(tmp_path):
    catalog = TranscriptCatalog(tmp_path)
    try:
        _seed(catalog)
        assert catalog.context_generation(**IDENTITY) == 0
        # Chat run A reads its snapshot before the voice turn arrives.
        catalog.start_turn(**IDENTITY, turn_id="tA")
        loaded = catalog.read_runtime_state(**IDENTITY).state
        assert _append(catalog) is True
        # Visible immediately to plugin history and to a new reader.
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == [
            "u0",
            "a0",
            *VOICE_IDS,
        ]
        own = (_msg("uA", "user", "task"), _msg("aA", "assistant", "done"))
        _context(loaded).extend(own)
        _commit(catalog, "tA", loaded, *own)

        expected = ["u0", "a0", "uA", "aA", *VOICE_IDS]
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == expected
        assert _page_ids(catalog) == expected
        _rebuild(catalog)
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == expected
        assert _page_ids(catalog) == expected

        # The next run stores the merged turn; nothing is overlaid twice.
        catalog.start_turn(**IDENTITY, turn_id="tB")
        loaded = catalog.read_runtime_state(**IDENTITY).state
        assert loaded["agent"][EXTERNAL_MERGE_SEQ_KEY] > 0
        own = (_msg("uB", "user", "more"), _msg("aB", "assistant", "ok"))
        _context(loaded).extend(own)
        _commit(catalog, "tB", loaded, *own)
        state = catalog.read_runtime_state(**IDENTITY).state
        assert _ids(state) == [*expected, "uB", "aB"]
        with catalog._lease(**IDENTITY, create=False) as handle:
            stored = json.loads(
                handle.store._conn.execute(
                    "SELECT state_json FROM session_runtime",
                ).fetchone()[0],
            )
        assert _ids(stored) == [*expected, "uB", "aB"]
        _rebuild(catalog)
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == _ids(
            state,
        )
        assert Counter(_page_ids(catalog))["external:v1:user"] == 1
    finally:
        catalog.close()


def test_external_turn_idempotency_conflict_and_generation(tmp_path):
    catalog = TranscriptCatalog(tmp_path)
    try:
        _seed(catalog)
        assert _append(catalog) is True
        assert _append(catalog) is False
        with pytest.raises(ValueError):
            _append(catalog, assistant_text="四点")
        with pytest.raises(ValueError):
            _append(catalog, generation=1, turn_id="v2")
        with pytest.raises(ValueError):
            _append(catalog, turn_id="v3", user_text="", assistant_text="")
        # A result alone (no user text) is accepted.
        assert _append(catalog, turn_id="r1", user_text="") is True
        assert _ids(catalog.read_runtime_state(**IDENTITY).state)[-1] == (
            "external:r1:assistant"
        )

        generation, _ = catalog.write_runtime_state(
            **IDENTITY,
            state=_state(),
            reset_context=True,
        )
        assert generation == 1
        assert catalog.context_generation(**IDENTITY) == 1
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == []
        stale = _state(_msg("u", "user", "prior generation"))
        stale["agent"]["_context_generation"] = 0
        with pytest.raises(ValueError, match="generation changed"):
            catalog.write_runtime_state(**IDENTITY, state=stale)
        with pytest.raises(ValueError):
            _append(catalog, turn_id="v4")
        assert _append(catalog, generation=1, turn_id="v5") is True
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == [
            "external:v5:user",
            "external:v5:assistant",
        ]
        _rebuild(catalog)
        assert _ids(catalog.read_runtime_state(**IDENTITY).state) == [
            "external:v5:user",
            "external:v5:assistant",
        ]
        # Retrying an old-generation turn stays a no-op, not a new write.
        assert _append(catalog) is False
    finally:
        catalog.close()


def test_ordinary_chat_state_is_unchanged(tmp_path):
    catalog = TranscriptCatalog(tmp_path)
    try:
        _seed(catalog)
        state = catalog.read_runtime_state(**IDENTITY).state
        assert EXTERNAL_MERGE_SEQ_KEY not in state["agent"]
        assert state == _state(
            _msg("u0", "user", "hi"),
            _msg("a0", "assistant", "hello"),
        )
    finally:
        catalog.close()


@pytest.mark.asyncio
async def test_uninitialized_chat_reaches_plugin_history(tmp_path):
    catalog = TranscriptCatalog(tmp_path)
    session = DatabaseSession(
        catalog=catalog,
        legacy_save_dir=str(tmp_path / "sessions"),
    )
    try:
        assert catalog.context_generation(**IDENTITY) == 0
        assert _append(catalog) is True
        assert catalog.context_generation(**IDENTITY) == 0
        chat = SimpleNamespace(**IDENTITY)
        workspace = SimpleNamespace(session=session)

        async def selected():
            return workspace, chat

        services = SimpleNamespace(
            selected_conversation=selected,
            guard=lambda: None,
        )
        history = await ConversationService(
            SimpleNamespace(_services=services),
        ).history()
        assert [(m.role, m.content) for m in history] == [
            ("user", "现在几点"),
            ("assistant", "三点"),
        ]
        assert _page_ids(catalog) == VOICE_IDS
    finally:
        catalog.close()


@pytest.mark.asyncio
async def test_session_hooks_keep_loaded_mark_through_compaction(tmp_path):
    """A run that compacted a loaded turn must not get it back; a later
    turn that arrived during the run must survive the run's save."""
    catalog = TranscriptCatalog(tmp_path)
    session = DatabaseSession(
        catalog=catalog,
        legacy_save_dir=str(tmp_path / "sessions"),
    )
    try:
        _seed(catalog)
        assert _append(catalog) is True
        request = AgentRequest(**IDENTITY, input=[])
        recorder = TranscriptRecorder(store=catalog, request=request)
        await recorder.start()
        ctx = SimpleNamespace(
            request=request,
            workspace=SimpleNamespace(session=session),
            session_id="chat",
            session_state=None,
            mode_state={},
            extras={},
        )
        await SessionLoadHook().run(ctx)
        assert _ids({"agent": ctx.session_state})[-2:] == VOICE_IDS
        assert _append(catalog, turn_id="v2", user_text="") is True
        compacted = {
            "state": {
                "session_id": "chat",
                "summary": "talked about the time",
                "context": [_msg("aR", "assistant", "run reply")],
            },
        }
        ctx.agent = SimpleNamespace(state_dict=lambda: dict(compacted))
        await SessionSaveHook().run(ctx)
        await recorder.observe(AgentResponse(status="completed"))
        state = await session.get_session_state_dict(**IDENTITY)
        assert _ids(state) == ["aR", "external:v2:assistant"]
    finally:
        catalog.close()
