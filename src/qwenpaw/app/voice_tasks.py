# -*- coding: utf-8 -*-
"""Confirmed Console work outlives the voice socket that submitted it."""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from agentscope.message import ToolResultState

from ..agents.context.scroll.continuation_summary import contains_secret
from ..agents.tools.agent_management import extract_agent_text_content
from ..services.project_directory import session_project_dirs_raw_from_meta
from ..utils.io_utils import run_sync_io
from .approvals import get_approval_service
from .chats.models import session_storage_identity

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Conversation:
    agent_id: str
    chat_id: str
    session_id: str
    user_id: str
    generation: int

    @property
    def identity(self):
        return dict(
            session_id=self.session_id, user_id=self.user_id, channel="console"
        )

    async def append(self, workspace, key, user="", assistant=""):
        return await run_sync_io(
            workspace.transcript_store.append_external_turn,
            **self.identity,
            context_generation=self.generation,
            turn_id=key,
            user_text=user,
            assistant_text=assistant,
        )


@dataclass
class Work:
    id: int
    title: str
    session: str = field(default_factory=lambda: "sub-" + uuid.uuid4().hex)
    status: str = "accepted"
    result: str = ""
    run: Any = None
    amendments: dict[str, str] = field(default_factory=dict)

    def view(self):
        return dict(
            id=self.id,
            title=self.title,
            status=self.status,
            result=self.result,
        )

    def summary(self, zh, *, spoken=False):
        state = (
            {
                "accepted": "已受理",
                "running": "执行中",
                "waiting": "等待审批",
                "cancel_requested": "已请求取消",
                "cancelled": "已取消",
                "completed": "已回复",
                "failed": "运行失败",
                "unknown": "结果待核实",
            }[self.status]
            if zh
            else self.status.replace("_", " ")
        )
        number = "零一二三四五六七八九十"[self.id] if self.id <= 10 else str(self.id)
        label = f"第{number}项" if zh else f"Task {self.id} "
        separator = "，" if zh else ", "
        result = self.result
        if spoken:
            if contains_secret(result):
                result = "请查看文字" if zh else "See the text in chat"
            elif len(result) > 100:
                result = "详情见聊天" if zh else "Details are in the chat"
        return f"{label}{state}" + (separator + result if result else "")


def _verified_tools(result, entries):
    """Policy denials can produce tool messages without invoking a tool."""
    successful = set()
    for entry in entries:
        if (
            entry.status != "completed"
            or entry.end_state != "success"
            or entry.final_response.state != ToolResultState.SUCCESS
        ):
            return False
        successful.add(entry.ctx.tool_call_id)
    for msg in result.get("output") or ():
        if msg.get("role") == "tool" or msg.get("type", "").endswith("_call"):
            ids = {
                (part.get("data") or {}).get("call_id")
                for part in msg.get("content", ())
                if isinstance(part, dict)
            }
            if not ids or not ids <= successful:
                return False
    return True


