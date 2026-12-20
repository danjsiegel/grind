from __future__ import annotations

import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

from grind.config import ModelProfileConfig
from grind.providers.runtime import (
    ModelInvocationError,
    _build_command,
    extract_json_output,
    invoke_text_prompt,
)


def _claude_stdout(result: str, *, is_error: bool = False) -> str:
    return json.dumps(
        {
            "type": "result",
            "subtype": "success",
            "is_error": is_error,
            "result": result,
            "session_id": "sess_1",
            "total_cost_usd": 0.0123,
            "usage": {"input_tokens": 120, "output_tokens": 45},
            "modelUsage": {"claude-sonnet-5-5": {"costUSD": 0.0123}},
        }
    )


def test_claude_writer_gets_accept_edits_without_shell() -> None:
    profile = ModelProfileConfig(provider="claude_cli", model="sonnet", agent="code", variant="high")
    command = _build_command(profile, prompt="do it")

    assert command[:3] == ["claude", "-p", "do it"]
    assert command[command.index("--permission-mode") + 1] == "acceptEdits"
    assert command[command.index("--effort") + 1] == "high"
    assert "--allowedTools" not in command
    assert "--dangerously-skip-permissions" not in command


def test_claude_writer_allowed_tools_are_explicit() -> None:
    profile = ModelProfileConfig(provider="claude_cli", model="sonnet", agent="code", allowed_tools=["Bash(uv run pytest *)"])
    command = _build_command(profile, prompt="x")

    assert command[command.index("--allowedTools") + 1] == "Bash(uv run pytest *)"


def test_claude_judge_is_read_only() -> None:
    profile = ModelProfileConfig(provider="claude_cli", model="opus", agent="review", max_turns=8)
    command = _build_command(profile, prompt="judge")

    assert command[command.index("--permission-mode") + 1] == "dontAsk"
    assert command[command.index("--tools") + 1] == "Read,Grep,Glob"
    assert command[command.index("--max-turns") + 1] == "8"


def test_claude_json_result_is_extracted() -> None:
    stdout = _claude_stdout('{"summary":"ok","findings":[]}')
    assert extract_json_output(stdout) == {"summary": "ok", "findings": []}


def test_claude_metadata_and_in_band_error(tmp_path: Path) -> None:
    profile = ModelProfileConfig(provider="claude_cli", model="sonnet", agent="review")
    ok = subprocess.CompletedProcess([], 0, _claude_stdout("OK"), "")
    with patch("grind.providers.runtime.subprocess.run", return_value=ok):
        result = invoke_text_prompt(profile, prompt="p", cwd=tmp_path)
    assert result.input_tokens == 120
    assert result.output_tokens == 45
    assert str(result.estimated_cost_usd) == "0.0123"
    assert result.provider_metadata["reported_model"] == "claude-sonnet-5-5"

    failed = subprocess.CompletedProcess([], 0, _claude_stdout("Invalid API key", is_error=True), "")
    with patch("grind.providers.runtime.subprocess.run", return_value=failed):
        with pytest.raises(ModelInvocationError, match="Invalid API key"):
            invoke_text_prompt(profile, prompt="p", cwd=tmp_path)
