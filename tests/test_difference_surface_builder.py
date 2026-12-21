from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from grind.artifacts import LocalArtifactStore
from grind.engine.checkpoints import capture_workspace_snapshot
from grind.engine.difference_surface_builder import _git_touched_files, build_difference_surface
from grind.models import Run, Task, TaskSourceKind, TaskStatus
from grind.validation import ValidationExecutionResult


def test_build_difference_surface_uses_authoritative_workspace_delta(tmp_path: Path) -> None:
    artifact_store = LocalArtifactStore(tmp_path / ".grind" / "artifacts")
    tracked_file = tmp_path / "tracked.py"
    removed_file = tmp_path / "removed.txt"
    tracked_file.write_text("print('baseline')\n", encoding="utf-8")
    removed_file.write_text("remove me\n", encoding="utf-8")

    baseline_artifact = capture_workspace_snapshot(
        tmp_path,
        run_id="run_test",
        artifact_id="artifact_baseline",
        artifact_store=artifact_store,
    )

    tracked_file.write_text("print('changed')\n", encoding="utf-8")
    (tmp_path / "added.py").write_text("print('new')\n", encoding="utf-8")
    removed_file.unlink()

    run = Run(
        run_id="run_test",
        repo_path=str(tmp_path),
        policy_pack_path=str(tmp_path),
        policy_schema_ver="0.1",
        requested_objective="Change tracked files",
        max_iterations=4,
        budget_limit_usd=Decimal("10.00"),
    )
    task = Task(
        task_id="task_test",
        run_id="run_test",
        sequence=0,
        source_kind=TaskSourceKind.INLINE,
        raw_input="Change tracked files",
        status=TaskStatus.IN_PROGRESS,
    )

    result = build_difference_surface(
        cwd=tmp_path,
        run=run,
        task=task,
        iteration=1,
        observed_delta={
            "source_stage": "doing",
            "reported_touched_files": ["tracked.py"],
            "validation_hints": [],
            "claims_made": [],
        },
        validation_results=[
            ValidationExecutionResult(
                command="uv run pytest tests -q",
                returncode=0,
                stdout="passed",
                stderr="",
            )
        ],
        open_findings=[],
        baseline_snapshot_path=artifact_store.resolve_path(baseline_artifact),
        stop_on_failure=True,
    )

    assert result.modified_files == ["tracked.py"]
    assert result.added_files == ["added.py"]
    assert result.removed_files == ["removed.txt"]
    assert result.existing_reported_files == ["tracked.py"]
    assert result.unreported_changed_files == ["added.py", "removed.txt"]
    assert result.surface.observed_delta["authoritative_touched_files"] == [
        "added.py",
        "removed.txt",
        "tracked.py",
    ]
    assert result.surface.policy_delta["max_iterations"] == 4
    assert result.surface.validation_delta["stop_on_failure"] is True


def test_git_touched_files_returns_empty_when_git_missing(tmp_path: Path) -> None:
    from grind.engine.difference_surface_builder import _git_touched_files

    with patch(
        "grind.engine.difference_surface_builder.subprocess.run",
        side_effect=FileNotFoundError("git not found"),
    ):
        touched = _git_touched_files(tmp_path)

    assert touched == []


def test_git_touched_files_handles_rename_entries(tmp_path: Path) -> None:
    # git status --short represents renames as "R  old.py -> new.py".
    # Both the old name and the new name should appear in touched_files.
    fake_stdout = "R  src/old_module.py -> src/new_module.py\nM  src/other.py\n"

    with patch(
        "grind.engine.difference_surface_builder.subprocess.run",
        return_value=type("R", (), {"returncode": 0, "stdout": fake_stdout})(),
    ):
        touched = _git_touched_files(tmp_path)

    assert "src/old_module.py" in touched
    assert "src/new_module.py" in touched
    assert "src/other.py" in touched


