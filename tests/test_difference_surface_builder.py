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