class VoiceTasks:
    """An ordered roster per chat generation, independent of the socket."""

    def __init__(self, state, chat: Conversation, zh: bool):
        self.state = state
        self.chat = chat
        self.zh = zh
        self.items: dict[int, Work] = {}
        self.pending: set[int] = set()
        self.changed = asyncio.Event()
        self.jobs = set()
        self.notices = []
        self.connected = None

    def views(self):
        return [w.view() for w in self.items.values()]

    def roster(self):
        return [
            dict(
                id=w.id,
                title="" if contains_secret(w.title) else w.title[:120],
                status=w.status,
            )
            for w in self.items.values()
        ]

    def notice(self, text):
        if not self.connected:
            return
        self.notices.append(text)
        self.changed.set()

    def submit(self, ws, parent, actions, command):
        # Called once after consuming a live, single-use preview. Allocate in
        # the user's order before starting any asynchronous work.
        for i, action in enumerate(actions):
            if action["op"] == "start":
                work = Work(len(self.items) + 1, action["text"])
                self.items[work.id] = work
                coro = self._run(ws, parent, work)
            else:
                work = self.items[action["target"]]
                coro = self._change(ws, work, action, f"{command}-{i}")
            job = asyncio.create_task(coro)
            self.jobs.add(job)
            job.add_done_callback(self.jobs.discard)
        self.changed.set()

    async def _change(self, ws, work, action, command):
        bg = work.run
        tracker = ws.task_tracker
        try:
            if not bg or bg.producer is None or bg.producer.done():
                raise ValueError("inactive")
            async with tracker.prevent_new_runs([bg.chat_id]):
                if (await tracker.snapshot_active_tasks()).get(
                    bg.chat_id
                ) is not bg.producer:
                    raise ValueError("replaced")
                if action["op"] == "cancel":
                    work.status = "cancel_requested"
                    self.changed.set()
                    coordinator = self.state.app_services.tool_coordinator
                    await coordinator.cancel_running_for_session(
                        work.session,
                        agent_id=self.chat.agent_id,
                    )
                    await tracker.request_stop(
                        bg.chat_id, expected_task=bg.producer
                    )
                    return
                key = session_storage_identity(
                    session_id=work.session,
                    user_id=self.chat.user_id,
                    channel="console",
                )
                control = ws.steer_runs.get(key)
                if not control or bg.producer.done():
                    raise ValueError("cannot steer")
                receipt = await control.accept(
                    command, [{"type": "text", "text": action["text"]}]
                )
                if receipt["status"] != "accepted":
                    raise ValueError("not accepted")
                work.amendments[command] = action["text"]
                self.notice(
                    f"第{work.id}项已收到修改请求，等待应用。"
                    if self.zh
                    else f"Task {work.id} change pending."
                )
        except Exception:
            self.notice(
                f"无法更改第{work.id}项，请核对当前状态。"
                if self.zh
                else f"Could not change task {work.id}. Check its status."
            )

    async def _check_amendments(self, ws, work):
        receipts = await run_sync_io(
            ws.transcript_store.list_steers,
            session_id=work.session,
            user_id=self.chat.user_id,
            channel="console",
        )
        for receipt in receipts:
            command = receipt["client_message_id"]
            if command in work.amendments and receipt["status"] == "applied":
                work.title = work.amendments.pop(command)
        if work.amendments:
            self.notice(
                f"第{work.id}项有修改未确认生效。"
                if self.zh
                else f"Task {work.id} has unconfirmed changes."
            )
        work.amendments.clear()

    async def _run(self, ws, parent, work):
        from .routers.console import submit_console_task

        rc = {
            "_spawn_subagent": True,
            "parent_session_id": parent.session_id,
            "root_session_id": parent.session_id,
            "root_agent_id": ws.agent_id,
            "stop_session_id": work.session,
            "approval_level": "STRICT",
            "channel": "console",
            "user_id": parent.user_id,
        }
        dirs = session_project_dirs_raw_from_meta(parent.meta)
        if dirs:
            rc["inherited_project_dirs"] = dirs
        model = getattr(ws.config, "subagent_model", None)
        if model is not None:
            rc["model_slot_override"] = model.model_dump()
        payload = {
            "session_id": work.session,
            "user_id": parent.user_id,
            "channel": "console",
            "request_context": rc,
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "text", "text": work.title}],
                }
            ],
        }
        try:
            coordinator = self.state.app_services.tool_coordinator
            with coordinator.observe_scope(work.session) as tools:
                bg, _ = await submit_console_task(ws, payload)
                work.run = bg
                work.status = "running"
                self.changed.set()
                approvals = get_approval_service()
                while not bg.asyncio_task.done():
                    await asyncio.wait([bg.asyncio_task], timeout=0.5)
                    if (
                        not bg.asyncio_task.done()
                        and work.status != "cancel_requested"
                    ):
                        waiting = await approvals.list_pending_by_session(
                            work.session
                        )
                        status = "waiting" if waiting else "running"
                        if status != work.status:
                            work.status = status
                            self.changed.set()
                if work.amendments:
                    await self._check_amendments(ws, work)
                result = bg.result or {}
                if any(e.status != "completed" for e in tools):
                    work.status = "unknown"
                    work.result = ""
                elif (
                    work.status == "cancel_requested"
                    and (result.get("error") or {}).get("message")
                    == "Task cancelled"
                ):
                    work.status = "cancelled"
                elif result.get("status") != "completed":
                    work.status = "failed"
                elif _verified_tools(result, tools):
                    work.result = extract_agent_text_content(result)[:4000]
                    work.status = "completed" if work.result else "unknown"
                else:
                    work.status = "unknown"
        except Exception:
            work.status = "unknown"
            logger.warning("Could not verify voice work %s", work.id)
        finally:
            work.run = None
        try:
            current = self.state.multi_agent_manager.get_loaded_agent(
                self.chat.agent_id
            )
            if current and await current.chat_manager.get_chat(
                self.chat.chat_id
            ):
                await self.chat.append(
                    current, work.session, assistant=work.summary(self.zh)
                )
                if self.connected:
                    self.pending.add(work.id)
        except Exception:
            self.notice(
                "结果未写入聊天。" if self.zh else "Could not save the result to chat."
            )
        self.changed.set()
