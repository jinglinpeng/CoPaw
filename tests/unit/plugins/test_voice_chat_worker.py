# -*- coding: utf-8 -*-
"""Voice Chat worker against a scripted DashScope realtime provider."""

import asyncio
import base64
import importlib.util
import json
import logging
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[3] / "plugins/bundle/voice-chat"
KEY = "sk-secret-test-key"


def _load():
    spec = importlib.util.spec_from_file_location(
        "voice_chat_worker",
        ROOT / "worker.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worker_module = _load()


class FakeProvider:
    """Records client events; acknowledges creates and deletes."""

    def __init__(self, auto_delete=True):
        self.sent, self.headers, self.url = [], None, None
        self.inbox = asyncio.Queue()
        self.auto_delete = auto_delete
        self.push("session.created")

    def push(self, kind, **fields):
        self.inbox.put_nowait(json.dumps({"type": kind, **fields}))

    async def send(self, raw):
        event = json.loads(raw)
        self.sent.append(event)
        kind = event["type"]
        if kind == "session.update":
            self.push("session.updated", session=event["session"])
        elif kind == "conversation.item.create":
            self.push("conversation.item.created", item=event["item"])
        elif kind == "conversation.item.delete" and self.auto_delete:
            self.push("conversation.item.deleted", item_id=event["item_id"])

    async def recv(self):
        raw = await self.inbox.get()
        if raw is None:
            raise ConnectionError("closed")
        return raw

    def __aiter__(self):
        return self

    async def __anext__(self):
        raw = await self.inbox.get()
        if raw is None:
            raise StopAsyncIteration
        return raw

    async def close(self):
        self.inbox.put_nowait(None)

    def kinds(self, kind):
        return [e for e in self.sent if e["type"] == kind]


class FakePeer:
    def __init__(self):
        self.handlers, self.events = {}, []
        self.replies = {"input.start": {"works": [], "controlled": False}}
        self.intent_gate = None

    def register_method(self, name, handler):
        self.handlers[name] = handler

    async def call(self, method, params):
        assert method == "host.event"
        self.events.append(params)
        if params["type"] == "intent" and self.intent_gate is not None:
            await self.intent_gate.wait()
        return self.replies.get(params["type"], {})

    def types(self):
        return [e["type"] for e in self.events]

    def of(self, kind):
        return [e for e in self.events if e["type"] == kind]


class FakeContext:
    def __init__(self):
        self.peer, self.states = FakePeer(), []

    async def set_state(self, state):
        self.states.append(state)


async def flush(delay=0.02):
    await asyncio.sleep(delay)


@pytest_asyncio.fixture
async def make(monkeypatch):
    monkeypatch.setattr(worker_module, "FINAL_WAIT", 0.3)
    monkeypatch.setattr(worker_module, "MODE_WAIT", 0.3)
    monkeypatch.setattr(worker_module, "DELETE_WAIT", 0.3)
    created = []

    async def build(provider=None, history=(), works=()):
        provider = provider or FakeProvider()
        ctx = FakeContext()
        worker = worker_module.Worker()

        async def connect(url, additional_headers, **_kw):
            provider.url, provider.headers = url, additional_headers
            return provider

        worker._connect = connect
        worker.bind(ctx)
        await worker.start({})
        created.append(worker)
        result = await ctx.peer.handlers["voice.open"](
            {
                "api_key": KEY,
                "history": list(history),
                "works": list(works),
                "language": "中文",
            },
            None,
        )
        assert result == {}
        return worker, ctx.peer, provider

    yield build
    for worker in created:
        await worker.stop()


def pcm(n=4):
    return base64.b64encode(bytes(n)).decode()


def respond(provider, *events, status="completed", rid="resp_1"):
    provider.push("response.created", response={"id": rid})
    for kind, fields in events:
        provider.push(kind, response_id=rid, **fields)
    provider.push("response.done", response={"id": rid, "status": status})


def utterance(provider, turn, text=None):
    provider.push("input_audio_buffer.speech_started", item_id=turn)
    provider.push("input_audio_buffer.speech_stopped", item_id=turn)
    provider.push("input_audio_buffer.committed", item_id=turn)
    if text is not None:
        provider.push(
            "conversation.item.input_audio_transcription.completed",
            item_id=turn,
            transcript=text,
        )


def audio_events(*chunks, transcript="你好"):
    events = [("response.output_item.added", {"item": {"id": "out_1"}})]
    events += [("response.audio.delta", {"delta": c}) for c in chunks]
    events.append(
        ("response.audio_transcript.done", {"transcript": transcript}),
    )
    return events


def act(call_id, item, **args):
    return [
        (
            "response.output_item.added",
            {"item": {"id": item, "type": "function_call"}},
        ),
        (
            "response.function_call_arguments.done",
            {
                "call_id": call_id,
                "name": "act",
                "arguments": json.dumps(args, ensure_ascii=False),
            },
        ),
    ]


@pytest.mark.asyncio
async def test_open_configures_one_realtime_session(make, caplog):
    caplog.set_level(logging.DEBUG)
    history = [
        {"role": "user", "content": "列三个项目"},
        {"role": "assistant", "content": "甲、乙、丙"},
    ]
    works = [{"id": 1, "title": "分析 A", "status": "running"}]
    worker, peer, provider = await make(history=history, works=works)
    assert "qwen-audio-3.0-realtime-flash" in provider.url
    assert provider.url.startswith("wss://dashscope.aliyuncs.com/")
    assert provider.headers == {"Authorization": "Bearer " + KEY}
    session = provider.kinds("session.update")[0]["session"]
    assert session["turn_detection"]["type"] == "server_vad"
    assert session["input_audio_format"] == "pcm"
    assert session["output_audio_format"] == "pcm"
    assert session["tools"][0]["function"]["name"] == "act"
    assert "中文" in session["instructions"]
    items = [e["item"] for e in provider.kinds("conversation.item.create")]
    assert [i["role"] for i in items] == ["user", "assistant", "system"]
    assert items[1]["content"][0]["type"] == "output_text"
    assert "1. 分析 A" in items[2]["content"][0]["text"]
    assert "核对模式" in items[2]["content"][0]["text"]
    assert peer.events == []
    assert KEY not in caplog.text


@pytest.mark.asyncio
async def test_plain_chat_streams_in_order(make):
    worker, peer, provider = await make()
    await peer.handlers["voice.audio"]({"seq": 0, "pcm": pcm()}, None)
    await flush()
    assert provider.kinds("input_audio_buffer.append")[0]["audio"] == pcm()
    utterance(provider, "turn_1", "你好")
    respond(provider, *audio_events("QQ==", "Qg=="))
    await flush()
    assert peer.types() == [
        "input.start",
        "input.end",
        "input.final",
        "output.start",
        "output.audio",
        "output.audio",
        "output.end",
    ]
    start = peer.of("output.start")[0]
    assert start["turn"] == "turn_1"
    assert [e["seq"] for e in peer.of("output.audio")] == [0, 1]
    assert peer.of("output.end")[0] == {
        "type": "output.end",
        "id": start["id"],
        "text": "你好",
        "interrupted": False,
    }
    assert not provider.kinds("conversation.item.delete")
    assert not peer.of("intent")


@pytest.mark.asyncio
async def test_barge_in_stops_output_and_drops_late_audio(make):
    worker, peer, provider = await make()
    utterance(provider, "turn_1", "讲个故事")
    provider.push("response.created", response={"id": "r1"})
    provider.push("response.audio.delta", delta="QQ==")
    provider.push("response.audio_transcript.delta", delta="从前")
    await flush()
    provider.push("input_audio_buffer.speech_started", item_id="turn_2")
    provider.push("response.audio.delta", delta="Qg==")
    provider.push("response.done", response={"status": "cancelled"})
    await flush()
    assert len(peer.of("output.audio")) == 1
    end = peer.of("output.end")
    assert len(end) == 1 and end[0]["interrupted"] and end[0]["text"] == "从前"
    assert provider.kinds("response.cancel")
    assert peer.types().index("output.end") < len(peer.types()) - 1
    assert peer.of("input.start")[-1]["turn"] == "turn_2"


@pytest.mark.asyncio
async def test_controlled_turn_sends_one_intent_and_speaks_answer(make):
    worker, peer, provider = await make()
    works = [{"id": 1, "title": "分析 A", "status": "running"}]
    peer.replies["input.start"] = {"works": works, "controlled": True}
    peer.replies["intent"] = {"text": "已提交取消请求", "works": works, "speak": True}
    utterance(provider, "turn_1")
    respond(
        provider,
        ("response.audio.delta", {"delta": "QQ=="}),
        *act("call_1", "fc_1", op="cancel", target=1),
        *act("call_2", "fc_2", op="start", text="分析项目 B 的后端"),
    )
    await flush()
    assert not peer.of("intent")  # waits for the final transcript
    assert not peer.of("output.start")  # held audio is never played
    provider.push(
        "conversation.item.input_audio_transcription.completed",
        item_id="turn_1",
        transcript="取消第一个，改做 B 的后端",
    )
    await flush()
    intents = peer.of("intent")
    assert intents == [
        {
            "type": "intent",
            "turn": "turn_1",
            "actions": [
                {"op": "cancel", "target": 1},
                {"op": "start", "text": "分析项目 B 的后端"},
            ],
        },
    ]
    outputs = [
        e["item"]
        for e in provider.kinds("conversation.item.create")
        if e["item"]["type"] == "function_call_output"
    ]
    assert [o["call_id"] for o in outputs] == ["call_1", "call_2"]
    assert "已提交取消请求" in outputs[0]["output"]
    assert len(provider.kinds("response.create")) == 1
    respond(provider, *audio_events("QQ==", transcript="已提交取消请求"), rid="r2")
    await flush()
    start = peer.of("output.start")
    assert len(start) == 1 and start[0]["turn"] == "turn_1"
    assert peer.of("output.end")[0]["text"] == "已提交取消请求"
    deleted = {
        e["item_id"] for e in provider.kinds("conversation.item.delete")
    }
    assert {"turn_1", "fc_1", "fc_2", "out_1"} <= deleted
    assert {o["id"] for o in outputs} <= deleted


@pytest.mark.asyncio
async def test_unspoken_intent_only_confirms_tools(make):
    worker, peer, provider = await make()
    peer.replies["input.start"] = {"works": [], "controlled": True}
    peer.replies["intent"] = {"text": "第一项运行中", "works": [], "speak": False}
    utterance(provider, "turn_1", "第一个怎么样了")
    respond(provider, *act("call_1", "fc_1", op="query", target=1))
    await flush()
    assert peer.of("intent")[0]["actions"] == [{"op": "query", "target": 1}]
    assert not provider.kinds("response.create")
    assert not peer.of("output.start")
    deleted = {
        e["item_id"] for e in provider.kinds("conversation.item.delete")
    }
    assert {"turn_1", "fc_1"} <= deleted


@pytest.mark.asyncio
async def test_controlled_chat_draft_and_invalid_calls(make):
    worker, peer, provider = await make()
    peer.replies["input.start"] = {"works": [], "controlled": True}
    peer.replies["intent"] = {
        "text": "早上好",
        "works": [],
        "speak": True,
        "keep": True,
    }
    utterance(provider, "turn_1", "早上好")
    respond(provider, *audio_events("QQ==", transcript="早上好呀"))
    await flush()
    assert peer.of("intent")[0]["actions"] == [{"op": "reply", "text": "早上好呀"}]
    assert not peer.of("output.start")
    respond(provider, *audio_events("QQ==", transcript="早上好"), rid="r2")
    await flush()
    deleted = {
        e["item_id"] for e in provider.kinds("conversation.item.delete")
    }
    assert "turn_1" not in deleted  # ordinary chat stays in context
    # Reply mixed with a task operation is rejected as a whole.
    utterance(provider, "turn_2", "好的，取消一")
    respond(
        provider,
        *act("call_1", "fc_1", op="reply", text="好的"),
        *act("call_2", "fc_2", op="cancel", target=1),
        rid="r3",
    )
    await flush()
    assert len(peer.of("intent")) == 1
    assert peer.of("error")


@pytest.mark.asyncio
@pytest.mark.parametrize("late_start", [False, True])
async def test_mute_drops_partial_speech_including_late_vad(make, late_start):
    worker, peer, provider = await make()
    await worker.audio({"seq": 0, "pcm": pcm(640)})
    await flush()
    if late_start:
        await worker.audio({"discard": True})
    provider.push(
        "input_audio_buffer.speech_started", item_id="old", audio_start_ms=0
    )
    await flush()
    if not late_start:
        await worker.audio({"discard": True})
    provider.push("input_audio_buffer.speech_stopped", item_id="old")
    provider.push("input_audio_buffer.committed", item_id="old")
    provider.push(
        "conversation.item.input_audio_transcription.completed",
        item_id="old",
        transcript="检查项目",
    )
    respond(provider, *act("c", "fc", op="start", text="检查项目"))
    await flush()
    assert not peer.of("intent")
    assert not peer.of("output.start")
    await worker.audio({"seq": 1, "pcm": pcm(640)})
    await flush()
    frames = provider.kinds("input_audio_buffer.append")
    assert [len(base64.b64decode(f["audio"])) for f in frames] == [
        640,
        48000,
        640,
    ]
    provider.push(
        "input_audio_buffer.speech_started", item_id="new", audio_start_ms=1300
    )
    provider.push("input_audio_buffer.speech_stopped", item_id="new")
    provider.push(
        "conversation.item.input_audio_transcription.completed",
        item_id="new",
        transcript="你好",
    )
    respond(provider, *audio_events("QQ=="))
    await flush()
    assert [e["text"] for e in peer.of("input.final") if e["text"]] == ["你好"]
    assert len(peer.of("output.start")) == 1


@pytest.mark.asyncio
async def test_corrupt_audio_discards_turn_and_late_response(make):
    worker, peer, provider = await make()
    audio = peer.handlers["voice.audio"]
    await audio({"seq": 0, "pcm": pcm()}, None)
    provider.push("input_audio_buffer.speech_started", item_id="turn_1")
    await flush()
    await audio({"seq": 2, "pcm": pcm()}, None)  # frame 1 lost
    await flush()
    assert peer.of("input.final") == [
        {"type": "input.final", "turn": "turn_1", "text": ""},
    ]
    assert peer.of("input.end")[0]["turn"] == "turn_1"
    assert provider.kinds("input_audio_buffer.clear")
    assert peer.of("error")
    assert KEY not in json.dumps(peer.events)
    respond(provider, *audio_events("QQ=="))
    provider.push(
        "conversation.item.input_audio_transcription.completed",
        item_id="turn_1",
        transcript="迟到",
    )
    await flush()
    assert not peer.of("output.start")
    assert len(peer.of("input.final")) == 1
    assert provider.kinds("response.cancel")
    await audio({"seq": 3, "pcm": pcm()}, None)
    await flush()
    assert len(provider.kinds("input_audio_buffer.append")) == 2


@pytest.mark.asyncio
async def test_uplink_waits_for_cleanup(make):
    provider = FakeProvider(auto_delete=False)
    worker, peer, provider = await make(provider)
    peer.replies["input.start"] = {"works": [], "controlled": True}
    peer.replies["intent"] = {"text": "运行中", "works": [], "speak": False}
    utterance(provider, "turn_1", "第一个呢")
    respond(provider, *act("call_1", "fc_1", op="query", target=0))
    await flush()
    deletes = provider.kinds("conversation.item.delete")
    assert deletes
    await peer.handlers["voice.audio"]({"seq": 0, "pcm": pcm()}, None)
    await flush()
    assert not provider.kinds("input_audio_buffer.append")
    assert (await peer.handlers["voice.present"]({"text": "A 完成"}, None)) == {
        "busy": True,
    }
    for event in deletes:
        provider.push("conversation.item.deleted", item_id=event["item_id"])
    await flush()
    assert len(provider.kinds("input_audio_buffer.append")) == 1


@pytest.mark.asyncio
async def test_present_speaks_given_text_or_reports_busy(make):
    worker, peer, provider = await make()
    present = peer.handlers["voice.present"]
    provider.push("input_audio_buffer.speech_started", item_id="turn_1")
    await flush()
    assert await present({"text": "A 已完成"}, None) == {"busy": True}
    provider.push("input_audio_buffer.speech_stopped", item_id="turn_1")
    provider.push(
        "conversation.item.input_audio_transcription.failed",
        item_id="turn_1",
    )
    await flush()
    assert peer.of("input.final")[0]["text"] == ""
    await asyncio.sleep(2.1)  # no response: the turn expires
    assert await present({"text": "A 已完成"}, None) == {}
    speech = provider.kinds("response.create")[-1]["response"]
    assert speech["tool_choice"] == "none" and speech["tools"] == []
    note = provider.kinds("conversation.item.create")[-1]["item"]
    assert note["role"] == "user" and "A 已完成" in note["content"][0]["text"]
    respond(provider, *audio_events("QQ==", transcript="A 已完成"))
    await flush()
    start = peer.of("output.start")[0]
    assert start["turn"] == ""
    assert peer.of("output.end")[0]["text"] == "A 已完成"
    deleted = {
        e["item_id"] for e in provider.kinds("conversation.item.delete")
    }
    assert {note["id"], "out_1"} <= deleted


@pytest.mark.asyncio
async def test_interrupt_and_stale_intent(make):
    worker, peer, provider = await make()
    utterance(provider, "turn_1", "讲个笑话")
    provider.push("response.created", response={"id": "r1"})
    provider.push("response.audio.delta", delta="QQ==")
    await flush()
    assert await peer.handlers["voice.interrupt"]({}, None) == {}
    await flush()
    assert peer.of("output.end")[0]["interrupted"]
    provider.push("response.audio.delta", delta="Qg==")
    provider.push("response.done", response={"status": "cancelled"})
    await flush()
    assert len(peer.of("output.audio")) == 1
    # Host answers after the user already started a new turn: no speech.
    peer.replies["input.start"] = {"works": [], "controlled": True}
    peer.replies["intent"] = {"text": "运行中", "works": [], "speak": True}
    peer.intent_gate = asyncio.Event()
    utterance(provider, "turn_2", "第一个呢")
    respond(provider, *act("c1", "fc_1", op="query", target=1), rid="r2")
    await flush()
    provider.push("input_audio_buffer.speech_started", item_id="turn_3")
    await flush()
    peer.intent_gate.set()
    await flush()
    assert not provider.kinds("response.create")


@pytest.mark.asyncio
async def test_provider_error_is_redacted(make):
    worker, peer, provider = await make()
    provider.push(
        "error",
        error={"message": f"bad key {KEY} Bearer abc"},
    )
    await flush()
    message = peer.of("error")[0]["message"]
    assert KEY not in message and "abc" not in message


@pytest.mark.asyncio
async def test_disconnect_ends_turns_and_reopen_ignores_old_intent(make):
    worker, peer, provider = await make()
    utterance(provider, "turn_1", "讲个故事")
    provider.push("response.created", response={"id": "r1"})
    provider.push("response.audio.delta", delta="QQ==")
    await flush()
    provider.push("input_audio_buffer.speech_started", item_id="turn_2")
    await flush()
    provider.inbox.put_nowait(None)  # provider drops the socket
    await flush()
    assert peer.of("error")[-1]["message"]
    assert [e["turn"] for e in peer.of("input.final")] == ["turn_1", "turn_2"]
    assert len(peer.of("output.end")) == 1
    # An intent answered after reopening must not touch the new socket.
    second = FakeProvider()
    second.auto_delete = False

    async def connect(url, additional_headers, **_kw):
        return second

    peer.replies["input.start"] = {"works": [], "controlled": True}
    peer.replies["intent"] = {"text": "运行中", "works": [], "speak": True}
    peer.intent_gate = asyncio.Event()
    worker._connect = connect
    await peer.handlers["voice.open"]({"api_key": KEY}, None)
    first_sent = len(second.sent)
    third = FakeProvider()

    async def connect_third(url, additional_headers, **_kw):
        return third

    utterance(second, "turn_3", "第一个呢")
    respond(second, *act("c1", "fc_1", op="query", target=1))
    await flush()
    assert peer.of("intent")
    worker._connect = connect_third
    await peer.handlers["voice.open"]({"api_key": KEY}, None)
    peer.intent_gate.set()
    await flush()
    assert not third.kinds("conversation.item.delete")
    assert not third.kinds("response.create")
    assert len(second.sent) >= first_sent


@pytest.mark.asyncio
async def test_delete_timeout_discards_held_audio_and_disconnects(make):
    worker, peer, provider = await make(
        provider=FakeProvider(auto_delete=False)
    )
    await worker._delete(["old"])
    await worker.audio({"seq": 0, "pcm": pcm()})
    worker._release(["old"])
    await flush()
    assert not provider.kinds("input_audio_buffer.append")
    assert peer.of("error")
    assert worker._ws is None


@pytest.mark.asyncio
async def test_downlink_burst_keeps_order_and_late_transcript(make):
    _, peer, provider = await make()
    utterance(provider, "t")
    respond(provider, *audio_events(*[pcm(960) for _ in range(320)]))
    async with asyncio.timeout(3):
        while len(peer.of("output.audio")) < 320:
            await asyncio.sleep(0.01)
    assert [a["seq"] for a in peer.of("output.audio")] == list(range(320))
    assert "output.end" not in peer.types()
    provider.push(
        "conversation.item.input_audio_transcription.completed",
        item_id="t",
        transcript="晚到的转写",
    )
    await flush()
    assert peer.types()[-2:] == ["input.final", "output.end"]
