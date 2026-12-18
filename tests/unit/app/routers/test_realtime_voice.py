# -*- coding: utf-8 -*-
"""Contract at the Console, isolated worker and task ownership boundaries."""

import asyncio
import base64
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from qwenpaw.app.chats.models import ChatSpec
from qwenpaw.app.realtime_voice import VoiceCall, history_text
from qwenpaw.app.routers import realtime_voice as routes
from qwenpaw.app.voice_tasks import Conversation, VoiceTasks, Work


def test_only_bounded_conversation_text_reaches_worker():
    context = [
        {"role": "system", "content": "private"},
        {"role": "tool", "content": "private"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_call", "text": "private"},
                {"type": "text", "text": "response"},
            ],
        },
        [{"role": "user", "content": "next"}],
    ]

    def history():
        return history_text({"agent": {"state": {"context": context}}})

    assert history() == [
        dict(role="assistant", content="response"),
        dict(role="user", content="next"),
    ]
    context.extend([{"role": "user", "content": "x" * 9000}] * 50)
    assert sum(len(x["content"]) for x in history()) <= 8000


def test_grants_are_scoped_single_use_and_revoked_on_replacement(monkeypatch):
    app = FastAPI()
    app.include_router(routes.router)
    chat = ChatSpec(session_id="s", user_id="default", channel="console")
    ws = SimpleNamespace(
        agent_id="agent",
        config=SimpleNamespace(backend="qwenpaw"),
        chat_manager=SimpleNamespace(get_chat=AsyncMock(return_value=chat)),
        transcript_store=SimpleNamespace(
            context_generation=Mock(return_value=0)
        ),
        session=SimpleNamespace(ensure_legacy_migrated=AsyncMock()),
    )
    ref = SimpleNamespace(
        admit=AsyncMock(),
        activate=AsyncMock(),
        spec=object(),
        invocation=nullcontext,
    )
    monkeypatch.setattr(routes, "_extension", lambda _: ref)
    monkeypatch.setattr(routes, "_key", lambda _: "provider-secret")
    monkeypatch.setattr(
        routes, "get_agent_for_request", AsyncMock(return_value=ws)
    )
    app.state.multi_agent_manager = SimpleNamespace(
        get_loaded_agent=lambda _: ws
    )

    async def serve(socket, _key, grant):
        await grant.check(socket.app.state)
        await socket.send_json({"type": "ready"})
        await socket.receive_json()

    monkeypatch.setattr(routes, "_serve", serve)
    path = "/realtime-voice/sessions"
    with TestClient(app) as client:

        def issue():
            return client.post(path, json={"chat_id": chat.id})

        def stream(row):
            return client.websocket_connect(
                f"{path}/{row['session_id']}/stream"
            )

        def rejected(row, token):
            with stream(row) as sock, pytest.raises(WebSocketDisconnect):
                sock.send_json({"type": "auth", "token": token})
                sock.receive_json()

        chat.user_id = "other"
        assert issue().status_code == 404
        chat.user_id = "default"
        chat.archived_at = chat.created_at
        assert issue().status_code == 404
        chat.archived_at = None
        first = issue().json()
        second = issue().json()
        assert set(second) == {"session_id", "token"}
        rejected(first, first["token"])
        rejected(second, "incorrect")
        with stream(second) as sock:
            sock.send_json({"type": "auth", "token": second["token"]})
            assert sock.receive_json() == {"type": "ready"}
            rejected(second, second["token"])
            sock.send_json({"type": "stop"})
        rejected(second, second["token"])
        third = issue().json()
        ws.transcript_store.context_generation.return_value = 1
        rejected(third, third["token"])
        ws.config.backend = "other"
        assert issue().status_code == 409


@pytest.fixture
def call():
    ws = SimpleNamespace(
        transcript_store=SimpleNamespace(
            append_external_turn=Mock(return_value=True)
        )
    )
    tasks = VoiceTasks(
        SimpleNamespace(),
        Conversation("agent", "chat", "session", "default", 0),
        True,
    )
    return VoiceCall(
        AsyncMock(), AsyncMock(), tasks, AsyncMock(return_value=(ws, object()))
    )


async def utter(call, key, text, actions):
    await call.event(dict(type="input.start", turn=key))
    await call.event(dict(type="input.end", turn=key))
    await call.event(dict(type="input.final", turn=key, text=text))
    return await call.event(dict(type="intent", turn=key, actions=actions))


