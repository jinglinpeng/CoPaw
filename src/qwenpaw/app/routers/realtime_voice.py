# -*- coding: utf-8 -*-
"""Short-lived Console grants and one isolated realtime worker per call."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from fastapi import (
    APIRouter,
    HTTPException,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel

from ...plugins.execution import PluginLaunchSpec, PluginProcess
from ...plugins.execution.bootstrap import _hash_code_root
from ...plugins.voice import VOICE
from ...utils.io_utils import run_sync_io
from ..agent_context import get_agent_for_request
from ..auth import AuthMiddleware, owns_default_console_chat, verify_token
from ..chats.resolver import is_app_owned_chat
from ..realtime_voice import VoiceCall, history_text
from ..voice_tasks import Conversation, VoiceTasks

router = APIRouter(prefix="/realtime-voice", tags=["console"])
logger = logging.getLogger(__name__)
PLUGIN = "voice-chat"


class StartCall(BaseModel):
    chat_id: str


def _extension(state):
    registry = getattr(state, "plugin_registry", None)
    if registry:
        for ref in registry.get_extensions(VOICE, plugin_id=PLUGIN):
            if ref.id == "dashscope":
                return ref
    return None


def _key(state):
    provider = state.provider_manager.get_provider("dashscope")
    if not provider or not getattr(provider, "enabled", True):
        return ""
    return provider.api_key or ""


def _owns(chat, username):
    return (
        chat
        and chat.channel == "console"
        and chat.source == "chat"
        and not chat.archived
        and not is_app_owned_chat(chat)
        and (
            chat.user_id == username
            or (
                chat.user_id == "default"
                and (not username or owns_default_console_chat(username))
            )
        )
    )


@dataclass
class Grant:
    username: str
    workspace: Any
    ref: Any
    chat: Conversation
    login: str = field(repr=False)
    token: str = field(
        default_factory=lambda: secrets.token_urlsafe(32), repr=False
    )
    expires: float = field(default_factory=lambda: time.monotonic() + 30)
    connection: asyncio.Task | None = None

    async def check(self, state):
        ws = state.multi_agent_manager.get_loaded_agent(self.chat.agent_id)
        if ws is not self.workspace or (
            self.username and verify_token(self.login) != self.username
        ):
            raise PermissionError
        parent = await ws.chat_manager.get_chat(self.chat.chat_id)
        if not _owns(parent, self.username) or (
            parent.session_id,
            parent.user_id,
        ) != (self.chat.session_id, self.chat.user_id):
            raise PermissionError
        generation = await run_sync_io(
            ws.transcript_store.context_generation, **self.chat.identity
        )
        if (
            generation != self.chat.generation
            or not self.connection
            or self.connection.cancelling()
        ):
            raise PermissionError
        self.ref.spec  # Check revocation after the asynchronous reads.
        return ws, parent


def _grants(state):
    if not hasattr(state, "voice_grants"):
        state.voice_grants = {}
        state.voice_tasks = {}
    return state.voice_grants


def _revoke(grants, key):
    grant = grants.pop(key, None)
    if grant and grant.connection:
        grant.connection.cancel()
        grant.connection = None


@router.get("/capabilities")
async def capabilities(request: Request):
    state = request.app.state
    enabled = _extension(state) is not None
    if enabled:
        ws = await get_agent_for_request(request)
        enabled = ws.config.backend == "qwenpaw"
    return {"enabled": enabled, "configured": enabled and bool(_key(state))}


@router.post("/sessions")
async def create(body: StartCall, request: Request):
    state = request.app.state
    ws = await get_agent_for_request(request)
    ref = _extension(state)
    if ws.config.backend != "qwenpaw" or not ref or not _key(state):
        raise HTTPException(409, "Voice Chat or DashScope is unavailable")
    username = getattr(request.state, "user", "")
    parent = await ws.chat_manager.get_chat(body.chat_id)
    if not _owns(parent, username):
        raise HTTPException(404, "Chat not found")
    await ref.admit()
    await ref.activate()
    identity = dict(
        session_id=parent.session_id, user_id=parent.user_id, channel="console"
    )
    await ws.session.ensure_legacy_migrated(**identity)
    generation = await run_sync_io(
        ws.transcript_store.context_generation, **identity
    )
    chat = Conversation(
        ws.agent_id, parent.id, parent.session_id, parent.user_id, generation
    )
    grant = Grant(
        username,
        ws,
        ref,
        chat,
        AuthMiddleware._extract_token(request) if username else "",
    )
    grants = _grants(state)
    for roster_key, roster in list(state.voice_tasks.items()):
        old = roster.chat
        if (
            old.agent_id == chat.agent_id
            and old.chat_id == chat.chat_id
            and old != chat
            and not roster.jobs
        ):
            state.voice_tasks.pop(roster_key)
    for key, previous in list(grants.items()):
        if previous.username == username or (
            not previous.connection and previous.expires < time.monotonic()
        ):
            _revoke(grants, key)
    key = uuid.uuid4().hex
    grants[key] = grant
    asyncio.get_running_loop().call_later(30, _expire, grants, key)
    return dict(session_id=key, token=grant.token)


def _expire(grants, key):
    if key in grants and not grants[key].connection:
        _revoke(grants, key)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete(session_id: str, request: Request):
    grants = _grants(request.app.state)
    grant = grants.get(session_id)
    if grant and grant.username == getattr(request.state, "user", ""):
        _revoke(grants, session_id)


def _launch(loader, key):
    plugin = loader.get_loaded_plugin(PLUGIN)
    if not plugin or not plugin.enabled:
        raise PermissionError
    env = loader._dependency_environment()
    root = plugin.source_path
    return PluginLaunchSpec(
        python_executable=env.python_executable,
        support_root=env.support_root,
        code_root=root,
        dependency_paths=env.dependency_paths,
        source_revision=_hash_code_root(root),
        plugin_id=PLUGIN,
        instance_id=key,
        generation=1,
        entrypoint="worker:Worker",
        config={},
        startup_timeout=15,
    )


async def _listen(call, audio):
    seq = 0
    while True:
        frame = await call.socket.receive()
        if frame["type"] == "websocket.disconnect":
            return
        raw = frame.get("bytes")
        if raw is not None:
            if (
                not 4 < len(raw) <= 644
                or len(raw) % 2
                or int.from_bytes(raw[:4], "big") != seq
            ):
                raise ValueError("invalid voice input")
            audio.put_nowait(
                {"pcm": base64.b64encode(raw[4:]).decode(), "seq": seq}
            )
            seq += 1
        else:
            msg = json.loads(frame["text"])
            if msg["type"] == "stop":
                return
            if msg["type"] == "input.discard":
                # Keep the mute boundary between the old and new PCM frames.
                audio.put_nowait({"discard": True})
                continue
            await call.control(msg)


async def _upload(call, audio):
    while True:
        await call.worker.call("voice.audio", await audio.get(), timeout=2)


async def _monitor(call):
    next_check = 0
    while True:
        if time.monotonic() > next_check:
            await call.validate()
            if call.worker.health_snapshot()["state"] != "ready":
                raise ConnectionError
            next_check = time.monotonic() + 1
        await call.refresh()
        await asyncio.sleep(0.25)


async def _serve(socket, key, grant):
    state = socket.app.state
    process = PluginProcess()
    chat = grant.chat
    roster_key = (grant.username, chat)
    zh = str(getattr(grant.workspace.config, "language", "zh")).startswith(
        "zh"
    )
    tasks = state.voice_tasks.setdefault(
        roster_key, VoiceTasks(state, chat, zh)
    )
    tasks.connected = key
    call = VoiceCall(socket, process, tasks, lambda: grant.check(state))
    process.register_method("host.event", call.event)
    jobs = []
    try:
        ws, _ = await call.validate()
        spec = await run_sync_io(_launch, state.plugin_loader, key)
        await process.start(spec)
        async with asyncio.timeout(15):
            while process.health_snapshot()["component_state"] != "ready":
                if process.health_snapshot()["state"] == "failed":
                    raise ConnectionError
                await asyncio.sleep(0.02)
        snapshot = await ws.session.get_session_state_dict(**chat.identity)
        await call.validate()
        await process.call(
            "voice.open",
            {
                "api_key": _key(state),
                "history": history_text(snapshot),
                "works": tasks.roster(),
                "language": "zh" if zh else "en",
            },
            timeout=20,
        )
        await call.validate()
        await call.send("ready", works=tasks.views())
        audio = asyncio.Queue(maxsize=50)
        jobs = [
            asyncio.create_task(coro)
            for coro in (
                _listen(call, audio),
                _upload(call, audio),
                _monitor(call),
            )
        ]
        done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
        for job in done:
            job.result()
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        if tasks.connected == key:
            tasks.connected = None
            tasks.pending.clear()
            tasks.notices.clear()
            if not tasks.items:
                state.voice_tasks.pop(roster_key, None)
        await process.stop()


@router.websocket("/sessions/{session_id}/stream")
async def stream(socket: WebSocket, session_id: str):
    await socket.accept()
    grants = _grants(socket.app.state)
    code = 1008
    try:
        auth = await asyncio.wait_for(socket.receive_json(), 5)
        grant = grants.get(session_id)
        if not (
            grant
            and not grant.connection
            and grant.expires > time.monotonic()
            and auth.get("type") == "auth"
            and secrets.compare_digest(grant.token, auth.get("token", ""))
        ):
            return
        grant.connection = asyncio.current_task()
        grant.token = ""
        code = 1000
        with grant.ref.invocation():
            await _serve(socket, session_id, grant)
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception as exc:
        code = 1011
        logger.warning("Voice connection closed (%s)", type(exc).__name__)
    finally:
        current = grants.get(session_id)
        if current and current.connection is asyncio.current_task():
            grants.pop(session_id)
        try:
            await socket.close(code=code)
        except (RuntimeError, OSError, WebSocketDisconnect):
            pass
