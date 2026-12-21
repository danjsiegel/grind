from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
from time import perf_counter
import subprocess
from typing import Any

from grind.config import ModelProfileConfig


@dataclass(frozen=True)
class ModelInvocationResult:
    command: list[str]
    stdout: str
    stderr: str
    returncode: int
    estimated_cost_usd: Decimal | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    latency_ms: int | None = None
    provider_metadata: dict[str, Any] | None = None


class ModelInvocationError(RuntimeError):
    def __init__(self, message: str, *, result: ModelInvocationResult | None = None):
        super().__init__(message)
        self.result = result


def invoke_text_prompt(
    profile: ModelProfileConfig,
    *,
    prompt: str,
    cwd: Path,
    timeout_seconds: int = 300,
) -> ModelInvocationResult:
    command = _build_command(profile, prompt=prompt)
    started = perf_counter()
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout_seconds,
    )
    latency_ms = int((perf_counter() - started) * 1000)
    provider_metadata = _extract_provider_metadata(profile.provider, completed.stdout)
    result = ModelInvocationResult(
        command=command,
        stdout=completed.stdout,
        stderr=completed.stderr,
        returncode=completed.returncode,
        estimated_cost_usd=_coerce_decimal(provider_metadata.get("estimated_cost_usd")),
        input_tokens=_coerce_int(provider_metadata.get("input_tokens")),
        output_tokens=_coerce_int(provider_metadata.get("output_tokens")),
        latency_ms=latency_ms,
        provider_metadata=provider_metadata,
    )
    if completed.returncode != 0:
        raise ModelInvocationError(
            completed.stderr or completed.stdout or "model invocation failed",
            result=result,
        )
    if profile.provider == "claude_cli" and provider_metadata.get("is_error"):
        # Claude Code can exit 0 and still report an API/auth failure in-band.
        raise ModelInvocationError(
            str(provider_metadata.get("error_text") or "claude reported is_error=true"),
            result=result,
        )
    return result


def extract_text_output(stdout: str) -> str:
    stripped = stdout.strip()
    if not stripped:
        return ""

    final_message = _copilot_final_message(stripped)
    if final_message is not None:
        return final_message

    parsed = _parse_direct_json_maybe(stripped)
    if parsed is None:
        embedded = _extract_embedded_json_candidate(stripped)
        if embedded is not None:
            parsed = _parse_direct_json_maybe(embedded)
    if parsed is None:
        parsed = _parse_json_maybe(stripped)
    if parsed is None:
        return stripped

    extracted = _extract_text_values(parsed)
    if extracted:
        return "\n".join(part for part in extracted if part.strip()).strip()
    return stripped


def _copilot_final_message(payload: str) -> str | None:
    """Final answer from a GitHub Copilot CLI JSONL event stream.

    Copilot >= 1.0 streams session, reasoning, tool and delta events.  Only the
    last non-empty ``assistant.message`` is the model's answer; everything else
    (the echoed prompt, tool calls, reasoning) must not leak into the result.
    Lines that are not JSON are skipped rather than failing the whole parse.
    """
    final: str | None = None
    saw_stream = False
    for line in payload.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "assistant.message":
            saw_stream = True
            data = event.get("data")
            content = data.get("content") if isinstance(data, dict) else None
            if isinstance(content, str) and content.strip():
                final = content
    return final.strip() if saw_stream and final is not None else None


def extract_json_output(stdout: str) -> Any:
    payload = extract_text_output(stdout)
    if not payload:
        raise ModelInvocationError("model returned empty response")
    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError as error:
        embedded = _extract_embedded_json_candidate(payload) or _extract_embedded_json_candidate(stdout)
        if embedded is not None:
            try:
                parsed = json.loads(embedded)
            except json.JSONDecodeError:
                pass
            else:
                if not isinstance(parsed, dict):
                    raise ModelInvocationError(
                        f"model returned a JSON {type(parsed).__name__} instead of an object"
                    )
                return parsed
        raise ModelInvocationError(f"model returned non-JSON response: {error}") from error

    if not isinstance(parsed, dict):
        raise ModelInvocationError(
            f"model returned a JSON {type(parsed).__name__} instead of an object: "
            f"{str(payload)[:120]}"
        )
    return parsed


CLAUDE_READ_ONLY_TOOLS = "Read,Grep,Glob"


def _build_command(profile: ModelProfileConfig, *, prompt: str) -> list[str]:
    builder = _COMMAND_BUILDERS.get(profile.provider)
    if builder is None:
        raise ModelInvocationError(f"unsupported provider: {profile.provider}")
    return builder(profile, prompt)