def test_git_touched_files_handles_plain_entries(tmp_path: Path) -> None:
    fake_stdout = "M  src/foo.py\n?? src/bar.py\n"

    with patch(
        "grind.engine.difference_surface_builder.subprocess.run",
        return_value=type("R", (), {"returncode": 0, "stdout": fake_stdout})(),
    ):
        touched = _git_touched_files(tmp_path)

    assert touched == ["src/bar.py", "src/foo.py"]

def _run_and_task(tmp_path: Path) -> tuple[Run, Task]:
    run = Run(
        run_id="run_claims",
        repo_path=str(tmp_path),
        policy_pack_path=str(tmp_path),
        policy_schema_ver="0.1",
        requested_objective="Fix add()",
        max_iterations=3,
        budget_limit_usd=None,
    )
    task = Task(
        task_id="task_claims",
        run_id="run_claims",
        sequence=0,
        source_kind=TaskSourceKind.INLINE,
        raw_input="Fix add()",
        status=TaskStatus.IN_PROGRESS,
    )
    return run, task


def test_surface_carries_hunks_churn_and_claim_ledger(tmp_path: Path) -> None:
    from grind.engine.difference_surface_builder import strip_implementer_report

    artifact_store = LocalArtifactStore(tmp_path / ".grind" / "artifacts")
    source = tmp_path / "calc.py"
    source.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    baseline = capture_workspace_snapshot(tmp_path, run_id="run_claims", artifact_id="artifact_b", artifact_store=artifact_store)
    source.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    run, task = _run_and_task(tmp_path)
    with patch("grind.engine.difference_surface_builder._git_touched_files", return_value=[]):
        result = build_difference_surface(
            cwd=tmp_path,
            run=run,
            task=task,
            iteration=1,
            observed_delta={
                "source_stage": "doing",
                "reported_touched_files": ["calc.py", "ghost.py"],
                "claims_made": [
                    {"claim": "add() now adds", "evidence": "changed calc.py; `pytest -q` passes"},
                    {"claim": "edge cases covered", "evidence": "pytest tests/test_edge.py -q"},
                    {"claim": "it is faster", "evidence": "trust me"},
                    {"claim": "ghost helper added", "evidence": "see ghost.py"},
                ],
            },
            validation_results=[
                ValidationExecutionResult(command="pytest -q", returncode=0, stdout="", stderr=""),
                ValidationExecutionResult(command="pytest tests/test_edge.py -q", returncode=1, stdout="", stderr=""),
            ],
            open_findings=[],
            baseline_snapshot_path=artifact_store.resolve_path(baseline),
            stop_on_failure=False,
        )

    surface = result.surface
    assert "-    return a - b" in surface.observed_delta["hunks"]["calc.py"]
    assert "+    return a + b" in surface.observed_delta["hunks"]["calc.py"]
    assert surface.observed_delta["diff_stats"]["calc.py"] == {"added": 1, "removed": 1}
    assert surface.risk_delta["churn"] == {"files_changed": 1, "lines_added": 1, "lines_removed": 1}
    assert "content_diff" in result.capability_level

    statuses = {entry["claim"]: entry["status"] for entry in surface.evidence_delta["claims"]}
    assert statuses == {
        "add() now adds": "anchored",
        "edge cases covered": "contradicted",
        "it is faster": "unanchored",
        "ghost helper added": "contradicted",
    }
    assert surface.risk_delta["unanchored_claims"] == ["it is faster"]

    # A fresh-context checker loses the maker's story but keeps the engine's facts.
    fresh = strip_implementer_report(surface)
    assert "claims" not in fresh.evidence_delta
    assert "reported_touched_files" not in fresh.observed_delta
    assert fresh.observed_delta["authoritative_touched_files"] == ["calc.py"]
    assert "calc.py" in fresh.observed_delta["hunks"]


