# -*- coding: utf-8 -*-
"""Registration contract for realtime voice workers."""

from dataclasses import dataclass

from .extensions import ExtensionPoint


@dataclass(frozen=True)
class VoiceSpec:
    id: str


VOICE = ExtensionPoint("qwenpaw.voice", VoiceSpec)