def _build_claude_command(profile: ModelProfileConfig, prompt: str) -> list[str]:
    """Claude Code headless.  Writers get file edits; judges get read-only tools.

    Grind runs validation commands itself, so no role is granted shell access
    unless the profile lists it in allowed_tools.
    """
    command = ["claude", "-p", prompt, "--model", profile.model, "--output-format", "json"]
    if (profile.agent or "code") == "code":
        command.extend(["--permission-mode", "acceptEdits"])
        if profile.allowed_tools:
            command.extend(["--allowedTools", ",".join(profile.allowed_tools)])
    else:
        command.extend(["--permission-mode", "dontAsk", "--tools", CLAUDE_READ_ONLY_TOOLS])
    if profile.variant:
        command.extend(["--effort", profile.variant])
    if profile.max_turns:
        command.extend(["--max-turns", str(profile.max_turns)])
    return command


def _build_github_command(profile: ModelProfileConfig, prompt: str) -> list[str]:
    return [
        "gh",
        "copilot",
        "--",
        "--prompt",
        prompt,
        "--model",
        profile.model,
        "--output-format",
        "json",
        "--allow-all-tools",
    ]


def _build_kilo_command(profile: ModelProfileConfig, prompt: str) -> list[str]:
    command = [
        "kilo",
        "run",
        "--auto",
        "--format",
        "json",
        "--model",
        profile.model,
    ]
    if profile.agent:
        command.extend(["--agent", profile.agent])
    if profile.variant:
        command.extend(["--variant", profile.variant])
    command.append(prompt)
    return command


_COMMAND_BUILDERS = {
    "github_cli": _build_github_command,
    "kilo_cli": _build_kilo_command,
    "claude_cli": _build_claude_command,
}


def _parse_json_maybe(payload: str) -> Any | None:
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        pass

    values: list[Any] = []
    for line in payload.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            values.append(json.loads(stripped))
        except json.JSONDecodeError:
            return None
    return values or None


def _parse_json_lines_lenient(payload: str) -> list[Any] | None:
    values: list[Any] = []
    for line in payload.splitlines():
        stripped = line.strip()
        if not stripped.startswith(("{", "[")):
            continue
        try:
            values.append(json.loads(stripped))
        except json.JSONDecodeError:
            continue
    return values or None


def _parse_direct_json_maybe(payload: str) -> Any | None:
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        return None


def _extract_embedded_json_candidate(payload: str) -> str | None:
    decoder = json.JSONDecoder()
    markers: list[int] = []
    for marker in ("```json", "```"):
        start = 0
        while True:
            index = payload.find(marker, start)
            if index == -1:
                break
            markers.append(index)
            start = index + len(marker)

    for marker_index in sorted(set(markers), reverse=True):
        candidate = payload[marker_index + 3 :].lstrip()
        if candidate.lower().startswith("json"):
            candidate = candidate[4:].lstrip()

        starts = [position for position in (candidate.find("{"), candidate.find("[")) if position != -1]
        if not starts:
            continue
        candidate = candidate[min(starts) :]

        try:
            _, end = decoder.raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        return candidate[:end]

    return None


def _extract_text_values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        output: list[str] = []
        for item in value:
            output.extend(_extract_text_values(item))
        return output
    if isinstance(value, dict):
        output: list[str] = []
        if isinstance(value.get("result"), str) and "session_id" in value:
            # Claude Code --output-format json: the final answer is `result`.
            return [value["result"]]
        for key in ("output_text", "text", "content", "message", "plan"):
            if key in value:
                output.extend(_extract_text_values(value[key]))
        for key in ("response", "data", "delta", "payload"):
            if key in value:
                output.extend(_extract_text_values(value[key]))
        return output
    return []


def _extract_provider_metadata(provider: str, stdout: str) -> dict[str, Any]:
    stripped = stdout.strip()
    if not stripped:
        return {}

    parsed = _parse_json_maybe(stripped)
    if parsed is None:
        # An event stream with a stray non-JSON line (a CLI warning) is still a stream.
        parsed = _parse_json_lines_lenient(stripped)
    if parsed is None:
        return {}

    if provider == "github_cli":
        return _extract_github_cli_metadata(parsed)
    if provider == "kilo_cli":
        return _extract_kilo_cli_metadata(parsed)
    if provider == "claude_cli":
        return _extract_claude_cli_metadata(parsed)
    return _extract_generic_metadata(parsed)