def test_surface_marks_regressions_and_carries_finding_trail(tmp_path: Path) -> None:
    run, task = _run_and_task(tmp_path)
    (tmp_path / "b.py").write_text("x = 1\n", encoding="utf-8")
    trail = {"root_open": [{"stable_id": "a" * 16, "title": "Original bug x"}], "drift_streak": 1}
    with patch("grind.engine.difference_surface_builder._git_touched_files", return_value=[]):
        result = build_difference_surface(
            cwd=tmp_path,
            run=run,
            task=task,
            iteration=2,
            observed_delta={"source_stage": "acting"},
            validation_results=[
                ValidationExecutionResult(command="pytest tests/test_b.py -q", returncode=1, stdout="", stderr=""),
                ValidationExecutionResult(command="pytest tests/test_new.py -q", returncode=1, stdout="", stderr=""),
            ],
            open_findings=[],
            baseline_snapshot_path=None,
            stop_on_failure=False,
            finding_trail=trail,
            previously_passing_commands=["pytest tests/test_b.py -q"],
        )

    # z broke b: b passed earlier in the run and fails now.  test_new never passed, so it is not a regression.
    assert result.surface.validation_delta["regressions"] == ["pytest tests/test_b.py -q"]
    assert result.surface.risk_delta["regressions"] == ["pytest tests/test_b.py -q"]
    assert result.surface.findings_delta["trail"] == trail


def _proof_workspace(tmp_path: Path) -> tuple[LocalArtifactStore, Path]:
    """calc.add is buggy at baseline; the iteration fixes it and adds tests."""
    artifact_store = LocalArtifactStore(tmp_path / ".grind" / "artifacts")
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add_zero():\n    assert add(1, 0) == 1\n",
        encoding="utf-8",
    )
    baseline = capture_workspace_snapshot(tmp_path, run_id="run_claims", artifact_id="artifact_b", artifact_store=artifact_store)

    (tmp_path / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n", encoding="utf-8"
    )
    (tests_dir / "test_calc.py").write_text(
        "from calc import add\n\n\n"
        "def test_add_zero():\n    # comment-only edits do not count as a changed test\n    assert add(1, 0) == 1\n\n\n"
        "def test_add_fixed():\n    assert add(2, 3) == 5\n\n\n"
        "class TestAdd:\n    def test_passes_on_baseline_too(self):\n        assert add(4, 0) == 4\n",
        encoding="utf-8",
    )
    (tests_dir / "test_mul.py").write_text(
        "from calc import mul\n\n\ndef test_mul():\n    assert mul(2, 3) == 6\n", encoding="utf-8"
    )
    return artifact_store, artifact_store.resolve_path(baseline)


def _build_with_proof(tmp_path: Path, baseline_path: Path, options) -> object:
    run, task = _run_and_task(tmp_path)
    with patch("grind.engine.difference_surface_builder._git_touched_files", return_value=[]):
        return build_difference_surface(
            cwd=tmp_path,
            run=run,
            task=task,
            iteration=1,
            observed_delta={"source_stage": "doing"},
            validation_results=[
                ValidationExecutionResult(command="uv run pytest tests -q", returncode=0, stdout="", stderr="")
            ],
            open_findings=[],
            baseline_snapshot_path=baseline_path,
            stop_on_failure=True,
            test_proof=options,
        )


