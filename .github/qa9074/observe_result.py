"""Observe only the model's tool-result messages for the two issue fixtures."""
import json
import os
from pathlib import Path

import pytest

TARGETS = {
    "test_shell_success_with_stderr_merges_both": "stderr",
    "test_shell_no_output_command_reports_success": "silent",
}


@pytest.fixture(autouse=True)
def observe_actual_tool_result(request, monkeypatch):
    case = TARGETS.get(request.node.name)
    if not case:
        yield
        return
    from helpers import MockLLMHandler

    original = MockLLMHandler._read_body
    captured = []

    def read(handler):
        payload = original(handler)
        for message in payload.get("messages", []):
            if message.get("role") == "tool":
                captured.append(message.get("content"))
        return payload

    monkeypatch.setattr(MockLLMHandler, "_read_body", read)
    yield
    path = Path(os.environ["FIXTURE_EVIDENCE_DIR"], case + ".json")
    path.write_text(json.dumps(captured), encoding="utf-8")
