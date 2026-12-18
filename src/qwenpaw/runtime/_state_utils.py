# -*- coding: utf-8 -*-
"""Shared session-state utilities."""
from __future__ import annotations


EXTERNAL_MERGE_SEQ_KEY = "_external_seq"


class StateProxy:
    """Minimal proxy satisfying SafeJSONSession's state_module protocol.

    Used by session hooks and builtin commands to load/save AgentState
    without instantiating a full agent.
    """

    def __init__(self) -> None:
        self.data: dict = {}

    @classmethod
    def capture(cls, ctx):
        """Save only the external events and generation this run loaded."""
        proxy = cls()
        proxy.data = ctx.agent.state_dict()
        loaded = getattr(ctx, "session_state", None)
        if isinstance(loaded, dict) and isinstance(proxy.data, dict):
            for key in (EXTERNAL_MERGE_SEQ_KEY, "_context_generation"):
                if key in loaded:
                    proxy.data[key] = loaded[key]
        return proxy

    def state_dict(self) -> dict:
        return self.data

    def load_state_dict(self, d: dict) -> None:
        self.data = d


__all__ = ["EXTERNAL_MERGE_SEQ_KEY", "StateProxy"]