def test_proof_runs_changed_tests_on_baseline_and_current(tmp_path: Path) -> None:
    from grind.engine.test_proof import TestProofOptions

    _, baseline_path = _proof_workspace(tmp_path)
    result = _build_with_proof(tmp_path, baseline_path, TestProofOptions(timeout_seconds=120))

    proof = result.surface.validation_delta["proof"]
    assert proof["status"] == "completed", proof
    by_id = {entry["node_id"]: entry for entry in proof["tests"]}
    # Unchanged (comment-only) test is not re-proven.
    assert set(by_id) == {
        "tests/test_calc.py::test_add_fixed",
        "tests/test_calc.py::TestAdd::test_passes_on_baseline_too",
        "tests/test_mul.py::test_mul",
    }
    # Fails on the buggy baseline, passes on the fix: proven.
    fixed = by_id["tests/test_calc.py::test_add_fixed"]
    assert fixed["fails_on_baseline"] is True
    assert fixed["passes_on_current"] is True
    assert fixed["proven"] is True
    # Passes on the old code too: proves nothing about this change.
    weak = by_id["tests/test_calc.py::TestAdd::test_passes_on_baseline_too"]
    assert weak["fails_on_baseline"] is False
    assert weak["proven"] is False
    # Cannot even import against the baseline (new symbol) but runs now: a baseline failure.
    mul = by_id["tests/test_mul.py::test_mul"]
    assert mul["baseline_outcome"] == "collection_error"
    assert mul["fails_on_baseline"] is True
    assert mul["proven"] is True

    assert proof["proven_count"] == 2
    assert result.surface.risk_delta["unproven_tests"] == 1
    assert result.surface.risk_delta["unproven_change"] is False
    assert "test_proof" in result.capability_level
    # The proof is an engine fact: a fresh-context checker keeps it.
    from grind.engine.difference_surface_builder import strip_implementer_report

    assert strip_implementer_report(result.surface).validation_delta["proof"] == proof
    # The proof must not leave artifacts in the workspace.
    assert not (tmp_path / ".pytest_cache").exists()


def test_proof_records_runner_error_without_failing(tmp_path: Path) -> None:
    from grind.engine.test_proof import TestProofOptions

    _, baseline_path = _proof_workspace(tmp_path)
    with patch("grind.engine.test_proof._python_for", return_value=str(tmp_path / "no-such-python")):
        result = _build_with_proof(tmp_path, baseline_path, TestProofOptions(timeout_seconds=30))

    proof = result.surface.validation_delta["proof"]
    assert proof["status"] == "completed"
    assert {entry["fails_on_baseline"] for entry in proof["tests"]} == {"error"}
    assert all("could not start pytest" in entry["detail"] for entry in proof["tests"])
    assert result.surface.risk_delta["unproven_tests"] == 3
    # Source changed and nothing was proven.
    assert result.surface.risk_delta["unproven_change"] is True
    assert "test_proof" in result.capability_level


def test_proof_skips_non_pytest_runners_and_respects_max_tests(tmp_path: Path) -> None:
    from grind.engine.test_proof import TestProofOptions

    _, baseline_path = _proof_workspace(tmp_path)
    skipped = _build_with_proof(
        tmp_path, baseline_path, TestProofOptions(validation_commands=["npm test"])
    ).surface.validation_delta["proof"]
    assert skipped["status"] == "skipped"
    assert "pytest" in skipped["reason"]

    with patch("grind.engine.test_proof._python_for", return_value=str(tmp_path / "no-such-python")):
        capped = _build_with_proof(tmp_path, baseline_path, TestProofOptions(max_tests=1)).surface
    assert capped.validation_delta["proof"]["checked_count"] == 1
    assert len(capped.validation_delta["proof"]["not_checked"]) == 2


def test_proof_is_absent_unless_enabled(tmp_path: Path) -> None:
    _, baseline_path = _proof_workspace(tmp_path)
    surface = _build_with_proof(tmp_path, baseline_path, None).surface
    assert "proof" not in surface.validation_delta
    assert "unproven_tests" not in surface.risk_delta


