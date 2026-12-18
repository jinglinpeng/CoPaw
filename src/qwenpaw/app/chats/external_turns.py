# -*- coding: utf-8 -*-
"""Host-written turns merged into the runtime snapshot by event sequence.

The host appends a finished exchange (for example a voice answer or an
independent work result) as an ordinary transcript turn plus one
``external.turn`` event. The runtime snapshot is not rewritten at append
time, because a running chat may later commit a snapshot it read earlier.
Instead the snapshot's agent state records the last external event sequence
its context really contains. Readers append later events of the same context
generation; writers advance the mark only over events they contained.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ...runtime._state_utils import EXTERNAL_MERGE_SEQ_KEY

EXTERNAL_TURN_EVENT = "external.turn"
_TURN_PREFIX = "external:"


def transcript_turn_id(turn_id: str) -> str:
    """Return the transcript turn that displays one external exchange."""
    return _TURN_PREFIX + turn_id


def message_ids(turn_id: str, payload: dict[str, Any]) -> list[str]:
    """Return the stable message ids written for one external payload."""
    return [
        f"{_TURN_PREFIX}{turn_id}:{role}"
        for role in ("user", "assistant")
        if payload.get(f"{role}_text")
    ]


def external_payload(
    *,
    context_generation: int,
    turn_id: str,
    user_text: str,
    assistant_text: str,
) -> dict[str, Any]:
    """Validate and normalize one append request into its event payload."""
    if type(context_generation) is not int or context_generation < 0:
        raise ValueError("context_generation must be a non-negative int")
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise ValueError("turn_id must be a non-empty string")
    if not isinstance(user_text, str) or not isinstance(assistant_text, str):
        raise ValueError("external turn text must be a string")
    if not user_text and not assistant_text:
        raise ValueError("external turn has no text")
    return {
        "assistant_text": assistant_text,
        "generation": context_generation,
        "turn_id": turn_id,
        "user_text": user_text,
    }


def _merge_seq(agent: Any) -> int | None:
    if not isinstance(agent, dict):
        return None
    value = agent.get(EXTERNAL_MERGE_SEQ_KEY)
    return value if type(value) is int and value >= 0 else None


def _pending(
    connection: sqlite3.Connection,
    after_seq: int,
) -> list[sqlite3.Row]:
    # event_log_type(event_type, seq) keeps this a range probe; chats that
    # never received external turns return no rows without reading state.
    return connection.execute(
        "SELECT seq, payload_json, recorded_at FROM event_log "
        "WHERE event_type = ? AND seq > ? ORDER BY seq",
        (EXTERNAL_TURN_EVENT, after_seq),
    ).fetchall()


def _context(agent: dict[str, Any], session_id: str) -> list | None:
    agent_state = agent.get("state")
    if agent_state is None:
        if "memory" in agent:
            return None
        agent_state = {"session_id": session_id}
        agent["state"] = agent_state
    if not isinstance(agent_state, dict):
        return None
    context = agent_state.setdefault("context", [])
    return context if isinstance(context, list) else None


def _context_ids(context: list) -> set[str]:
    return {
        str(item["id"])
        for item in context
        if isinstance(item, dict) and item.get("id") is not None
    }


def _context_messages(
    payload: dict[str, Any],
    recorded_at: str,
) -> list[dict[str, Any]]:
    from agentscope.message import Msg, TextBlock

    turn_id = str(payload["turn_id"])
    return [
        Msg(
            id=message_id,
            name=role,
            role=role,
            content=[TextBlock(type="text", text=payload[f"{role}_text"])],
            created_at=recorded_at,
        ).model_dump(mode="json")
        for role, message_id in zip(
            [r for r in ("user", "assistant") if payload.get(f"{r}_text")],
            message_ids(turn_id, payload),
        )
    ]


def overlay_external_turns(
    connection: sqlite3.Connection,
    *,
    session_id: str,
    state: dict[str, Any] | None,
    generation: int,
) -> dict[str, Any] | None:
    """Append unmerged same-generation external turns to a read snapshot.

    Returns ``state`` unchanged when nothing is pending. A missing snapshot is
    materialized only when the current generation has external turns.
    """
    agent = state.get("agent") if isinstance(state, dict) else None
    rows = _pending(connection, _merge_seq(agent) or 0)
    if not rows:
        return state
    missing = state is None
    if state is None:
        state = {}
    if agent is None and "agent" not in state:
        agent = state["agent"] = {}
    if not isinstance(agent, dict):
        return state
    context = _context(agent, session_id)
    if context is None:
        return state
    present = _context_ids(context)
    added = False
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("generation") != generation:
            continue
        for message in _context_messages(payload, str(row["recorded_at"])):
            if message["id"] not in present:
                context.append(message)
                present.add(message["id"])
                added = True
    if missing and not added:
        return None
    agent[EXTERNAL_MERGE_SEQ_KEY] = int(rows[-1]["seq"])
    return state


def settle_external_merge(
    connection: sqlite3.Connection,
    *,
    state: dict[str, Any],
    generation: int,
    previous_state: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return the state to store with a mark it actually contains.

    A writer that carries the mark it read keeps it. Other writers inherit
    the stored mark. Both advance only over contiguous events whose messages
    are in the written context; events of other generations are retired.
    """
    agent = state.get("agent") if isinstance(state, dict) else None
    if not isinstance(agent, dict):
        return state
    base = _merge_seq(agent)
    if base is None:
        previous = (previous_state or {}).get("agent")
        base = _merge_seq(previous) or 0
    rows = _pending(connection, base)
    mark = base
    present: set[str] | None = None
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("generation") == generation:
            if present is None:
                agent_state = agent.get("state")
                context = (
                    agent_state.get("context")
                    if isinstance(agent_state, dict)
                    else None
                )
                present = _context_ids(
                    context if isinstance(context, list) else [],
                )
            ids = message_ids(str(payload["turn_id"]), payload)
            if not present.issuperset(ids):
                break
        mark = int(row["seq"])
    if agent.get(EXTERNAL_MERGE_SEQ_KEY) == mark or (
        mark == 0 and EXTERNAL_MERGE_SEQ_KEY not in agent
    ):
        # Ordinary chats without external turns keep their exact state.
        return state
    settled = dict(state)
    settled["agent"] = {**agent, EXTERNAL_MERGE_SEQ_KEY: mark}
    return settled


__all__ = [
    "EXTERNAL_MERGE_SEQ_KEY",
    "EXTERNAL_TURN_EVENT",
    "external_payload",
    "message_ids",
    "overlay_external_turns",
    "settle_external_merge",
    "transcript_turn_id",
]
