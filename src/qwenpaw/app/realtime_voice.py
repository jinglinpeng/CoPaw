# -*- coding: utf-8 -*-
"""Translate one isolated worker's ordered events to a Console call."""

from __future__ import annotations

import asyncio
import base64
import re
import time
import uuid
from dataclasses import dataclass, field

from ..agents.context.scroll.continuation_summary import (
    ContinuationSummary,
    contains_secret,
)


def history_text(snapshot):
    """Send recent dialogue text without tool calls or file attachments."""
    agent = (snapshot or {}).get("agent") or {}
    scroll = agent.get("scroll") or {}
    context = (agent.get("state") or {}).get("context") or []
    prefix = []
    budget = 8000
    summary = scroll.get("continuation_summary")
    if summary and not scroll.get("summary_update_failed"):
        parsed = ContinuationSummary.from_dict(summary)
        if parsed:
            text = parsed.render()[:1600]
            prefix.append(dict(role="assistant", content=text))
            budget -= len(text)
    result = []
    for group in reversed(context):
        for msg in reversed(group if isinstance(group, list) else [group]):
            if not isinstance(msg, dict) or msg.get("role") not in (
                "assistant",
                "user",
            ):
                continue
            # Scroll inserts an internal eviction index as a synthetic user
            # message. Only its validated summary belongs in voice history.
            if msg.get("name") == "memory" or msg.get("id") in scroll.get(
                "synthetic_ids",
                (),
            ):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                content = "\n".join(
                    block["text"]
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                )
            if (
                isinstance(content, str)
                and content.strip()
                and not contains_secret(content)
            ):
                text = content.strip()[: min(budget, 1600)]
                result.append(dict(role=msg["role"], content=text))
                budget -= len(text)
                if not budget or len(result) == 20:
                    return prefix + result[::-1]
    return prefix + result[::-1]


@dataclass
class Speech:
    expected: str = ""
    targets: tuple = ()
    proactive: bool = False
    id: str = ""
    seq: int = 0
    buffered: bytearray = field(default_factory=bytearray)
    deadline: float = field(default_factory=lambda: time.monotonic() + 20)


def _words(text):
    # Keep punctuation inside numbers. In particular, 1.5 must not match 15.
    return re.sub(r"\s+", "", text).replace("，", ",").rstrip("。！？.!?")


_NUMBERS = "零一二三四五六七八九十"
_ORDINALS = (
    "first second third fourth fifth sixth seventh eighth ninth tenth"
).split()
_WORK_REF = re.compile(
    r"第\s*([一二三四五六七八九十]|\d+)\s*(?:项|个|件|份|号|条|任务|呢|[？?]|$)"
    r"|(?:任务|工作|\btask\b|\bjob\b|#)\s*#?(\d+)"
    rf"|\bthe\s+({'|'.join(_ORDINALS)})\b"
    r"(?=\s+(?:one|job|task)\b|[?.!,]|$)",
    re.I,
)
_FACT = re.compile(
    r"任务|工作进度|进度|代号|结果|审批|已(?:经)?(?:完成|取消|开始|提交|停止)|做完|执行中|运行中"
    r"|\b(?:tasks?|jobs?|progress|status|results?|code ?name|completed"
    r"|cancelled|canceled|approval)\b",
    re.I,
)
_AMEND = re.compile(
    r"修改|调整|改为|改成|换成|替换|变更|补充|追加|"
    r"\b(?:amend|change|update|replace|instead|modify|revise|focus)\b",
    re.I,
)


def _work_refs(text):
    """Read explicit references independently of the model's choice of tool."""
    refs = []
    for zh, number, word in _WORK_REF.findall(text):
        if word:
            refs.append(_ORDINALS.index(word.lower()) + 1)
        elif zh and not zh.isdigit():
            refs.append(_NUMBERS.index(zh))
        else:
            refs.append(int(zh or number))
    return refs