@pytest.mark.asyncio
async def test_confirm_whole_utterance_once_and_invalidate_on_new_speech(call):
    call.tasks.submit = Mock()
    ops = [dict(op="start", text="read A"), dict(op="start", text="read B")]
    await utter(call, "first", "do two things", ops)
    confirm = dict(type="confirm", command_id=call.proposal[0], input_seq=1)
    await call.event(dict(type="input.start", turn="no"))
    await call.control(confirm)
    call.tasks.submit.assert_not_called()
    await utter(call, "again", "do it", ops)
    await call.control(confirm)
    call.tasks.submit.assert_not_called()
    confirm.update(command_id=call.proposal[0], input_seq=3)
    await asyncio.gather(call.control(confirm), call.control(confirm))
    call.tasks.submit.assert_called_once()
    assert call.tasks.submit.call_args.args[2] == ops
    await utter(
        call, "invalid", "bad target", ops + [dict(op="cancel", target=88)]
    )
    assert call.proposal is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "question",
    [
        "第二个呢，只说他的代号。",
        "第 2 项的结果？",
        "What is task #2's code name?",
        "How about the second one?",
    ],
)
async def test_task_reference_cannot_be_answered_from_a_chat_draft(
    call, question
):
    call.tasks.items[1] = Work(1, "松树", status="completed", result="青柠")
    call.tasks.items[2] = Work(2, "竹子", status="cancelled")
    for action in (dict(op="reply", text="竹。"), dict(op="query", target=1)):
        result = await utter(call, "request", question, [action])
        assert result["text"] == "第二项已取消" and not result["keep"]
        assert call.speech.targets == (2,)
    casual = await utter(call, "chat", "你好", [dict(op="reply", text="早上好")])
    assert casual["keep"] and casual["text"] == "早上好"
    pause = await utter(
        call, "pause", "Give me a second", [dict(op="reply", text="OK")]
    )
    assert pause["keep"] and pause["text"] == "OK"
    lie = await utter(call, "lie", "你好", [dict(op="reply", text="任务已完成")])
    assert not lie["speak"] and not call.speech


@pytest.mark.asyncio
async def test_same_requirements_for_another_project_do_not_replace_work(call):
    call.tasks.items[1] = Work(1, "检查松树", status="running", run=object())
    action = dict(op="amend", target=1, text="检查竹子，禁止执行代码")
    await utter(call, "more", "也按刚才的标准检查竹子项目。", [action])
    assert call.proposal[1] == [dict(op="start", text=action["text"])]
    await utter(call, "another", "竹子项目也按刚才的标准，只做静态检查", [action])
    assert call.proposal[1] == [dict(op="start", text=action["text"])]
    await utter(call, "change", "把第一项改成检查竹子", [action])
    assert call.proposal[1] == [action]
    await utter(call, "unclear", "竹子呢", [action])
    assert call.proposal is None


@pytest.mark.asyncio
async def test_empty_notification_retries_once_and_waits_for_user(call):
    call.tasks.items[1] = Work(1, "松树", status="cancelled")
    call.tasks.pending.add(1)
    call.worker.call.return_value = {}
    await call.refresh()
    await call.event(dict(type="output.empty", turn=""))
    await call.event(dict(type="input.start", turn="more"))
    await call.refresh()
    assert call.worker.call.await_count == 1
    await call.event(dict(type="input.end", turn="more"))
    await call.refresh()
    await call.event(dict(type="output.empty", turn=""))
    await call.refresh()
    assert call.worker.call.await_count == 2
    call.socket.send_json.assert_awaited_with(
        dict(type="notice", message="第一项已取消")
    )


@pytest.mark.asyncio
async def test_speech_is_rechecked_before_release_and_interrupt_drops_tail(
    call,
):
    call.tasks.items[1] = Work(1, "compile", status="running")
    actions = [dict(op="query", target=1)]
    reply = await utter(call, "first", "progress", actions)
    frame = base64.b64encode(b"xx").decode()

    async def candidate(turn):
        await call.event(dict(type="output.start", turn=turn, id=turn))
        await call.event(dict(type="output.audio", id=turn, seq=0, pcm=frame))
        call.socket.send_bytes.assert_not_called()

    await candidate("first")
    call.tasks.items[1].status = "failed"
    await call.event(
        dict(
            type="output.end",
            id="first",
            text=reply["text"],
            interrupted=False,
        )
    )
    call.socket.send_bytes.assert_not_called()
    await utter(call, "second", "progress", actions)
    await candidate("second")
    await call.event(
        dict(type="output.end", id="second", text="done", interrupted=False)
    )
    call.socket.send_bytes.assert_not_called()
    reply = await utter(call, "third", "progress", actions)
    await candidate("third")
    await call.event(
        dict(
            type="output.end",
            id="third",
            text=reply["text"],
            interrupted=False,
        )
    )
    call.socket.send_bytes.assert_awaited_once_with(bytes(4) + b"xx")
    await call.control(dict(type="interrupt"))
    await call.event(dict(type="output.audio", id="third", seq=1, pcm=frame))
    assert call.socket.send_bytes.await_count == 1


