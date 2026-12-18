# -*- coding: utf-8 -*-
"""DashScope realtime voice worker run by the host through PluginProcess.

One provider socket per call: PCM16 mono 16 kHz in, 24 kHz out, server VAD.
Plain chat streams straight to the host. Work operations, progress queries
and, while the host controls the call, chat drafts go through the native
``act`` function; the host decides what may be spoken.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import collections
import json
import logging
import re
import uuid
from typing import Any

URL = (
    "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
    "?model=qwen-audio-3.0-realtime-flash"
)
VOICE = "longanqian"
WINDOW = 8  # host.event calls in flight
HOLD_LIMIT = 16000 * 2 * 10  # uplink bytes kept while old items are deleted
MODE_WAIT = 3.0
FINAL_WAIT = 5.0
DELETE_WAIT = 3.0
SILENT_TURN = 6.0
# Server VAD can retain speech across input_audio_buffer.clear. Force a
# pause longer than the 800 ms endpoint and its start padding on mute.
MUTE_SILENCE = bytes(48_000)  # 1.5 seconds of 16 kHz PCM16
OPS = {"start", "amend", "cancel", "query", "reply"}

logger = logging.getLogger(__name__)

ACT = {
    "type": "function",
    "function": {
        "name": "act",
        "description": ("提交本句话的一项操作，宿主核对后才会生效。一句话涉及几项就调用几次。"),
        "parameters": {
            "type": "object",
            "properties": {
                "op": {
                    "type": "string",
                    "enum": sorted(OPS),
                    "description": (
                        "start 新建工作；amend 修改；cancel 取消；query 查询进度"
                        "或结果；reply 核对模式下的闲聊草稿"
                    ),
                },
                "target": {
                    "type": "integer",
                    "description": "工作编号，从 1 起；query 填 0 表示沿用上次所指",
                },
                "text": {
                    "type": "string",
                    "description": ("start/amend 写完整的范围和要求，reply 写一句答复草稿"),
                },
            },
            "required": ["op"],
        },
    },
}

RULES = (
    "默认是自由对话，打招呼或闲聊时直接语音回答，禁止调用函数。只有清单明确写着当前为核对模式时才允许使用reply。"
    "你是 QwenPaw 的语音助手，与用户在同一个聊天里交谈，回答口语化、简短。"
    "用户交代、修改、取消工作或询问工作进度和结果时调用 act："
    "start 新建工作，text 写完整范围和要求。对另一个对象也按同样的标准做，必须用 start，保留已有工作。"
    "仅在用户明确要求修改已有工作时用 amend，target 为工作编号，"
    "text 写修改后的完整范围；cancel 取消 target；query 查询 target，"
    "0 表示沿用上次所指。原样复述、否定、假设、停止播报都不算操作。"
    "不要声称已经执行，不要编造工作状态。"
    "工作清单以最新一条系统消息为准。清单注明核对模式时，每句话都必须先调用 act，"
    "普通闲聊用 op=reply，text 写一句答复草稿，不要直接回答。"
    "收到 act 的返回后，只逐字念一次其中要求念的话，不再调用工具。"
    "系统消息要求主动播报时，逐字念一次给定的话。"
)


def _event(kind: str, **fields: Any) -> str:
    return json.dumps(
        {"type": kind, "event_id": "event_" + uuid.uuid4().hex, **fields},
        ensure_ascii=False,
    )


def _message(item_id: str, role: str, text: str) -> dict:
    kind = "output_text" if role == "assistant" else "input_text"
    return {
        "id": item_id,
        "type": "message",
        "role": role,
        "content": [{"type": kind, "text": text}],
    }


def _new_id(prefix: str = "item_") -> str:
    return prefix + uuid.uuid4().hex[:24]


def _works_text(works: list, controlled: bool) -> str:
    rows = [
        f"{w.get('id')}. {w.get('title', '')}（{w.get('status', '')}）"
        for w in works
        if isinstance(w, dict)
    ]
    if rows:
        return (
            "当前工作清单：" + "；".join(rows) + "。当前为核对模式。"
            "追问清单中任一项的代号、进度或结果必须 query，不要用 reply 或从标题猜测。"
        )
    if controlled:
        return "当前没有工作。当前为核对模式。"
    return (
        "当前没有工作。当前为自由对话模式，不要调用 query。"
        "对聊天记录里的列表、编号和代号的提问，直接根据聊天文字语音回答。"
        "闲聊请直接回答，不调用act或reply。"
    )


def _actions(calls: list) -> list | None:
    """Return the turn's actions, or None when any call is unusable."""
    out = []
    for name, raw in calls:
        try:
            args = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return None
        if name != "act" or not isinstance(args, dict):
            return None
        op, target, text = args.get("op"), args.get("target"), args.get("text")
        if op not in OPS or (text is not None and not isinstance(text, str)):
            return None
        if target is not None and (
            isinstance(target, bool) or not isinstance(target, int)
        ):
            return None
        text = (text or "").strip()
        action: dict[str, Any] = {"op": op}
        if op in {"amend", "cancel"} and not (target and target > 0):
            return None
        if op in {"start", "amend", "reply"} and not text:
            return None
        if op in {"amend", "cancel", "query"}:
            action["target"] = max(target or 0, 0)
        if op in {"start", "amend", "reply"}:
            action["text"] = text
        out.append(action)
    if len(out) > 1 and any(a["op"] == "reply" for a in out):
        return None  # a chat draft and work operations are exclusive
    return out