def test_orchestrator_passes_prove_new_tests_config_to_surface(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from grind.config import init_engine_workspace
    from grind.engine.orchestrator import DoStageResponsePayload, MinimalOrchestrator
    from grind.providers import ModelInvocationResult

    init_engine_workspace(tmp_path)
    engine_yaml = tmp_path / ".grind" / "engine.yaml"
    text = engine_yaml.read_text(encoding="utf-8")
    assert "prove_new_tests: false" in text
    engine_yaml.write_text(
        text.replace("prove_new_tests: false", "prove_new_tests: true\n  prove_timeout_seconds: 45\n  prove_max_tests: 7"),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"], stdout='{"plan":"ship it"}', stderr="", returncode=0
        ),
    )
    monkeypatch.setattr(
        MinimalOrchestrator,
        "_run_do_stage",
        lambda self, *, store, run, task, iteration, **kwargs: DoStageResponsePayload(
            touched_files=[], touched_symbols=[], validation_hints=[], claims_made=[], open_uncertainties=[], artifact_refs=[]
        ),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            ValidationExecutionResult(command="uv run pytest tests -q", returncode=0, stdout="", stderr="")
        ],
    )
    captured: dict[str, object] = {}

    def fake_build(**kwargs):
        captured.update(kwargs)
        raise RuntimeError("stop after surface inputs")

    monkeypatch.setattr("grind.engine.orchestrator.build_difference_surface", fake_build)

    orchestrator = MinimalOrchestrator(cwd=tmp_path)
    assert orchestrator.config.validation.prove_new_tests is True
    run_outcome = orchestrator.run(objective="prove it", source_kind=TaskSourceKind.INLINE)
    with pytest.raises(RuntimeError, match="stop after surface inputs"):
        orchestrator.resume(run_id=run_outcome.run_id)

    options = captured["test_proof"]
    assert options.timeout_seconds == 45
    assert options.max_tests == 7
    assert any("pytest" in command for command in options.validation_commands)


def test_checker_and_adjudicator_prompts_explain_test_proof(tmp_path: Path) -> None:
    from grind.engine.evidence_verifier import EvidenceVerificationReport
    from grind.engine.orchestrator import MinimalOrchestrator, SemanticAuditResponsePayload

    _, baseline_path = _proof_workspace(tmp_path)
    surface = _build_with_proof(tmp_path, baseline_path, None).surface
    orchestrator = MinimalOrchestrator(cwd=tmp_path)
    audit = SemanticAuditResponsePayload(
        audit_id="a", capability_level="filesystem", hard_fail=False, blocking_findings=[], advisory_findings=[],
        unsupported_checks=[], artifact_refs=[],
    )
    checker = orchestrator._checker_prompt(objective="fix add", difference_surface=surface, semantic_audit=audit)
    assert "validation_delta.proof" in checker
    assert "passes on the baseline" in checker
    assert "risk_delta.unproven_change" in checker
    adjudicator = orchestrator._adjudicator_prompt(
        objective="fix add",
        findings=[],
        difference_surface=surface,
        semantic_audit=audit,
        evidence_verification=EvidenceVerificationReport.model_construct(),
    )
    assert "a test that passes on the baseline proves nothing" in adjudicator


def test_proof_works_when_cwd_is_relative(tmp_path: Path, monkeypatch) -> None:
    """`grind run --cwd .` hands the engine a relative cwd. The repo's .venv python
    must still be found for the baseline run, which starts in a temp dir."""
    import os
    import stat
    import sys

    from grind.engine.test_proof import TestProofOptions

    _, baseline_path = _proof_workspace(tmp_path)
    venv_python = tmp_path / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    venv_python.chmod(venv_python.stat().st_mode | stat.S_IXUSR)
    monkeypatch.chdir(tmp_path)

    run, task = _run_and_task(tmp_path)
    with patch("grind.engine.difference_surface_builder._git_touched_files", return_value=[]):
        result = build_difference_surface(
            cwd=Path("."),
            run=run,
            task=task,
            iteration=1,
            observed_delta={"source_stage": "doing"},
            validation_results=[
                ValidationExecutionResult(command="uv run pytest tests -q", returncode=0, stdout="", stderr="")
            ],
            open_findings=[],
            baseline_snapshot_path=Path(os.path.relpath(baseline_path, tmp_path)),
            stop_on_failure=True,
            test_proof=TestProofOptions(timeout_seconds=120),
        )

    proof = result.surface.validation_delta["proof"]
    assert proof["status"] == "completed", proof
    assert not [entry for entry in proof["tests"] if entry["fails_on_baseline"] == "error"], proof["tests"]
    assert proof["proven_count"] == 2