def _extract_claude_cli_metadata(parsed: Any) -> dict[str, Any]:
    if not isinstance(parsed, dict):
        return _extract_generic_metadata(parsed)
    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
    metadata: dict[str, Any] = {
        "estimated_cost_usd": _coerce_decimal(parsed.get("total_cost_usd")),
        "input_tokens": _coerce_int(usage.get("input_tokens")),
        "output_tokens": _coerce_int(usage.get("output_tokens")),
        "is_error": bool(parsed.get("is_error")),
        "session_id": parsed.get("session_id"),
        "subtype": parsed.get("subtype"),
    }
    if metadata["is_error"]:
        metadata["error_text"] = parsed.get("result")
    model_usage = parsed.get("modelUsage")
    if isinstance(model_usage, dict) and model_usage:
        metadata["reported_model"] = ",".join(sorted(model_usage))
    denials = parsed.get("permission_denials")
    if denials:
        metadata["permission_denials"] = denials
    return metadata


def _stream_events(parsed: Any) -> list[dict[str, Any]]:
    return [event for event in parsed if isinstance(event, dict)] if isinstance(parsed, list) else []


def _copilot_stream_metadata(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Usage from a Copilot CLI (1.0.129+) JSONL event stream.

    Each assistant.message carries its own outputTokens, so the sum is exact. Input
    is only reported as the prompt size at the final usage checkpoint: for a
    multi-turn session that is the last turn's context, a lower bound on the
    tokens actually sent. premiumRequests is what Copilot bills.
    """
    messages = [event for event in events if event.get("type") == "assistant.message"]
    checkpoints = [event for event in events if event.get("type") == "session.usage_checkpoint"]
    results = [event for event in events if event.get("type") == "result"]
    if not (messages or checkpoints or results):
        return None
    output_counts = [
        _coerce_int((event.get("data") or {}).get("outputTokens")) for event in messages
    ]
    output_counts = [count for count in output_counts if count is not None]
    input_tokens: int | None = None
    for event in checkpoints:
        for state in (event.get("data") or {}).get("promptCacheBreakState") or []:
            models = state.get("models") if isinstance(state, dict) else None
            for usage in (models or {}).values():
                prompt_tokens = _coerce_int(usage.get("prompt_tokens")) if isinstance(usage, dict) else None
                if prompt_tokens is not None:
                    input_tokens = max(input_tokens or 0, prompt_tokens)
    metadata: dict[str, Any] = {
        "estimated_cost_usd": None,
        "input_tokens": input_tokens,
        "output_tokens": sum(output_counts) if output_counts else None,
        "assistant_turns": len(messages),
    }
    if results:
        premium = _coerce_decimal(((results[-1].get("usage") or {}).get("premiumRequests")))
        if premium is not None:
            metadata["premium_requests"] = premium
    models = [(event.get("data") or {}).get("model") for event in messages]
    models = [model for model in models if isinstance(model, str) and model]
    if models:
        metadata["reported_model"] = models[-1]
    return metadata


def _kilo_stream_metadata(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Usage from a Kilo CLI JSON event stream: one step_finish per model step, each
    with part.tokens {input, output, reasoning, cache} and part.cost. Reasoning
    tokens are billed as output, so they count toward output_tokens."""
    parts = [
        event.get("part") for event in events
        if event.get("type") == "step_finish" and isinstance(event.get("part"), dict)
    ]
    if not parts:
        return None
    input_tokens = output_tokens = reasoning_tokens = 0
    cost = Decimal("0")
    saw_tokens = saw_cost = False
    for part in parts:
        tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else {}
        values = [_coerce_int(tokens.get(key)) for key in ("input", "output", "reasoning")]
        if any(value is not None for value in values):
            saw_tokens = True
        input_tokens += values[0] or 0
        output_tokens += values[1] or 0
        reasoning_tokens += values[2] or 0
        step_cost = _coerce_decimal(part.get("cost"))
        if step_cost is not None:
            saw_cost = True
            cost += step_cost
    return {
        "estimated_cost_usd": cost if saw_cost else None,
        "input_tokens": input_tokens if saw_tokens else None,
        "output_tokens": output_tokens + reasoning_tokens if saw_tokens else None,
        "reasoning_tokens": reasoning_tokens if saw_tokens else None,
        "steps": len(parts),
    }


def _extract_github_cli_metadata(parsed: Any) -> dict[str, Any]:
    stream_metadata = _copilot_stream_metadata(_stream_events(parsed))
    if stream_metadata is not None:
        return stream_metadata
    usage = _find_usage_block(
        parsed,
        candidate_keys={"usage", "token_usage", "billing", "metrics"},
        type_hints={"usage", "token_usage", "billing", "message_stop", "turn_completed"},
    )
    metadata = _extract_generic_metadata(parsed if usage is None else usage)
    model_name = _find_string_value(parsed, candidate_keys={"model", "model_name", "resolved_model"})
    if model_name is not None:
        metadata["reported_model"] = model_name
    return metadata


def _extract_kilo_cli_metadata(parsed: Any) -> dict[str, Any]:
    stream_metadata = _kilo_stream_metadata(_stream_events(parsed))
    if stream_metadata is not None:
        model_name = _find_string_value(parsed, candidate_keys={"model", "model_name", "resolved_model", "modelID"})
        if model_name is not None:
            stream_metadata["reported_model"] = model_name
        return stream_metadata
    usage = _find_usage_block(
        parsed,
        candidate_keys={"usage", "token_usage", "cost", "metrics", "summary"},
        type_hints={"run_finished", "step_finish", "response_completed", "summary"},
    )
    metadata = _extract_generic_metadata(parsed if usage is None else usage)
    model_name = _find_string_value(parsed, candidate_keys={"model", "model_name", "resolved_model"})
    if model_name is not None:
        metadata["reported_model"] = model_name
    return metadata


def _extract_generic_metadata(parsed: Any) -> dict[str, Any]:
    return {
        "estimated_cost_usd": _find_decimal_value(
            parsed,
            candidate_keys={"cost_usd", "estimated_cost_usd", "total_cost_usd", "usd_cost", "usd"},
        ),
        "input_tokens": _find_int_value(
            parsed,
            candidate_keys={"input_tokens", "prompt_tokens", "tokens_in", "prompt_token_count"},
        ),
        "output_tokens": _find_int_value(
            parsed,
            candidate_keys={"output_tokens", "completion_tokens", "tokens_out", "completion_token_count"},
        ),
    }


def _find_usage_block(value: Any, *, candidate_keys: set[str], type_hints: set[str]) -> Any | None:
    if isinstance(value, dict):
        record_type = value.get("type") or value.get("event")
        if record_type in type_hints:
            for key in candidate_keys:
                if key in value:
                    return value[key]
        for key, nested in value.items():
            if key in candidate_keys:
                return nested
            match = _find_usage_block(nested, candidate_keys=candidate_keys, type_hints=type_hints)
            if match is not None:
                return match
        return None
    if isinstance(value, list):
        for item in value:
            match = _find_usage_block(item, candidate_keys=candidate_keys, type_hints=type_hints)
            if match is not None:
                return match
    return None


def _find_decimal_value(value: Any, *, candidate_keys: set[str]) -> Decimal | None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in candidate_keys:
                decimal_value = _coerce_decimal(nested)
                if decimal_value is not None:
                    return decimal_value
            decimal_value = _find_decimal_value(nested, candidate_keys=candidate_keys)
            if decimal_value is not None:
                return decimal_value
        return None
    if isinstance(value, list):
        for item in value:
            decimal_value = _find_decimal_value(item, candidate_keys=candidate_keys)
            if decimal_value is not None:
                return decimal_value
    return None


def _find_int_value(value: Any, *, candidate_keys: set[str]) -> int | None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in candidate_keys:
                int_value = _coerce_int(nested)
                if int_value is not None:
                    return int_value
            int_value = _find_int_value(nested, candidate_keys=candidate_keys)
            if int_value is not None:
                return int_value
        return None
    if isinstance(value, list):
        for item in value:
            int_value = _find_int_value(item, candidate_keys=candidate_keys)
            if int_value is not None:
                return int_value
    return None


def _find_string_value(value: Any, *, candidate_keys: set[str]) -> str | None:
    if isinstance(value, dict):
        for key, nested in value.items():
            if key in candidate_keys and isinstance(nested, str) and nested.strip():
                return nested
            string_value = _find_string_value(nested, candidate_keys=candidate_keys)
            if string_value is not None:
                return string_value
        return None
    if isinstance(value, list):
        for item in value:
            string_value = _find_string_value(item, candidate_keys=candidate_keys)
            if string_value is not None:
                return string_value
    return None


def _coerce_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float, str)):
        try:
            return Decimal(str(value))
        except InvalidOperation:
            return None
    return None


def _coerce_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None