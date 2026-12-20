from __future__ import annotations

from pathlib import Path

import subprocess

from unittest.mock import patch

from grind.verification.models import ProbeKind, ProbeStatus, VerificationRequest
from grind.verification.service import DefaultBackendVerifier


class SkippedProbe:
    probe_id = "github_cli.optional_probe"
    backend = "github_cli"
    kind = ProbeKind.OUTPUT
    required_by_default = True

    def applies(self, request: VerificationRequest) -> bool:
        return False

    def execute(self, request: VerificationRequest):  # pragma: no cover
        raise AssertionError("skipped probe should not execute")


def test_resolve_request_from_engine_config(tmp_path: Path) -> None:
    config_dir = tmp_path / ".grind"
    config_dir.mkdir()
    config_path = config_dir / "engine.yaml"
    config_path.write_text(
        "models:\n"
        "  planner:\n"
        "    provider: github_cli\n"
        "    model: gpt-5.4\n"
        "    agent: null\n"
        "    variant: null\n",
        encoding="utf-8",
    )

    verifier = DefaultBackendVerifier()
    resolved = verifier.resolve_request(
        VerificationRequest(
            backend="github_cli",
            role="planner",
            cwd=tmp_path,
        )
    )

    assert resolved.model == "gpt-5.4"
    assert resolved.config_path == config_path


def test_strict_mode_upgrades_skipped_probe_to_failed() -> None:
    verifier = DefaultBackendVerifier()
    verifier.probes_for = lambda backend: [SkippedProbe()]  # type: ignore[method-assign]

    report = verifier.verify(
        VerificationRequest(
            backend="github_cli",
            model="gpt-5.4",
            strict=True,
        )
    )

    assert report.overall_status.value == "failed"
    assert report.probes[0].status == ProbeStatus.FAILED
    assert report.probes[0].status_reason.startswith("strict mode:")


class OptionalSkippedProbe:
    probe_id = "kilo_cli.optional_probe"
    backend = "kilo_cli"
    kind = ProbeKind.IDENTITY
    required_by_default = False

    def applies(self, request: VerificationRequest) -> bool:
        return False

    def execute(self, request: VerificationRequest):  # pragma: no cover
        raise AssertionError("skipped probe should not execute")


def test_strict_mode_keeps_optional_skipped_probe_non_blocking() -> None:
    verifier = DefaultBackendVerifier()
    verifier.probes_for = lambda backend: [OptionalSkippedProbe()]  # type: ignore[method-assign]

    report = verifier.verify(
        VerificationRequest(
            backend="kilo_cli",
            model="kilo/openai/test-model",
            strict=True,
        )
    )

    assert report.overall_status.value == "passed"
    assert report.probes[0].status == ProbeStatus.SKIPPED


def test_claude_auth_status_probe_rejects_empty_auth_method(tmp_path: Path) -> None:
    from grind.verification.probes import claude_auth_status_probe
    from grind.verification.models import VerificationRequest

    # Monkeypatch run_command to return empty authMethod
    import grind.verification.probes as probes_module

    with patch.object(probes_module, "run_command") as mock_run:
        # Configure to return a successful auth status with empty authMethod
        mock_completed = subprocess.CompletedProcess(
            args=["claude", "auth", "status"],
            returncode=0,
            stdout='{"authMethod":""}',
            stderr="",
        )
        mock_run.return_value = mock_completed

        request = VerificationRequest(
            backend="claude_cli",
            model="test-model",
            cwd=tmp_path,
        )

        result = claude_auth_status_probe(request)

    assert result.status == ProbeStatus.FAILED
    verifier = DefaultBackendVerifier()
    verifier.probes_for = lambda backend: [OptionalSkippedProbe()]  # type: ignore[method-assign]

    report = verifier.verify(
        VerificationRequest(
            backend="kilo_cli",
            model="kilo/openai/test-model",
            strict=True,
        )
    )

    assert report.overall_status.value == "passed"
    assert report.probes[0].status == ProbeStatus.SKIPPED