class Turn:
    """One user utterance, keyed by the provider's input item id."""

    def __init__(self, turn_id: str, gen: int) -> None:
        loop = asyncio.get_running_loop()
        self.gen = gen
        self.id = turn_id
        self.mode: asyncio.Future = loop.create_future()
        self.final: asyncio.Future = loop.create_future()
        self.ended = self.committed = self.dead = self.settled = False
        self.reply: Reply | None = None
        self.items: list[str] = []  # temporary model-context items


class Reply:
    """One provider response: for a user turn, a host speak, or a notice."""

    def __init__(self, kind: str, gen: int, turn: Turn | None = None) -> None:
        self.kind, self.gen, self.turn = kind, gen, turn  # turn|speak|present
        self.queue: asyncio.Queue = asyncio.Queue()
        self.dropped = False
        self.out: dict | None = None
        self.text = ""
        self.items: list[str] = []
        self.call_ids: list[str] = []
        self.temp: list[str] = []  # items created for this response only
        self.keep = False  # keep the spoken answer as ordinary chat


class Worker:
    """PluginProcess component; see the module docstring."""

    def __init__(self) -> None:
        self.ctx: Any = None
        self.config: dict = {}
        self._connect: Any = None
        self._ws: Any = None
        self._key = ""
        self._send_lock = asyncio.Lock()
        self._out: asyncio.Queue | None = None
        self._queued_audio = 0
        self._tasks: set[asyncio.Task] = set()
        self._loops: list[asyncio.Task] = []
        self._gen = 0  # provider connection generation
        self._reset()

    def _reset(self) -> None:
        self._turns: dict[str, Turn] = {}
        self._latest: Turn | None = None
        self._speaking = False
        self._active: Reply | None = None
        self._expect: collections.deque = collections.deque()
        self._deleting: set[str] = set()
        self._uplink: collections.deque = collections.deque()
        self._held = 0
        self._sent_bytes = 0
        self._discard_before_ms = 0
        self._seq = 0
        self._broken: set[str] = set()
        self._works_item: str | None = None
        self._works_text = ""
        self._wake = asyncio.Event()

    # PluginProcess component contract

    def bind(self, ctx: Any) -> None:
        self.ctx = ctx
        for name in ("open", "audio", "interrupt", "present"):
            ctx.peer.register_method("voice." + name, getattr(self, name))

    async def start(self, config: dict) -> None:
        self.config = dict(config or {})
        if self._connect is None:
            from websockets.asyncio.client import connect

            self._connect = connect
        await self.ctx.set_state("ready")

    async def stop(self) -> None:
        await self._close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # Host -> plugin RPC

    async def open(self, params: dict, _request: Any = None) -> dict:
        key = params.get("api_key")
        if not isinstance(key, str) or not key:
            raise ValueError("api_key required")
        await self._close()
        self._key = key
        self._gen += 1
        self._reset()
        if self._out is None:
            self._out = asyncio.Queue()
            self._spawn(self._sender())
        url = self.config.get("url") or URL
        try:
            self._ws = await self._connect(
                url,
                additional_headers={"Authorization": "Bearer " + key},
                open_timeout=12,
                close_timeout=1,
                max_size=2**23,
            )
            await self._handshake(params)
        except Exception as exc:
            await self._close()
            raise RuntimeError(
                self._safe(exc) or "voice open failed"
            ) from None
        self._loops = [
            asyncio.create_task(self._read()),
            asyncio.create_task(self._pump()),
        ]
        return {}

    async def audio(self, params: dict, _request: Any = None) -> dict:
        if self._ws is None:
            raise RuntimeError("voice not open")
        if params.get("discard"):
            self._uplink.clear()
            self._held = 0
            turn = self._latest
            if self._speaking and turn and not turn.ended:
                turn.dead = True
                self._end_input(turn)
                self._finalize(turn, "")
            # A speech_started event can still be in flight. Its timestamp
            # refers to submitted audio, not elapsed wall time.
            self._discard_before_ms = (
                self._sent_bytes + len(MUTE_SILENCE) // 2
            ) // 32
            self._uplink.append(MUTE_SILENCE)
            self._held = len(MUTE_SILENCE)
            self._wake.set()
            return {}
        seq = params.get("seq")
        try:
            pcm = base64.b64decode(params.get("pcm") or "", validate=True)
        except (binascii.Error, TypeError, ValueError):
            pcm = None
        if not isinstance(seq, int) or seq != self._seq or not pcm:
            self._seq = seq + 1 if isinstance(seq, int) else self._seq
            self._corrupt()
            return {}
        self._seq += 1
        self._held += len(pcm)
        if self._held > HOLD_LIMIT:
            self._corrupt()
            return {}
        self._uplink.append(pcm)
        self._wake.set()
        return {}

    async def interrupt(self, _params: dict, _request: Any = None) -> dict:
        self._stop_output()
        return {}

    async def present(self, params: dict, _request: Any = None) -> dict:
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text required")
        if self._ws is None or self._busy():
            return {"busy": True}
        reply = Reply("present", self._gen)
        item = _new_id()
        reply.temp.append(item)
        self._expect.append(reply)
        prompt = "这是宿主主动播报。无需核对，禁止调用函数，只逐字念出下列原文，不要增减。\n" + text.strip()
        await self._send(
            "conversation.item.create",
            item=_message(item, "user", prompt),
        )
        await self._speak()
        return {}

    async def _speak(self) -> None:
        # Only the first pass may request tools. A spoken receipt must not
        # turn into another action, even when the session advertises act.
        await self._send(
            "response.create",
            response={
                "modalities": ["text", "audio"],
                "tools": [],
                "tool_choice": "none",
            },
        )

    # Provider connection

    async def _handshake(self, params: dict) -> None:
        await self._expect_event("session.created")
        language = params.get("language")
        rules = RULES + (f"使用{language}交流。" if language else "")
        session = {
            "modalities": ["text", "audio"],
            "voice": self.config.get("voice") or VOICE,
            "input_audio_format": "pcm",
            "output_audio_format": "pcm",
            "instructions": rules,
            "turn_detection": {
                "type": "server_vad",
                "threshold": 0.5,
                "silence_duration_ms": 800,
            },
            "tools": [ACT],
        }
        await self._send("session.update", session=session)
        await self._expect_event("session.updated")
        pending = set()
        for row in list(params.get("history") or [])[-40:]:
            role, text = row.get("role"), row.get("content")
            if (
                role in {"user", "assistant"}
                and isinstance(text, str)
                and text
            ):
                item = _new_id()
                pending.add(item)
                await self._send(
                    "conversation.item.create",
                    item=_message(item, role, text),
                )
        works = params.get("works") or []
        self._works_text = _works_text(works, bool(works))
        self._works_item = _new_id()
        pending.add(self._works_item)
        await self._send(
            "conversation.item.create",
            item=_message(self._works_item, "system", self._works_text),
        )
        while pending:
            event = await self._expect_event("conversation.item.created")
            pending.discard((event.get("item") or {}).get("id"))

    async def _expect_event(self, kind: str) -> dict:
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), 12)
            event = json.loads(raw)
            if event.get("type") == "error":
                raise RuntimeError(self._error_text(event))
            if event.get("type") == kind:
                return event

    async def _send(self, kind: str, **fields: Any) -> None:
        ws = self._ws
        if ws is None:
            return
        async with self._send_lock:
            try:
                await ws.send(_event(kind, **fields))
            except Exception:  # pylint: disable=broad-except
                logger.warning("voice: provider send failed: %s", kind)
                await ws.close()
                raise ConnectionError("voice provider lost") from None

    async def _close(self) -> None:
        loops, self._loops = self._loops, []
        for task in loops:
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:  # pylint: disable=broad-except
                pass
        self._wrap_up()

    def _wrap_up(self) -> None:
        """Give every open output and input its terminal event."""
        self._stop_output(cancel=False)
        if self._active is not None:
            done = {"type": "response.done", "response": {"status": "failed"}}
            self._active.queue.put_nowait(done)
            self._active = None
        for reply in self._expect:
            reply.dropped = True
        self._expect.clear()
        for turn in list(self._turns.values()):
            self._end_input(turn)
            self._finalize(turn, "")
            self._settle(turn)
        self._speaking = False
        self._uplink.clear()
        self._held = 0

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    await self._on(json.loads(raw))
                except (TypeError, ValueError, AttributeError):
                    logger.warning("voice: malformed provider event")
        except asyncio.CancelledError:
            raise
        except Exception:  # pylint: disable=broad-except
            pass
        self._ws = None
        self._emit("error", message="实时语音连接已断开")
        self._wrap_up()

    async def _pump(self) -> None:
        """Send uplink audio in order; hold it while deletes are pending."""
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._uplink and not self._deleting:
                pcm = self._uplink.popleft()
                self._held -= len(pcm)
                self._sent_bytes += len(pcm)
                await self._send(
                    "input_audio_buffer.append",
                    audio=base64.b64encode(pcm).decode(),
                )

    # Provider events. Never await the host here.

    async def _on(self, event: dict) -> None:
        kind = event.get("type", "")
        if kind == "input_audio_buffer.speech_started":
            await self._speech_started(
                event.get("item_id") or _new_id(), event.get("audio_start_ms")
            )
        elif kind == "input_audio_buffer.speech_stopped":
            self._speaking = False
            turn = self._turns.get(event.get("item_id")) or self._latest
            if turn is not None:
                self._end_input(turn)
                self._later(SILENT_TURN, self._expire, turn)
        elif kind == "input_audio_buffer.committed":
            turn = self._turns.get(event.get("item_id")) or self._latest
            if turn is not None:
                turn.committed = True
        elif kind.endswith("input_audio_transcription.completed"):
            turn = self._turns.get(event.get("item_id"))
            if turn is not None:
                self._finalize(turn, event.get("transcript") or "")
                self._later(2.0, self._expire, turn)
        elif kind.endswith("input_audio_transcription.failed"):
            turn = self._turns.get(event.get("item_id"))
            if turn is not None:
                self._finalize(turn, "")
                self._later(2.0, self._expire, turn)
        elif kind == "response.created":
            await self._response_created()
        elif kind.startswith("response."):
            reply = self._active
            if reply is not None:
                reply.queue.put_nowait(event)
                if kind == "response.done":
                    self._active = None
        elif kind == "conversation.item.deleted":
            self._deleting.discard(event.get("item_id"))
            self._wake.set()
        elif kind == "error":
            self._emit("error", message=self._error_text(event))

    async def _speech_started(
        self, turn_id: str, start_ms: int | None
    ) -> None:
        self._stop_output()
        turn = Turn(turn_id, self._gen)
        self._turns[turn_id] = turn
        self._latest = turn
        self._speaking = True
        turn.items.append(turn_id)
        if start_ms is not None and start_ms < self._discard_before_ms:
            turn.dead = True
            turn.final.set_result("")
            return
        if self._deleting:
            self._corrupt()
            return
        future = self._emit("input.start", want=True, turn=turn_id)
        self._spawn(self._resolve_mode(turn, future))

    async def _response_created(self) -> None:
        if self._expect:
            reply = self._expect.popleft()
        else:
            turn = self._latest
            if turn is not None and turn.reply is None and not turn.settled:
                reply = Reply("turn", self._gen, turn)
                turn.reply = reply
                reply.dropped = turn.dead
            else:
                reply = Reply("turn", self._gen)
                reply.dropped = True  # late or unsolicited
        self._active = reply
        if reply.dropped:
            await self._send("response.cancel")
        self._spawn(self._drive(reply))

    # Turn handling

    async def _resolve_mode(self, turn: Turn, future: asyncio.Future) -> None:
        try:
            result = await future
        except Exception:  # pylint: disable=broad-except
            result = {"controlled": True}
        result = result if isinstance(result, dict) else {}
        if turn.gen != self._gen:
            return
        works = result.get("works")
        controlled = bool(result.get("controlled") or works)
        if not turn.mode.done():
            turn.mode.set_result(controlled)
        if isinstance(works, list):
            await self._set_works(works, controlled)

    async def _set_works(self, works: list, controlled: bool) -> None:
        text = _works_text(works, controlled)
        if text == self._works_text or self._ws is None:
            return
        old, self._works_item = self._works_item, _new_id()
        self._works_text = text
        await self._send(
            "conversation.item.create",
            item=_message(self._works_item, "system", text),
        )
        if old:
            await self._send("conversation.item.delete", item_id=old)

    async def _drive(self, reply: Reply) -> None:
        """Forward or hold one response, then settle its turn."""
        turn = reply.turn
        held = reply.kind == "turn"
        if held and turn is not None and not reply.dropped:
            try:
                held = await asyncio.wait_for(
                    asyncio.shield(turn.mode),
                    MODE_WAIT,
                )
            except asyncio.TimeoutError:
                held = True
        calls, status = [], "failed"
        while True:
            event = await reply.queue.get()
            kind = event.get("type")
            if kind == "response.output_item.added":
                item = event.get("item") or {}
                if item.get("id"):
                    reply.items.append(item["id"])
                if (
                    item.get("type") == "function_call"
                    and reply.kind == "turn"
                ):
                    held = True
                    self._end_output(reply, interrupted=True)
            elif kind == "response.audio.delta":
                if not (held or reply.dropped):
                    self._forward(reply, event.get("delta") or "")
            elif kind == "response.audio_transcript.delta":
                reply.text += event.get("delta") or ""
            elif kind == "response.audio_transcript.done":
                reply.text = event.get("transcript") or reply.text
            elif kind == "response.function_call_arguments.done":
                calls.append((event.get("name"), event.get("arguments")))
                reply.call_ids.append(event.get("call_id"))
                if reply.kind == "turn":
                    held = True
                    self._end_output(reply, interrupted=True)
            elif kind == "response.done":
                status = (event.get("response") or {}).get("status")
                break
        if (
            reply.kind == "turn"
            and not held
            and turn
            and not reply.dropped
            and not turn.final.done()
        ):
            # Native audio has already streamed. Only its final caption waits
            # for late ASR, so the saved answer follows the right user text.
            try:
                await asyncio.wait_for(asyncio.shield(turn.final), FINAL_WAIT)
            except asyncio.TimeoutError:
                self._finalize(turn, "")
        if reply.gen != self._gen:
            return
        if reply.kind != "turn" and not reply.out and not reply.dropped:
            self._emit("output.empty", turn=turn.id if turn else "")
        self._end_output(reply, interrupted=status != "completed")
        if reply.kind == "turn":
            await self._finish_turn(reply, held, calls, status)
        else:
            await self._finish_spoken(reply)

    async def _finish_turn(self, reply, held, calls, status) -> None:
        turn = reply.turn
        if turn is None:
            await self._delete(reply.items)
            return
        turn.items += reply.items
        if turn.dead or reply.dropped:
            if turn.dead:
                await self._delete(
                    turn.items if turn.committed else reply.items
                )
            self._settle(turn)
            return
        if not held:
            self._settle(turn)  # plain chat stays in the model context
            return
        actions = _actions(calls) if calls else None
        if not calls and reply.text.strip():
            actions = [{"op": "reply", "text": reply.text.strip()}]
        try:
            text = await asyncio.wait_for(
                asyncio.shield(turn.final), FINAL_WAIT
            )
        except asyncio.TimeoutError:
            self._finalize(turn, "")
            text = ""
        if turn.gen != self._gen:
            return
        if status != "completed" or not actions or not text.strip():
            if text.strip():
                self._emit("error", message="这句话没有得到有效处理，请再说一遍")
            await self._delete(turn.items)
            self._settle(turn)
            return
        future = self._emit("intent", want=True, turn=turn.id, actions=actions)
        try:
            result = await future
        except Exception:  # pylint: disable=broad-except
            result = None
        result = result if isinstance(result, dict) else {}
        if turn.gen != self._gen:
            return  # the call was reopened; its socket is gone
        if isinstance(result.get("works"), list):
            await self._set_works(result["works"], bool(result["works"]))
        say = result.get("text") if isinstance(result.get("text"), str) else ""
        speak = bool(result.get("speak")) and bool(say.strip())
        stale = turn is not self._latest or self._ws is None
        if speak and not stale and self._active is None and not self._expect:
            follow = Reply("speak", self._gen, turn)
            follow.keep = result.get("keep", False)
            for call_id in reply.call_ids:
                item = _new_id()
                turn.items.append(item)
                await self._send(
                    "conversation.item.create",
                    item={
                        "id": item,
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": "请逐字只说这句话：" + say.strip(),
                    },
                )
            if not reply.call_ids:
                item = _new_id()
                follow.temp.append(item)
                await self._send(
                    "conversation.item.create",
                    item=_message(item, "user", "禁止调用函数，直接逐字说：" + say.strip()),
                )
            self._expect.append(follow)
            await self._speak()
        else:
            await self._delete(turn.items)
        self._settle(turn)

    async def _finish_spoken(self, reply: Reply) -> None:
        drop = reply.temp + reply.items
        turn = reply.turn
        if turn is not None:
            keep = {turn.id} if reply.keep else set()
            drop += [i for i in turn.items if i not in keep]
            if reply.keep and not reply.dropped:
                drop = [i for i in drop if i not in reply.items]
        await self._delete(drop)

    # Output

    def _forward(self, reply: Reply, delta: str) -> None:
        if reply.out is None:
            turn = (
                reply.turn.id if reply.turn and reply.kind != "present" else ""
            )
            reply.out = {"id": uuid.uuid4().hex, "seq": 0}
            self._emit("output.start", id=reply.out["id"], turn=turn)
        out = reply.out
        # A burst may arrive much faster than playback. Bound encoded audio
        # independently of control events and abort a damaged response.
        if (
            out["id"] in self._broken
            or self._queued_audio + len(delta) > 4000000
        ):
            self._end_output(reply, interrupted=True)
            reply.dropped = True
            self._spawn(self._send("response.cancel"))
            return
        self._queued_audio += len(delta)
        self._emit("output.audio", id=out["id"], pcm=delta, seq=out["seq"])
        out["seq"] += 1

    def _end_output(self, reply: Reply, interrupted: bool) -> None:
        out, reply.out = reply.out, None
        if out is not None:
            self._broken.discard(out["id"])
            self._emit(
                "output.end",
                id=out["id"],
                text=reply.text,
                interrupted=interrupted,
            )

    def _stop_output(self, cancel: bool = True) -> None:
        """Barge-in or manual stop: end the audible output now."""
        for reply in self._expect:
            reply.dropped = True
        reply = self._active
        if reply is not None and not reply.dropped:
            reply.dropped = True
            self._end_output(reply, interrupted=True)
            if cancel:
                self._spawn(self._send("response.cancel"))

    # Input

    def _end_input(self, turn: Turn) -> None:
        if not turn.ended:
            turn.ended = True
            self._emit("input.end", turn=turn.id)

    def _finalize(self, turn: Turn, text: str) -> None:
        if not turn.final.done():
            turn.final.set_result(text)
            self._emit("input.final", turn=turn.id, text=text)

    def _settle(self, turn: Turn) -> None:
        turn.settled = True
        self._turns.pop(turn.id, None)

    def _expire(self, turn: Turn) -> None:
        if turn.reply is None and not turn.settled:
            self._end_input(turn)
            self._finalize(turn, "")
            self._settle(turn)

    def _corrupt(self) -> None:
        """Lost or invalid uplink audio: discard the whole current turn."""
        self._uplink.clear()
        self._held = 0
        turn = self._latest
        if turn is not None and self._speaking and not turn.settled:
            turn.dead = True
            self._speaking = False
            self._end_input(turn)
            self._finalize(turn, "")
            if turn.reply is None:
                self._settle(turn)
            elif turn.reply is self._active:
                self._stop_output()
        self._spawn(self._send("input_audio_buffer.clear"))
        self._emit("error", message="语音输入不完整，本句已作废，请再说一遍")

    def _busy(self) -> bool:
        return bool(
            self._speaking
            or self._active
            or self._expect
            or self._deleting
            or self._uplink
            or self._turns,
        )

    # Model-context cleanup

    async def _delete(self, items: list) -> None:
        items = [i for i in dict.fromkeys(items) if i]
        if not items or self._ws is None:
            return
        self._deleting.update(items)
        self._later(DELETE_WAIT, self._release, items)
        for item in items:
            await self._send("conversation.item.delete", item_id=item)

    def _release(self, items: list) -> None:
        if self._deleting.intersection(items):
            # Replaying audio into uncleared provider context risks applying
            # a partial command or speaking an obsolete result.
            self._corrupt()
            self._spawn(self._close())

    # Host events

    def _emit(self, kind: str, want: bool = False, **fields: Any):
        future = asyncio.get_running_loop().create_future() if want else None
        if self._out is not None:
            self._out.put_nowait(({"type": kind, **fields}, future))
        elif future is not None:
            future.set_exception(RuntimeError("voice not open"))
        return future

    async def _sender(self) -> None:
        window = asyncio.Semaphore(WINDOW)
        while True:
            event, future = await self._out.get()
            await window.acquire()
            self._spawn(self._deliver(event, future, window))

    async def _deliver(self, event, future, window) -> None:
        try:
            result = await self.ctx.peer.call("host.event", event)
            if future is not None and not future.done():
                future.set_result(result)
        except Exception as exc:  # pylint: disable=broad-except
            if event["type"] == "output.audio":
                self._broken.add(event["id"])
            if future is not None and not future.done():
                future.set_exception(exc)
            logger.warning("voice: host.event %s failed", event["type"])
        finally:
            if event["type"] == "output.audio":
                self._queued_audio -= len(event["pcm"])
            window.release()

    # Helpers

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _later(self, delay: float, func, *args) -> None:
        asyncio.get_running_loop().call_later(delay, func, *args)

    def _error_text(self, event: dict) -> str:
        error = event.get("error") or {}
        text = error.get("message") or error.get("code") or "实时语音服务出错"
        return self._safe(text)

    def _safe(self, value: Any) -> str:
        text = str(value or "")
        if self._key:
            text = text.replace(self._key, "***")
        text = re.sub(r"(sk-|Bearer\s+)[^\s\"']+", r"\1***", text)
        return text[:200]