class VoiceCall:
    def __init__(self, socket, process, tasks, validate):
        self.socket = socket
        self.worker = process
        self.tasks = tasks
        self.validate = validate
        self.order = asyncio.Lock()
        self.input_seq = 0
        self.turn = None
        self.final = ""
        self.speaking = False
        self.speech = None
        self.proposal = None
        self.focus = None
        self.announced = None
        self.dismissed = set()
        self.retried = set()
        self.prefix = uuid.uuid4().hex

    async def send(self, kind, **fields):
        await self.socket.send_json({"type": kind, **fields})

    async def save(self, key, user="", assistant=""):
        ws, _ = await self.validate()
        await self.tasks.chat.append(
            ws, f"{self.prefix}-{key}", user=user, assistant=assistant
        )
        await self.send("history.changed")

    async def event(self, data, _request=None):
        # RPC dispatch is concurrent. Keep frames and control events in order.
        async with self.order:
            return await self._handle(data)

    async def _handle(self, data):
        kind = data["type"]
        turn = data.get("turn")
        if kind == "input.start":
            self.turn, self.final = turn, ""
            self.input_seq += 1
            self.speaking = True
            self.proposal = self.speech = None
            await self.send(kind, input_seq=self.input_seq)
            return dict(
                works=self.tasks.roster(), controlled=bool(self.tasks.items)
            )
        if kind == "input.end" and turn == self.turn:
            self.speaking = False
            await self.send(kind)
        elif kind == "input.final" and data["text"].strip():
            text = data["text"].strip()
            if turn == self.turn:
                self.final = text
            await self.send(kind, text=text)
            await self.save(turn, user=text)
        elif kind == "intent":
            response = ""
            if turn == self.turn and not self.speaking and self.final:
                try:
                    response = await self.intent(data["actions"])
                except (KeyError, TypeError, ValueError):
                    await self.send(
                        "notice",
                        message="请明确工作编号和操作。"
                        if self.tasks.zh
                        else "Please specify the task and action.",
                    )
            return dict(
                works=self.tasks.roster(),
                text=response,
                speak=bool(response),
                keep=bool(
                    response and self.speech and not self.speech.targets
                ),
            )
        elif kind == "output.empty":
            speech = self.speech
            if speech and (
                speech.proactive if not turn else turn == self.turn
            ):
                self.speech = None
                # Nothing was played. Let refresh retry an announcement once
                # with current facts when the user and the worker are idle.
                if speech.proactive and not self.retried.intersection(
                    speech.targets
                ):
                    self.retried.update(speech.targets)
                else:
                    self.dismissed.update(speech.targets)
                    await self.send("notice", message=speech.expected)
        elif kind.startswith("output."):
            await self.output(kind, data)
        elif kind == "error":
            if self.speech:
                self.dismissed.update(self.speech.targets)
            self.proposal = self.speech = None
            await self.send("proposal.closed")
            await self.send("error", message=data["message"])
        return {}

    def changes(self, actions):
        seen = set()
        for action in actions:
            op = action["op"]
            if op not in ("start", "amend", "cancel"):
                raise ValueError
            if op != "cancel":
                text = action["text"].strip()
                if not text or len(text) > 2000 or text.startswith("/"):
                    raise ValueError
            if op != "start":
                key = action["target"]
                work = self.tasks.items[key]
                if (
                    key in seen
                    or not work.run
                    or work.status not in ("running", "waiting")
                ):
                    raise ValueError
                seen.add(key)
        return actions

    async def intent(self, actions):
        if not 1 <= len(actions) <= 8:
            raise ValueError
        refs = _work_refs(self.final) if self.tasks.items else []
        if len(actions) == 1 and actions[0]["op"] == "reply":
            text = actions[0]["text"].strip()[:500]
            # A model may answer a work question as casual chat. Never use
            # that draft as the source of a task result, even after reconnect.
            if self.tasks.items and (refs or _FACT.search(self.final)):
                actions = [dict(op="query", target=k) for k in (refs or [0])]
            elif self.tasks.items and (_FACT.search(text) or _work_refs(text)):
                raise ValueError
            else:
                self.speech = Speech(expected=text)
                return text
        if all(a["op"] == "query" for a in actions):
            keys = []
            if refs and len(refs) != len(actions):
                raise ValueError
            for index, action in enumerate(actions):
                target = action.get("target")
                if refs:
                    target = refs[index]
                if not target:
                    if (
                        self.focus
                        and self.announced
                        and self.focus != self.announced
                    ):
                        raise ValueError
                    target = self.focus or self.announced
                if target not in self.tasks.items:
                    raise ValueError
                keys.append(target)
            self.focus = keys[0] if len(keys) == 1 else None
            self.announced = None
            self.speech = self.report(keys)
            return self.speech.expected
        if any(a["op"] == "amend" for a in actions) and not _AMEND.search(
            self.final
        ):
            # Reusing the requirements for another object does not authorize
            # replacing the original. Never reinterpret a compound command.
            if re.search(r"也按|也照|\balso\b|\bas well\b", self.final, re.I):
                if len(actions) != 1:
                    raise ValueError
                actions = [dict(op="start", text=actions[0]["text"])]
            elif not re.search(r"只(?:看|分析|检查|做)|重点|不用", self.final):
                raise ValueError
        await self.propose(self.final, actions)
        return ""

    async def propose(self, transcript, actions):
        actions = self.changes(actions)
        command = uuid.uuid4().hex
        self.proposal = (command, actions, time.monotonic() + 30)
        await self.send(
            "proposal",
            command_id=command,
            input_seq=self.input_seq,
            transcript=transcript,
            actions=actions,
        )

    async def control(self, msg):
        kind = msg["type"]
        if kind == "interrupt":
            if self.speech:
                self.dismissed.update(self.speech.targets)
            self.speech = None
            await self.worker.call("voice.interrupt", {}, timeout=2)
        elif kind == "cancel_work" and not self.speaking:
            try:
                await self.propose(
                    "", [dict(op="cancel", target=msg["target"])]
                )
            except (ValueError, KeyError):
                await self.send("proposal.closed")
        elif kind in ("confirm", "dismiss") and self.proposal:
            proposal = self.proposal
            command, actions, expiry = proposal
            if (
                msg.get("command_id") != command
                or msg.get("input_seq") != self.input_seq
            ):
                return
            ws, parent = await self.validate()
            if self.proposal is not proposal:
                return
            self.proposal = None
            if (
                kind == "confirm"
                and not self.speaking
                and time.monotonic() < expiry
            ):
                try:
                    self.tasks.submit(
                        ws, parent, self.changes(actions), command
                    )
                except (ValueError, KeyError):
                    await self.send(
                        "notice",
                        message="工作已变化，请重新确认。"
                        if self.tasks.zh
                        else "Task changed. Please confirm again.",
                    )
            await self.send("proposal.closed")
        elif (
            kind == "playback" and self.speech and self.speech.id == msg["id"]
        ):
            speech = self.speech
            if msg["status"] == "started":
                if speech.proactive:
                    self.announced = (
                        speech.targets[0] if len(speech.targets) == 1 else None
                    )
                self.tasks.pending.difference_update(speech.targets)
            else:
                self.dismissed.update(speech.targets)
                self.speech = None

    def report(self, keys, proactive=False):
        text = ("。" if self.tasks.zh else ". ").join(
            self.tasks.items[k]
            .summary(self.tasks.zh, spoken=True)
            .rstrip("。.")
            for k in keys
        )
        return Speech(text, tuple(keys), proactive)

    async def output(self, kind, data):
        ident = data["id"]
        speech = self.speech
        if kind == "output.start":
            if self.speaking or (data["turn"] and data["turn"] != self.turn):
                return
            if not data["turn"] and not (speech and speech.proactive):
                return
            if speech is None:
                if self.tasks.items:
                    return
                self.speech = speech = Speech()
            speech.id = ident
            if not speech.expected:
                await self.send(kind, id=ident)
            return
        if not speech or ident != speech.id:
            return
        if kind == "output.audio":
            raw = base64.b64decode(data["pcm"], validate=True)
            if not raw or len(raw) % 2 or data["seq"] != speech.seq:
                self.dismissed.update(speech.targets)
                self.speech = None
                await self.send(
                    "output.end", id=ident, text="", interrupted=True
                )
                return
            if speech.expected:
                if len(speech.buffered) + len(raw) > 2_880_000:
                    self.speech = None
                    return
                speech.buffered.extend(raw)
            else:
                await self.socket.send_bytes(
                    speech.seq.to_bytes(4, "big") + raw
                )
            speech.seq += 1
            return
        if kind != "output.end":
            return
        text = data["text"].strip()
        interrupted = data["interrupted"]
        if speech.expected:
            if interrupted:
                self.speech = None
                return
            if speech.targets:
                latest = self.report(speech.targets)
                if latest.expected != speech.expected:
                    self.speech = None
                    await self.send("notice", message=latest.expected)
                    return
            if _words(text) != _words(speech.expected) or not speech.buffered:
                self.dismissed.update(speech.targets)
                self.speech = None
                await self.send("notice", message=speech.expected)
                return
            await self.send("output.start", id=ident)
            await self.socket.send_bytes(bytes(4) + speech.buffered)
        speech.deadline = time.monotonic() + 65
        await self.send(kind, id=ident, text=text, interrupted=interrupted)
        if text and not speech.targets and not interrupted:
            await self.save(ident, assistant=text)

    async def refresh(self):
        """Coalesce completions while speaking, confirming or playing."""
        if self.tasks.changed.is_set():
            self.tasks.changed.clear()
            await self.send("works", works=self.tasks.views())
            await self.send("history.changed")
            while self.tasks.notices:
                await self.send("notice", message=self.tasks.notices.pop(0))
        if self.proposal and time.monotonic() >= self.proposal[2]:
            self.proposal = None
            await self.send("proposal.closed")
        if self.speech and time.monotonic() >= self.speech.deadline:
            self.dismissed.update(self.speech.targets)
            if self.speech.expected and not self.speech.id:
                await self.send("notice", message=self.speech.expected)
            self.speech = None
        keys = sorted(self.tasks.pending - self.dismissed)
        if keys and not (self.speaking or self.speech or self.proposal):
            self.speech = report = self.report(keys[:4], proactive=True)
            result = await self.worker.call(
                "voice.present", {"text": report.expected}, timeout=3
            )
            if result.get("busy") and self.speech is report:
                self.speech = None
