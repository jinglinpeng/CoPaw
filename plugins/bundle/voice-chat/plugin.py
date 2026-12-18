# -*- coding: utf-8 -*-
"""Declare the DashScope voice worker; the host starts worker:Worker."""

from qwenpaw.plugins import PluginContext
from qwenpaw.plugins.voice import VOICE, VoiceSpec


class Plugin:
    def register(self, ctx: PluginContext) -> None:
        ctx.register_extension(VOICE, VoiceSpec(id="dashscope"))


plugin = Plugin()