@pytest.mark.asyncio
async def test_announcements_wait_and_merge_in_assignment_order(call):
    for i in [3, 1, 2]:
        call.tasks.items[i] = Work(i, str(i), status="completed")
        call.tasks.pending.add(i)
    call.worker.call.return_value = {}
    await call.event(dict(type="input.start", turn="busy"))
    await call.refresh()
    call.worker.call.assert_not_awaited()
    await call.event(dict(type="input.end", turn="busy"))
    await call.refresh()
    assert call.speech.targets == (1, 2, 3)
    assert call.tasks.pending == {1, 2, 3}
    await call.event(dict(type="output.start", turn="", id="notification"))
    await call.control(
        dict(type="playback", id="notification", status="started")
    )
    assert not call.tasks.pending and not call.announced


@pytest.mark.asyncio
async def test_audio_gap_never_submits_truncated_input(call):
    call.socket.receive.return_value = {
        "type": "websocket.receive",
        "bytes": (1).to_bytes(4, "big") + b"xx",
    }
    with pytest.raises(ValueError):
        await routes._listen(call, asyncio.Queue())
    call.worker.call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [False, True])
async def test_completed_chat_requires_matching_tool_evidence(
    call, monkeypatch, denied
):
    from agentscope.message import ToolResultState
    from qwenpaw.app.routers import console

    ws, _ = await call.validate()
    ws.agent_id = "agent"
    ws.config = SimpleNamespace()
    call.tasks.state.multi_agent_manager = SimpleNamespace(
        get_loaded_agent=lambda _: ws
    )
    ws.chat_manager = AsyncMock()
    entries = (
        []
        if denied
        else [
            SimpleNamespace(
                ctx=SimpleNamespace(tool_call_id="tool"),
                end_state="success",
                status="completed",
                final_response=SimpleNamespace(state=ToolResultState.SUCCESS),
            )
        ]
    )
    call.tasks.state.app_services = SimpleNamespace(
        tool_coordinator=SimpleNamespace(
            observe_scope=lambda _: nullcontext(entries)
        ),
    )
    finished = asyncio.get_running_loop().create_future()
    finished.set_result(None)
    result = dict(
        status="completed",
        output=[
            dict(
                role="tool",
                type="plugin_call_output",
                content=[dict(data=dict(call_id="tool"))],
            ),
            dict(
                role="assistant",
                content=[dict(type="text", text="task result")],
            ),
        ],
    )
    bg = SimpleNamespace(result=result, asyncio_task=finished)
    submit = AsyncMock(return_value=(bg, 1))
    monkeypatch.setattr(console, "submit_console_task", submit)
    parent = SimpleNamespace(session_id="root", user_id="default", meta={})
    call.tasks.submit(ws, parent, [dict(op="start", text="compile")], "cmd")
    await asyncio.gather(*call.tasks.jobs)
    payload = submit.await_args.args[1]
    assert payload["request_context"]["root_session_id"] == "root"
    assert (
        payload["request_context"]["stop_session_id"] == payload["session_id"]
    )
    work = call.tasks.items[1]
    assert work.status == ("unknown" if denied else "completed")
    saved = ws.transcript_store.append_external_turn.call_args.kwargs
    assert ("task result" in saved["assistant_text"]) is not denied
    assert not call.tasks.pending  # no call connected when the work finished


def test_scroll_summary_replaces_synthetic_history_without_secret_values():
    scroll = {
        "continuation_summary": {
            "covered_seq": [1, 7],
            "active_task": "Review release notes",
            "status": "in_progress",
        },
    }
    context = [
        dict(role="user", name="memory", content="private scroll index"),
        dict(role="user", content="token=private-password"),
        dict(role="user", content="last question"),
    ]
    snapshot = {"agent": {"scroll": scroll, "state": {"context": context}}}
    history = history_text(snapshot)
    assert len(history) == 2
    assert "Review release notes" in history[0]["content"]
    assert history[-1]["content"] == "last question"
    scroll["summary_update_failed"] = True
    assert history_text(snapshot) == history[-1:]
