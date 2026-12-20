from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path

from grind.config import ModelProfileConfig
from grind.providers.runtime import extract_json_output, extract_text_output, invoke_text_prompt


class _CompletedProcess:
    def __init__(self, *, stdout: str, stderr: str = "", returncode: int = 0):
        self.stdout = stdout
        self.stderr = stderr
        self.returncode = returncode


def test_invoke_text_prompt_extracts_github_cli_usage(monkeypatch, tmp_path: Path) -> None:
    profile = ModelProfileConfig(provider="github_cli", model="gpt-5.4")

    monkeypatch.setattr(
        "grind.providers.runtime.subprocess.run",
        lambda *args, **kwargs: _CompletedProcess(
            stdout='{"type":"turn_completed","usage":{"input_tokens":321,"output_tokens":123,"cost_usd":"0.42"},"model":"gpt-5.4"}',
        ),
    )

    result = invoke_text_prompt(profile, prompt="test", cwd=tmp_path)

    assert result.input_tokens == 321
    assert result.output_tokens == 123
    assert result.estimated_cost_usd == Decimal("0.42")
    assert result.provider_metadata == {
        "estimated_cost_usd": Decimal("0.42"),
        "input_tokens": 321,
        "output_tokens": 123,
        "reported_model": "gpt-5.4",
    }


def test_invoke_text_prompt_extracts_kilo_cli_usage(monkeypatch, tmp_path: Path) -> None:
    profile = ModelProfileConfig(provider="kilo_cli", model="qwen-3.6-plus", agent="code")

    monkeypatch.setattr(
        "grind.providers.runtime.subprocess.run",
        lambda *args, **kwargs: _CompletedProcess(
            stdout='{"event":"run_finished","summary":{"prompt_tokens":210,"completion_tokens":34,"total_cost_usd":"0.11"},"resolved_model":"qwen-3.6-plus"}',
        ),
    )

    result = invoke_text_prompt(profile, prompt="test", cwd=tmp_path)

    assert result.input_tokens == 210
    assert result.output_tokens == 34
    assert result.estimated_cost_usd == Decimal("0.11")
    assert result.provider_metadata == {
        "estimated_cost_usd": Decimal("0.11"),
        "input_tokens": 210,
        "output_tokens": 34,
        "reported_model": "qwen-3.6-plus",
    }


def test_extract_text_output_prefers_embedded_json_payload() -> None:
    stdout = """
Planner transcript noise.

```json
{"plan":"inspect live code first\\nrun focused tests second"}
```
"""

    assert extract_text_output(stdout) == "inspect live code first\nrun focused tests second"


def test_extract_json_output_reads_embedded_json_payload() -> None:
    stdout = """
Noise before the final answer.

```json
{"plan":"inspect live code first"}
```
"""

    assert extract_json_output(stdout) == {"plan": "inspect live code first"}


def test_extract_text_output_prefers_embedded_json_payload_with_nested_fences() -> None:
    plan = """## Phase 2 Implementation Plan

### Step 1
Run focused validation.

```bash
uv run pytest tests/test_runtime.py -q
```

### Step 2
Stop on the first failure.
"""
    stdout = f"""
Planner transcript noise before the final answer.

```json
{json.dumps({'plan': plan})}
```

Trailing transcript that should not be treated as the plan.
"""

    assert extract_text_output(stdout).strip() == plan.strip()

def test_coerce_int_returns_none_for_inf_and_nan(monkeypatch) -> None:
    from grind.providers.runtime import _coerce_int

    assert _coerce_int(float("inf")) is None
    assert _coerce_int(float("-inf")) is None
    assert _coerce_int(float("nan")) is None
    assert _coerce_int(1.5) == 1
    """Regression: grind pasted Copilot 1.0.129's whole event stream into the plan."""
    from pathlib import Path as _Path

    from grind.providers.runtime import extract_json_output, extract_text_output

    stdout = (_Path(__file__).parent / "fixtures" / "copilot_1_0_129_stream.jsonl").read_text(encoding="utf-8")
    text = extract_text_output(stdout)

    assert "session.start" not in text
    assert "You are planning a grind task" not in text
    assert "not the answer" not in text
    assert text.startswith("Both bugs confirmed.")
    assert "Bug 1" in extract_json_output(stdout)["plan"]


_FIXTURES = Path(__file__).parent / "fixtures"


def test_copilot_stream_usage_comes_from_real_event_fields(monkeypatch, tmp_path: Path) -> None:
    """Copilot 1.0.129 reports output per assistant.message (outputTokens), prompt size at
    the usage checkpoint, and premiumRequests on the result. Two turns must add up."""
    events = (_FIXTURES / "copilot_1_0_129_usage.jsonl").read_text(encoding="utf-8").splitlines()
    second_turn = json.loads(next(line for line in events if '"assistant.message"' in line))
    second_turn["data"]["outputTokens"] = 100
    stdout = "\n".join([*events[:2], json.dumps(second_turn), *events[2:]])
    monkeypatch.setattr(
        "grind.providers.runtime.subprocess.run",
        lambda *args, **kwargs: _CompletedProcess(stdout=stdout),
    )

    result = invoke_text_prompt(
        ModelProfileConfig(provider="github_cli", model="claude-haiku-4.5"), prompt="test", cwd=tmp_path
    )

    assert result.output_tokens == 66 + 100
    assert result.input_tokens == 15868
    assert result.provider_metadata["premium_requests"] == Decimal("0.33")
    assert result.provider_metadata["assistant_turns"] == 2
    assert result.provider_metadata["reported_model"] == "claude-haiku-4.5"


def test_kilo_stream_usage_sums_every_step_finish(monkeypatch, tmp_path: Path) -> None:
    """Kilo reports part.tokens {input, output, reasoning} and part.cost per step_finish;
    a multi-step run must sum them, with reasoning billed as output."""
    events = (_FIXTURES / "kilo_step_stream.jsonl").read_text(encoding="utf-8").splitlines()
    step = json.loads(next(line for line in events if '"step_finish"' in line))
    step["part"]["tokens"] = {"total": 1100, "input": 1000, "output": 60, "reasoning": 40, "cache": {"read": 0, "write": 0}}
    step["part"]["cost"] = 0.25
    stdout = "\n".join([*events, json.dumps(step)])
    monkeypatch.setattr(
        "grind.providers.runtime.subprocess.run",
        lambda *args, **kwargs: _CompletedProcess(stdout=stdout),
    )

    result = invoke_text_prompt(
        ModelProfileConfig(provider="kilo_cli", model="kilo/nvidia/nemotron-3.5-lightning:free", agent="code"),
        prompt="test",
        cwd=tmp_path,
    )

    assert result.input_tokens == 17716 + 1000
    assert result.output_tokens == (3 + 36) + (60 + 40)
    assert result.provider_metadata["reasoning_tokens"] == 36 + 40
    assert result.provider_metadata["steps"] == 2
    assert result.estimated_cost_usd == Decimal("0.25")
