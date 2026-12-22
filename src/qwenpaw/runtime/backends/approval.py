# -*- coding: utf-8 -*-
"""Resolve Console approval choices without starting provider processes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from ...config.config import agent_backend_settings
from ...plugins.harnesses import HarnessApprovalMode, HarnessApprovalPreset


# AUTO is the native rule-based implementation of chat auto approval.
# SMART and JEV use native-specific risk and decision-model policies.
_NATIVE_MODES: dict[str, HarnessApprovalMode | None] = {
    "STRICT": "ask",
    "EDITS": "workspace-ask",
    "AUTO": "auto",
    "OFF": "full-access",
    "SMART": None,
    "JEV": None,
}
NATIVE_PRESETS = tuple(
    HarnessApprovalPreset(
        level,
        level,
        settings={"approval_level": level},
        mode=mode,
    )
    for level, mode in _NATIVE_MODES.items()
)


# Only these declared relationships are portable. Unknown modes are not ordered.
_NARROWER = {
    "full-access": ("auto", "workspace-ask", "workspace", "ask", "read-only"),
    "auto": ("workspace-ask", "ask", "read-only"),
    # Never grant an escalation path to a no-escalation workspace.
    "workspace": ("read-only",),
    "workspace-ask": ("ask", "read-only"),
    "ask": ("read-only",),
    "read-only": (),
}


class ApprovalChanged(ValueError):
    """The previously displayed choice no longer covers the current one."""

    def __init__(self, current):
        self.current = current
        super().__init__(
            "The chat permissions changed. Review them before sending.",
        )


@dataclass(frozen=True)
class Approval:
    key: str
    settings: dict
    preset: HarnessApprovalPreset | None = None

    def accepts(
        self,
        expected: str,
        presets: tuple[HarnessApprovalPreset, ...],
    ) -> bool:
        if expected == self.key:
            return True
        previous = next((p for p in presets if p.id == expected), None)
        return bool(
            previous
            and self.preset
            and previous.mode is not None
            and self.preset.mode in _NARROWER.get(previous.mode, ()),
        )


def resolve_approval(
    config,
    backend: str,
    presets: tuple[HarnessApprovalPreset, ...],
    runtime=None,
) -> Approval | None:
    """Use only permission fields. Never expose arbitrary Agent settings."""
    runtime = runtime or {}
    intent = runtime.get("harness_approval")
    saved = (runtime.get("harness_settings") or {}).get(backend, {})
    if selected := saved.get("approval_preset"):
        for preset in presets:
            if preset.id == selected and (not intent or preset.mode == intent):
                return Approval(preset.id, preset.settings, preset)
        return Approval("unavailable", {})
    if intent:
        for mode in (intent, *_NARROWER.get(intent, ())):
            for preset in presets:
                if preset.mode == mode:
                    return Approval(preset.id, preset.settings, preset)
        return Approval("unavailable", {})
    if backend == "qwenpaw" or not presets:
        return None
    default = next((p for p in presets if p.is_default), None)
    effective = dict(default.settings) if default else {}
    settings = agent_backend_settings(config, backend)
    for key in {k for preset in presets for k in preset.settings}:
        if settings.get(key) not in (None, ""):
            effective[key] = settings[key]
    for preset in presets:
        if preset.settings == effective:
            return Approval(preset.id, effective, preset)
    digest = hashlib.sha256(json.dumps(effective, sort_keys=True).encode())
    return Approval("custom:" + digest.hexdigest(), effective)


def chat_approval(
    config,
    backend: str,
    runtime,
    capabilities,
    expected: str | None = None,
) -> Approval | None:
    """An expectation can stop a dispatch, never grant or restore permissions."""
    if capabilities and getattr(capabilities, "session_modes", False):
        saved = (runtime or {}).get("harness_settings") or {}
        selection = saved.get(backend, {}).get("session_mode")
        if not selection:
            return Approval("unavailable", {})
        # No implicit ordering between an agent's native modes. On every
        # dispatch the plugin rechecks the opaque ID against the live session.
        if expected is not None and expected != selection["id"]:
            raise ApprovalChanged(selection["id"])
        preset = None
        if selection.get("mode") in _NARROWER:
            preset = HarnessApprovalPreset(
                selection["id"],
                selection["name"],
                mode=selection["mode"],
            )
        return Approval(selection["id"], {"session_mode": selection}, preset)
    if backend == "qwenpaw":
        presets = NATIVE_PRESETS
    elif capabilities is None:
        # Missing plugins are reported by the existing installation check.
        return None
    else:
        presets = (
            capabilities.approval_presets
            if capabilities.session_handoff
            else ()
        )
    result = resolve_approval(config, backend, presets, runtime)
    if backend == "qwenpaw" and result is None and expected == "inherited":
        return None
    if result and result.key == "unavailable":
        return result
    if expected is not None and (
        not result or not result.accepts(expected, presets)
    ):
        raise ApprovalChanged(result.key if result else None)
    return result


def preview_switch(
    config,
    capabilities_for,
    runtime,
    source,
    target,
    *,
    session_modes=(),
):
    """Resolve both sides without starting a CLI or modifying a chat."""

    def resolve(backend, settings):
        return chat_approval(
            config,
            backend,
            settings,
            capabilities_for(backend),
        )

    before = resolve(source, runtime)
    caps = capabilities_for(target) if target != "qwenpaw" else None
    if caps and getattr(caps, "session_modes", False):
        # The target has its own setting. Never clear the chat constraint
        # or present a native mode as though it were a portable permission.
        prior = resolve(target, runtime).key
        selected = next((p for p in session_modes if p.id == prior), None)
        intent = (
            before.preset.mode
            if before and before.preset
            else runtime.get("harness_approval")
        )
        # A previously confirmed native choice cannot silently override a
        # tighter source. A changed chat preset also invalidates local choices.
        if intent and source != target and (not selected or selected.mode):
            selected = resolve_approval(
                config,
                target,
                session_modes,
                {"harness_approval": intent},
            ).preset
        return {
            "expected_switch": {
                "source": source,
                "source_approval": before.key if before else None,
                "chat_mode": runtime.get("harness_approval"),
                "target": target,
                "target_approval": prior,
            },
            "reset": False,
            "requires_confirmation": selected is None or source == target,
            "session_modes": [
                {
                    "id": p.id,
                    "name": p.name,
                    "description": p.description,
                    "is_default": p.is_default,
                    "mode": p.mode,
                }
                for p in session_modes
            ],
            "selected_mode": selected.id if selected else None,
        }
    after = resolve(target, runtime)
    # Native risk thresholds and decision models have no portable mode.
    # Never carry one of these over as a grant for a different Harness.
    local_only = before and before.preset and before.preset.mode is None
    reset = bool(
        (after and after.key == "unavailable")
        or (local_only and source != target),
    )
    if reset:
        after = resolve(target, {})

    previous = before.preset.mode if before and before.preset else None
    if before and "session_mode" in before.settings and previous is None:
        # Compare against the strictest bound when leaving an unclassified
        # mode. Only a return to hard read-only can skip confirmation.
        previous = "read-only"
    following = after.preset.mode if after and after.preset else None
    portable = previous is not None and (
        previous == following or following in _NARROWER.get(previous, ())
    )
    if before is None and source == "qwenpaw":
        # Neither policy grants unattended edits. Legacy local overrides
        # cannot be inferred when switching in the opposite direction.
        portable = following in ("read-only", "ask")
    if after is None and target == "qwenpaw":
        portable = previous == "full-access"
    return {
        "expected_switch": {
            "source": source,
            "source_approval": before.key if before else None,
            "chat_mode": runtime.get("harness_approval"),
            "target": target,
            "target_approval": after.key if after else None,
        },
        "reset": reset,
        "requires_confirmation": reset or not portable,
    }
