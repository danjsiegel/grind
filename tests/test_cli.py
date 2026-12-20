from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import yaml

from grind.cli import main
from grind.config import load_engine_config
from grind.models import OperatorActionType
from grind.providers import ModelInvocationError, ModelInvocationResult
from grind.retrieval import LanceDBRetrievalService
from grind.retrieval.embeddings import EmbeddingBatchResult
from grind.state import bootstrap_state_store, open_state_store
from grind.validation import ValidationExecutionResult
from grind.verification.models import (
    ProbeKind,
    ProbeResult,
    ProbeStatus,
    ResolvedIdentity,
    VerificationOverallStatus,
    VerificationReport,
)
from grind.verification.service import DefaultBackendVerifier

from conftest import QUACK_AUTOSTART_MODULES


def _model_response_for_prompt(prompt: str) -> ModelInvocationResult:
    if prompt.startswith("You are planning a grind task"):
        return ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        )
    if prompt.startswith("You are the do stage implementer"):
        return ModelInvocationResult(
            command=["fake-implementer", "do"],
            stdout=(
                '{"touched_files":["src/grind/engine/orchestrator.py"],'
                '"touched_symbols":["MinimalOrchestrator.resume"],'
                '"validation_hints":[{"command":"uv run pytest tests -q","reason":"workflow changed"}],'
                '"claims_made":[{"claim":"resume now dispatches the implementer","evidence":"doing stage executed"}],'
                '"open_uncertainties":[],"artifact_refs":[]}'
            ),
            stderr="",
            returncode=0,
        )
    if prompt.startswith("You are the act stage implementer"):
        finding_id = prompt.split("finding_id: ", 1)[1].split("\n", 1)[0]
        return ModelInvocationResult(
            command=["fake-implementer", "act"],
            stdout=(
                '{"triage":[{' 
                f'"finding_id":"{finding_id}","action":"fixed","justification":"Applied the requested fix.",'
                '"fix_artifact_id":null,"requested_validation_ids":[]}],'
                '"remaining_open_issues":[],"new_uncertainties":[]}'
            ),
            stderr="",
            returncode=0,
        )
    if prompt.startswith("You are the checker stage"):
        return ModelInvocationResult(
            command=["fake-checker"],
            stdout='{"summary":"no issues","findings":[]}',
            stderr="",
            returncode=0,
        )
    if prompt.startswith("You are the adjudicator stage"):
        return ModelInvocationResult(
            command=["fake-adjudicator"],
            stdout='{"summary":"no dispositions needed","dispositions":[]}',
            stderr="",
            returncode=0,
        )
    raise AssertionError(f"unexpected prompt: {prompt}")


def _validation_result(
    commands: list[list[str]],
    *,
    returncode: int,
    stdout: str,
    stderr: str,
) -> ValidationExecutionResult:
    return ValidationExecutionResult(
        command=" ".join(commands[0]),
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_verify_backend_json_output(monkeypatch, capsys) -> None:
    report = VerificationReport(
        backend="github_cli",
        role="planner",
        resolved_identity=ResolvedIdentity(provider="github_cli", model="gpt-5.4"),
        overall_status=VerificationOverallStatus.PASSED,
        probes=[
            ProbeResult(
                probe_id="github_cli.auth_status",
                backend="github_cli",
                kind=ProbeKind.AUTH,
                required=True,
                status=ProbeStatus.PASSED,
                status_reason="active host entry present",
            )
        ],
    )

    monkeypatch.setattr(DefaultBackendVerifier, "verify", lambda self, request: report)

    exit_code = main([
        "verify-backend",
        "--backend",
        "github_cli",
        "--model",
        "gpt-5.4",
        "--json",
    ])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 0
    assert payload["overall_status"] == "passed"
    assert payload["probes"][0]["probe_id"] == "github_cli.auth_status"


def test_verify_backend_kilo_cli_exits_zero_for_passing_report(monkeypatch, capsys) -> None:
    report = VerificationReport(
        backend="kilo_cli",
        role=None,
        resolved_identity=ResolvedIdentity(provider="kilo_cli", model="kilo/anthropic/claude-sonnet-4.6"),
        overall_status=VerificationOverallStatus.PASSED,
        probes=[
            ProbeResult(
                probe_id="kilo_cli.auth_list",
                backend="kilo_cli",
                kind=ProbeKind.AUTH,
                required=True,
                status=ProbeStatus.PASSED,
                status_reason="credential sources were listed",
            )
        ],
    )

    monkeypatch.setattr(DefaultBackendVerifier, "verify", lambda self, request: report)

    exit_code = main([
        "verify-backend",
        "--backend",
        "kilo_cli",
        "--model",
        "kilo/anthropic/claude-sonnet-4.6",
        "--json",
    ])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 0
    assert payload["overall_status"] == "passed"
    assert payload["backend"] == "kilo_cli"
    assert payload["probes"][0]["probe_id"] == "kilo_cli.auth_list"


def test_init_writes_default_engine_yaml(tmp_path: Path, capsys) -> None:
    exit_code = main(["init", "--cwd", str(tmp_path)])

    config_path = tmp_path / ".grind" / "engine.yaml"
    database_path = tmp_path / ".grind" / "state" / "grind.duckdb"
    content = config_path.read_text(encoding="utf-8")
    captured = capsys.readouterr()

    assert exit_code == 0
    assert config_path.exists()
    assert database_path.exists()
    assert "path: .grind/state/grind.duckdb" in content
    assert "root: .grind/artifacts" in content
    assert "enabled: true" in content
    assert "path: .grind/state/lancedb" in content
    assert "keep_last_terminal_runs:" in content
    assert "validation:" in content
    assert "schema version: 9" in captured.out


def test_init_refuses_to_overwrite_existing_config(tmp_path: Path, capsys) -> None:
    config_dir = tmp_path / ".grind"
    config_dir.mkdir(parents=True)
    (config_dir / "engine.yaml").write_text("models: {}\n", encoding="utf-8")

    exit_code = main(["init", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "configuration already exists" in captured.err


def test_run_uses_default_engine_config_when_missing(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert (tmp_path / ".grind" / "state" / "grind.duckdb").exists()
    assert "run_id:" in captured.out
    assert "status: awaiting_operator" in captured.out


def test_run_plain_text_surfaces_plan_review_guidance(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "status: awaiting_operator" in captured.out
    assert "Gate: PLAN REVIEW" in captured.out
    assert "Plan brief:" in captured.out
    assert ".grind/artifacts/" in captured.out
    assert "approve:" in captured.out
    assert "reject:" in captured.out
    assert "resume:" in captured.out


def test_run_json_includes_plan_review_hold_context(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["hold_type"] == "plan_review"
    assert payload["hold_reason"] == "awaiting operator review of planner output"
    assert payload["hold_context"]["plan_artifact_id"] is not None
    assert payload["hold_context"]["response_artifact_id"] is not None
    assert payload["review_paths"]["plan"].endswith(".md")
    assert payload["review_paths"]["planner_response"].endswith(".md")

    plan_review = Path(payload["review_paths"]["plan"]).read_text()
    planner_response = Path(payload["review_paths"]["planner_response"]).read_text()

    assert "# Plan Review" in plan_review
    assert "## Objective" in plan_review
    assert "## Proposed Plan" in plan_review
    assert "review this objective" in plan_review
    assert planner_response.strip() == "review this objective"


def test_run_json_strips_transcript_noise_from_plan_review(tmp_path: Path, monkeypatch, capsys) -> None:
    noisy_response = """
You are planning a grind task. Produce a concise actionable plan for the operator review stage.

Let me inspect the repo.
Here is the operator review plan:

## Actual Plan

1. Run the focused phase-2 tests.
2. If green, run the full suite.
3. Stop on the first failing validation.

## Operator Actions

- Approve to continue.

Now I have all the context I need.
Could you provide the next thinking that needs to be rewritten?
""".strip()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout=noisy_response,
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0

    plan_review = Path(payload["review_paths"]["plan"]).read_text()
    planner_response = Path(payload["review_paths"]["planner_response"]).read_text()

    assert "## Actual Plan" in plan_review
    assert "Run the focused phase-2 tests" in plan_review
    assert "Could you provide the next thinking" not in plan_review
    assert "Here is the operator review plan:" not in plan_review
    assert planner_response.strip().startswith("## Actual Plan")
    assert "Could you provide the next thinking" not in planner_response


def test_run_json_prefers_embedded_plan_payload_over_transcript(tmp_path: Path, monkeypatch, capsys) -> None:
    plan = """## Phase 2 Implementation Plan

### Step 1
Verify the Phase 2 seams against the live code.

```bash
uv run pytest tests/test_phase2_seams.py -q
```

### Step 2
Only continue if validation stays green.
"""
    noisy_response = (
        "# Kepler Context\n\n"
        "Use this skill when the task needs more than the always-on repo instructions.\n\n"
        "Let me inspect the live repo first.\n\n"
        "```json\n"
        f"{json.dumps({'plan': plan})}\n"
        "```\n\n"
        "Now I have enough context to keep thinking out loud.\n"
    )

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout=noisy_response,
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0

    plan_review = Path(payload["review_paths"]["plan"]).read_text()
    planner_response = Path(payload["review_paths"]["planner_response"]).read_text()

    assert "## Phase 2 Implementation Plan" in plan_review
    assert "uv run pytest tests/test_phase2_seams.py -q" in plan_review
    assert "# Kepler Context" not in plan_review
    assert "Now I have enough context" not in plan_review
    assert planner_response.strip() == plan.strip()


def test_run_json_rejects_transcript_code_dump_as_plan(tmp_path: Path, monkeypatch, capsys) -> None:
    noisy_response = """
"):
167:         if marker in cleaned:
168:             cleaned = cleaned.split(marker, 1)[1].strip()
169:
170:     lines = cleaned.splitlines()
171:     first_heading = next((index for index, line in enumerate(lines) if line.startswith(\"#\")), None)
172:     if first_heading is not None:
173:         cleaned = \"\\n\".join(lines[first_heading:]).strip()
174:
175:     cut_markers = (
176:         \"\\n## Operator Actions\",
177:         \"\\nNow I have all the context I need.\",
178:         \"\\nI notice the current rewritten thinking\",
179:         \"\\nCould you provide the next thinking\",
180:     )
181:     cut_at = len(cleaned)
182:     for marker in cut_markers:
183:         index = cleaned.find(marker)
184:         if index != -1:
185:             cut_at = min(cut_at, index)
186:     return cleaned[:cut_at].strip()
""".strip()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout=noisy_response,
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0

    plan_review = Path(payload["review_paths"]["plan"]).read_text()
    planner_response = Path(payload["review_paths"]["planner_response"]).read_text()

    assert "Planner returned no reviewable text." in plan_review
    assert planner_response.strip() == "Planner returned no reviewable text."


def test_prune_removes_old_terminal_runs_and_artifacts(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    run_ids: list[str] = []
    for _ in range(3):
        run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
        run_payload = json.loads(capsys.readouterr().out)
        assert run_exit == 0
        run_ids.append(run_payload["run_id"])
        abort_exit = main(["abort", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
        assert abort_exit == 0
        capsys.readouterr()

    prune_exit = main(["prune", "--cwd", str(tmp_path), "--keep-last", "1", "--json"])
    prune_payload = json.loads(capsys.readouterr().out)

    assert prune_exit == 0
    assert prune_payload["runs_pruned"] == 2
    assert len(prune_payload["run_ids"]) == 2
    assert prune_payload["retrieval_documents_pruned"] >= 0

    database_path = tmp_path / ".grind" / "state" / "grind.duckdb"
    with open_state_store(database_path) as store:
        assert store.runs.get(run_ids[2]) is not None
        assert store.runs.get(run_ids[0]) is None
        assert store.runs.get(run_ids[1]) is None
        latest_artifacts = store.artifacts.list_by_run(run_ids[2])

    assert not (tmp_path / ".grind" / "artifacts" / run_ids[0]).exists()
    assert not (tmp_path / ".grind" / "artifacts" / run_ids[1]).exists()
    assert latest_artifacts
    assert all((tmp_path / ".grind" / "artifacts" / artifact.path).exists() for artifact in latest_artifacts)
    assert all(artifact.path.startswith(f"{run_ids[2]}/") for artifact in latest_artifacts)


def test_auto_prune_keeps_only_configured_terminal_runs(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    config_path = tmp_path / ".grind" / "engine.yaml"
    config_data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config_data["retention"]["mode"] = "auto"
    config_data["retention"]["keep_last_terminal_runs"] = 1
    config_path.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    run_ids: list[str] = []
    last_abort_payload: dict[str, object] | None = None
    for _ in range(3):
        run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
        run_payload = json.loads(capsys.readouterr().out)
        assert run_exit == 0
        run_ids.append(run_payload["run_id"])

        abort_exit = main(["abort", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
        last_abort_payload = json.loads(capsys.readouterr().out)
        assert abort_exit == 0

    assert last_abort_payload is not None
    assert last_abort_payload["auto_prune"]["runs_pruned"] == 1

    database_path = tmp_path / ".grind" / "state" / "grind.duckdb"
    with open_state_store(database_path) as store:
        assert store.runs.get(run_ids[2]) is not None
        assert store.runs.get(run_ids[0]) is None
        assert store.runs.get(run_ids[1]) is None
        latest_artifacts = store.artifacts.list_by_run(run_ids[2])

    assert not (tmp_path / ".grind" / "artifacts" / run_ids[0]).exists()
    assert not (tmp_path / ".grind" / "artifacts" / run_ids[1]).exists()
    assert latest_artifacts
    assert all((tmp_path / ".grind" / "artifacts" / artifact.path).exists() for artifact in latest_artifacts)
    assert all(artifact.path.startswith(f"{run_ids[2]}/") for artifact in latest_artifacts)


def test_auto_prune_skips_quack_transport_delete_failures(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    config_path = tmp_path / ".grind" / "engine.yaml"
    config_data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config_data["retention"]["mode"] = "auto"
    config_data["retention"]["keep_last_terminal_runs"] = 1
    config_data["state"]["db_uri"] = "quack:localhost"
    config_path.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")

    remote_path = tmp_path / "remote.duckdb"
    bootstrap_state_store(remote_path, db_uri=str(remote_path))
    monkeypatch.setenv("GRIND_DB_TOKEN", "test-token")
    for module in QUACK_AUTOSTART_MODULES:
        monkeypatch.setattr(f"{module}.ensure_local_quack_server", lambda path, uri: "test-token")
    monkeypatch.setattr(
        "grind.state.store.quack_connect",
        lambda uri, token, **kw: __import__("duckdb").connect(str(remote_path)),
    )

    monkeypatch.setattr(
        "grind.cli._terminal_run_ids_to_prune",
        lambda **kwargs: ["run_old"],
    )
    monkeypatch.setattr(
        "grind.cli._prune_run_ids",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("quack delete broke")),
    )

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)

    assert run_exit == 0
    assert run_payload["auto_prune"]["skipped"] is True
    assert "auto-prune skipped for Quack transport" in run_payload["auto_prune"]["reason"]


def test_prune_removes_retrieval_documents_for_pruned_runs(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    run_ids: list[str] = []
    for _ in range(2):
        run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
        run_payload = json.loads(capsys.readouterr().out)
        assert run_exit == 0
        run_ids.append(run_payload["run_id"])

        abort_exit = main(["abort", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
        assert abort_exit == 0
        capsys.readouterr()

    config = load_engine_config(tmp_path / ".grind" / "engine.yaml")
    retrieval_service = LanceDBRetrievalService(cwd=tmp_path, config=config)

    before = retrieval_service.collection_stats(run_id=run_ids[0])
    assert before.get("run_summaries", 0) > 0

    prune_exit = main(["prune", "--cwd", str(tmp_path), "--keep-last", "1", "--json"])
    prune_payload = json.loads(capsys.readouterr().out)

    assert prune_exit == 0
    assert prune_payload["retrieval_documents_pruned"] > 0

    after_pruned = retrieval_service.collection_stats(run_id=run_ids[0])
    after_kept = retrieval_service.collection_stats(run_id=run_ids[1])

    assert after_pruned.get("run_summaries", 0) == 0
    assert after_kept.get("run_summaries", 0) > 0


def test_cleanup_artifacts_prunes_orphans_without_rewriting_db_paths(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    database_path = tmp_path / ".grind" / "state" / "grind.duckdb"
    artifacts_root = tmp_path / ".grind" / "artifacts"
    with open_state_store(database_path) as store:
        artifact = store.artifacts.list_by_run(run_payload["run_id"])[0]
    orphan_path = artifacts_root / "run_legacy" / "orphan.txt"
    orphan_path.parent.mkdir(parents=True, exist_ok=True)
    orphan_path.write_text("orphan\n", encoding="utf-8")

    exit_code = main(["cleanup-artifacts", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["orphan_files_deleted"] >= 1

    with open_state_store(database_path) as store:
        updated = store.artifacts.get(artifact.artifact_id)

    assert updated is not None
    assert updated.path == artifact.path
    assert (artifacts_root / updated.path).exists()
    assert not orphan_path.exists()
    assert not orphan_path.parent.exists()


def test_run_creates_stored_run_with_real_planner_adapter(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    objective_file = tmp_path / "handoff.md"
    objective_file.write_text("Kepler v1.1 handoff objective\n", encoding="utf-8")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner", "--json"],
            stdout='{"plan":"review this objective"}',
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main([
        "run",
        "--cwd",
        str(tmp_path),
        "--objective-file",
        str(objective_file),
        "--json",
    ])

    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert exit_code == 0
    assert payload["final_state"] == "awaiting_operator"
    assert Path(payload["database_path"]).exists()

    with open_state_store(Path(payload["database_path"])) as store:
        run = store.runs.get(payload["run_id"])
        tasks = store.tasks.list_by_run(payload["run_id"])
        stages = store.stages.list_by_run(payload["run_id"])
        transitions = store.transitions.list_by_run(payload["run_id"])
        artifacts = store.artifacts.list_by_run(payload["run_id"])
        checkpoints = store.checkpoints.list_by_run(payload["run_id"])

    assert run is not None
    assert run.state.value == "awaiting_operator"
    assert len(tasks) == 1
    assert len(stages) == 1
    assert len(transitions) == 3
    assert len(artifacts) == 4
    assert len(checkpoints) == 1


def test_resume_status_findings_and_restore_checkpoint(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    tracked_file = tmp_path / "tracked.txt"
    tracked_file.write_text("baseline\n", encoding="utf-8")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    tracked_file.write_text("changed\n", encoding="utf-8")

    restore_exit = main([
        "restore-checkpoint",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    restore_payload = json.loads(capsys.readouterr().out)

    assert restore_exit == 0
    assert restore_payload["checkpoint_id"] == run_payload["checkpoint_id"]
    assert tracked_file.read_text(encoding="utf-8") == "baseline\n"

    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=1, stdout="", stderr="tests failed")
        ],
    )

    resume_exit = main([
        "resume",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"

    status_exit = main(["status", "--run-id", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    status_payload = json.loads(capsys.readouterr().out)

    assert status_exit == 0
    assert status_payload["state"] == "awaiting_operator"
    assert status_payload["finding_count"] == 1
    assert status_payload["validation_count"] == 1

    with open_state_store(Path(run_payload["database_path"])) as store:
        stages = store.stages.list_by_run(run_payload["run_id"])

    assert [stage.stage_name for stage in stages] == ["planning", "doing", "validation", "semantic_auditing"]

    findings_exit = main(["findings", "--run-id", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    findings_payload = json.loads(capsys.readouterr().out)

    assert findings_exit == 0
    assert len(findings_payload) == 1
    assert findings_payload[0]["severity"] == "high"
    assert "Validation failed" in findings_payload[0]["title"]


def test_resume_can_complete_when_validation_passes(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "completed"

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
        validations = store.validations.list_by_run(run_payload["run_id"])
        actions = store.operator_actions.list_by_run(run_payload["run_id"])
        stages = store.stages.list_by_run(run_payload["run_id"])
        artifacts = store.artifacts.list_by_run(run_payload["run_id"])

    assert run is not None
    assert run.state.value == "completed"
    assert len(validations) == 1
    assert [stage.stage_name for stage in stages] == [
        "planning",
        "doing",
        "validation",
        "semantic_auditing",
        "checking",
        "adjudicating",
    ]
    assert "difference_surface" in [artifact.artifact_type for artifact in artifacts]
    assert "semantic_audit_report" in [artifact.artifact_type for artifact in artifacts]
    assert [action.action_type for action in actions] == [OperatorActionType.RESUME]


def test_retrieval_index_search_and_report(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / "README.md").write_text("Workspace docs mention ship it architecture.\n", encoding="utf-8")
    (tmp_path / ".local" / "specs").mkdir(parents=True)
    (tmp_path / ".local" / "specs" / "product.md").write_text(
        "Specification guidance keeps ship it rollout deterministic.\n",
        encoding="utf-8",
    )
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    assert resume_exit == 0
    capsys.readouterr()

    inspect_exit = main([
        "inspect",
        "retrieval_queue",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    inspect_payload = json.loads(capsys.readouterr().out)

    assert inspect_exit == 0
    assert inspect_payload["retrieval_queue"]
    assert inspect_payload["retrieval_queue"][0]["queue_status"] == "completed"

    search_exit = main([
        "retrieval-search",
        "ship it architecture",
        "--collection",
        "docs_chunks",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    search_payload = json.loads(capsys.readouterr().out)

    assert search_exit == 0
    assert search_payload["results"]
    assert search_payload["results"][0]["collection"] == "docs_chunks"
    assert search_payload["collection_readiness"]["docs_chunks"]["state"] == "ready"

    spec_search_exit = main([
        "retrieval-search",
        "deterministic rollout guidance",
        "--collection",
        "spec_chunks",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    spec_search_payload = json.loads(capsys.readouterr().out)

    assert spec_search_exit == 0
    assert spec_search_payload["results"]
    assert spec_search_payload["results"][0]["collection"] == "spec_chunks"

    report_exit = main([
        "report",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    report_payload = json.loads(capsys.readouterr().out)

    assert report_exit == 0
    assert report_payload["retrieval"]["documents_by_collection"]
    assert report_payload["retrieval"]["documents_by_collection"]["docs_chunks"] > 0
    assert report_payload["retrieval"]["documents_by_collection"]["spec_chunks"] > 0
    assert report_payload["retrieval"]["readiness_by_collection"]["docs_chunks"]["state"] == "ready"
    assert report_payload["model_calls"]["total"] == 4

    index_exit = main([
        "retrieval-index",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    index_payload = json.loads(capsys.readouterr().out)

    assert index_exit == 0
    assert index_payload["indexed_collections"]["docs_chunks"] > 0


def test_retrieval_search_uses_hybrid_local_fallback_without_model(tmp_path: Path, monkeypatch, capsys) -> None:
    (tmp_path / "README.md").write_text("Kepler rollout review notes live here.\n", encoding="utf-8")
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    monkeypatch.setattr(
        "grind.retrieval.embeddings.ProviderEmbeddingAdapter.embed_texts",
        lambda self, texts: EmbeddingBatchResult(
            vectors=[[0.0] * self.config.embedding_dimensions for _ in texts],
            backend="hash-fallback",
            model=self.config.embedding_model,
        ),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    assert resume_exit == 0
    capsys.readouterr()

    search_exit = main([
        "retrieval-search",
        "rollout review notes",
        "--collection",
        "docs_chunks",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    search_payload = json.loads(capsys.readouterr().out)

    assert search_exit == 0
    assert search_payload["search_strategy"] == "hybrid_hash_lexical"
    assert search_payload["results"]
    assert search_payload["results"][0]["collection"] == "docs_chunks"
    assert "rollout review notes" in search_payload["results"][0]["chunk_text"].lower()


def test_retrieval_search_exposes_queued_count_when_index_has_pending_work(tmp_path: Path, monkeypatch, capsys) -> None:
    """Spec §7.3: search must expose queued_count > 0 when retrieval_index_queue has pending items."""
    from grind.config import load_engine_config
    from grind.models import RetrievalQueueRecord
    from grind.retrieval import LanceDBRetrievalService
    from grind.state import bootstrap_state_store, open_state_store
    import secrets as _secrets

    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    config = load_engine_config(tmp_path / ".grind" / "engine.yaml")
    db_path = config.state_path(tmp_path)
    bootstrap_state_store(db_path)

    # Seed an artifact and a pending retrieval queue entry.
    with open_state_store(db_path) as store:
        store.connection.execute(
            """
            INSERT INTO runs (run_id, repo_path, policy_pack_path, policy_schema_ver,
                              created_at, updated_at, state, requested_objective, operator_status,
                              iteration_count, max_iterations, total_cost_usd)
            VALUES ('run_stale_test', '/r', '/p', '1',
                    '2026-01-01', '2026-01-01', 'completed', 'stale test', 'none', 1, 3, 0)
            """
        )
        store.connection.execute(
            """
            INSERT INTO artifacts (artifact_id, run_id, artifact_type, path, checksum, created_at)
            VALUES ('art_stale_01', 'run_stale_test', 'planning_response', 'run_stale_test/art.md', 'abc', '2026-01-01')
            """
        )
        store.retrieval_queue.create(
            RetrievalQueueRecord(
                queue_id=f"q_{_secrets.token_hex(4)}",
                run_id="run_stale_test",
                artifact_id="art_stale_01",
                collection="run_summaries",
                queue_status="pending",
            )
        )

    monkeypatch.setattr(
        "grind.retrieval.embeddings.ProviderEmbeddingAdapter.embed_texts",
        lambda self, texts: EmbeddingBatchResult(
            vectors=[[0.0] * self.config.embedding_dimensions for _ in texts],
            backend="hash-fallback",
            model=self.config.embedding_model,
        ),
    )

    retrieval_service = LanceDBRetrievalService(cwd=tmp_path, config=config)
    result = retrieval_service.search(query="stale index test")

    assert result["queued_count"] == 1, f"expected queued_count=1, got {result['queued_count']}"
    # Any ready collections should be marked stale when there is pending queue work.
    for col, readiness in result["collection_readiness"].items():
        assert readiness["state"] != "ready", (
            f"collection {col!r} reported 'ready' despite pending queue items"
        )


def test_debrief_writes_session_markdown_and_returns_metadata(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    debrief_exit = main([
        "debrief",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert debrief_exit == 0
    assert payload["run_id"] == run_payload["run_id"]
    assert "session_file" in payload
    assert payload["state"] == "awaiting_operator"
    assert payload["finding_count"] == 0

    session_file = Path(payload["session_file"])
    assert session_file.exists()
    content = session_file.read_text(encoding="utf-8")
    assert "# Session Debrief" in content
    assert run_payload["run_id"] in content
    assert "ship it" in content
    assert "## Findings" in content
    assert "## Operator decisions" in content


def test_debrief_plain_text_output_shows_summary(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    debrief_exit = main([
        "debrief",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
    ])
    captured = capsys.readouterr()

    assert debrief_exit == 0
    assert "session_file:" in captured.out
    assert "run_id:" in captured.out
    assert "findings:" in captured.out


def test_retrieval_search_falls_back_to_lexical_when_collection_embeddings_are_incompatible(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    (tmp_path / "README.md").write_text("Rollout notes for lexical fallback live here.\n", encoding="utf-8")
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    monkeypatch.setattr(
        "grind.retrieval.embeddings.ProviderEmbeddingAdapter.embed_texts",
        lambda self, texts: EmbeddingBatchResult(
            vectors=[[1.0] * self.config.embedding_dimensions for _ in texts],
            backend="openai",
            model=self.config.embedding_model,
        ),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    assert resume_exit == 0
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.retrieval.embeddings.ProviderEmbeddingAdapter.embed_texts",
        lambda self, texts: EmbeddingBatchResult(
            vectors=[[0.0] * self.config.embedding_dimensions for _ in texts],
            backend="hash-fallback",
            model=self.config.embedding_model,
        ),
    )

    search_exit = main([
        "retrieval-search",
        "lexical fallback",
        "--collection",
        "docs_chunks",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    search_payload = json.loads(capsys.readouterr().out)

    assert search_exit == 0
    assert search_payload["collection_readiness"]["docs_chunks"]["state"] == "incompatible"
    assert search_payload["collection_readiness"]["docs_chunks"]["search_strategy"] == "lexical"
    assert search_payload["results"]
    assert "lexical fallback" in search_payload["results"][0]["chunk_text"].lower()


def test_resume_runs_act_stage_before_returning_to_hold_on_persistent_blockers(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    checker_calls = {"count": 0}

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(
                command=["fake-planner"],
                stdout='{"plan":"ship it"}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["tests/test_cli.py"],"touched_symbols":["test"],'
                    '"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the act stage implementer"):
            finding_id = prompt.split("finding_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-implementer", "act"],
                stdout=(
                    '{"triage":[{' 
                    f'"finding_id":"{finding_id}","action":"fixed","justification":"Added the requested coverage.",'
                    '"fix_artifact_id":null,"requested_validation_ids":[]}],'
                    '"remaining_open_issues":[],"new_uncertainties":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            checker_calls["count"] += 1
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout=(
                    '{"summary":"one blocker","findings":[{"title":"Missing regression coverage",'
                    '"severity":"high","confidence":"proven","category":"test_coverage",'
                    '"rationale":"Critical regression path has no test coverage.",'
                    '"exact_fix_action":"Add a regression test for the failing path.",'
                    '"file_path":"tests/test_cli.py","primary_symbol":"test_resume_can_complete_when_validation_passes",'
                    '"line_range":"1-10"}]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            stable_id = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"blocker confirmed","dispositions":[{' 
                    f'"stable_id":"{stable_id}","decision":"open","justification":"Blocking until coverage is added."' 
                    '}]}'
                ),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
        findings = store.findings.list_by_run(run_payload["run_id"])
        dispositions = store.dispositions.list_by_run(run_payload["run_id"])
        checkpoints = store.checkpoints.list_by_run(run_payload["run_id"])
        stages = store.stages.list_by_run(run_payload["run_id"])

    assert run is not None
    assert run.state.value == "awaiting_operator"
    assert checker_calls["count"] == 2
    assert len(findings) == 2
    assert any(finding.status.value == "open" for finding in findings)
    assert all(finding.adjudicated is True for finding in findings)
    assert len(dispositions) == 2
    assert checkpoints[0].checkpoint_kind.value == "task_baseline"
    assert checkpoints[1].checkpoint_kind.value == "pre_act"
    assert [stage.stage_name for stage in stages] == [
        "planning",
        "doing",
        "validation",
        "semantic_auditing",
        "checking",
        "adjudicating",
        "acting",
        "validation",
        "semantic_auditing",
        "checking",
        "adjudicating",
    ]


def test_resume_persists_evidence_verification_for_checker_citations(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(
                command=["fake-planner"],
                stdout='{"plan":"ship it"}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["src/grind/engine/orchestrator.py"],'
                    '"touched_symbols":["MinimalOrchestrator.resume"],'
                    '"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout=(
                    '{"summary":"bad citation","findings":[{"title":"Bogus file citation",'
                    '"severity":"high","confidence":"likely","category":"unsupported_claim",'
                    '"rationale":"Checker cited a file that does not exist.",'
                    '"exact_fix_action":"Verify the cited file before acting.",'
                    '"file_path":"src/does_not_exist.py","primary_symbol":"ghost_symbol",'
                    '"line_range":"99-100"}]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            assert '"status": "failed"' in prompt
            assert 'src/does_not_exist.py' in prompt
            stable_id = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"citation failure confirmed","dispositions":[{' 
                    f'"stable_id":"{stable_id}","decision":"rejected","justification":"The verification report shows the citation failed."'
                    '}]}'
                ),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "completed"

    with open_state_store(Path(run_payload["database_path"])) as store:
        artifacts = store.artifacts.list_by_run(run_payload["run_id"])

    verification_artifact = next(
        artifact for artifact in artifacts if artifact.artifact_type == "evidence_verification_report"
    )
    verification_payload = json.loads(
        (Path(run_payload["artifacts_root"]) / verification_artifact.path).read_text(encoding="utf-8")
    )

    assert verification_payload["findings"][0]["status"] == "failed"
    assert verification_payload["findings"][0]["checks"][0]["check"] == "file_path"


def test_approve_sets_operator_status_and_patches_limits(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    approve_exit = main([
        "approve",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--max-iterations",
        "5",
        "--budget-limit-usd",
        "12.50",
        "--json",
    ])
    approve_payload = json.loads(capsys.readouterr().out)

    assert approve_exit == 0
    assert approve_payload["operator_status"] == "approved"
    assert approve_payload["max_iterations"] == 5
    assert Decimal(approve_payload["budget_limit_usd"]) == Decimal("12.50")

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
        actions = store.operator_actions.list_by_run(run_payload["run_id"])

    assert run is not None
    assert run.operator_status.value == "approved"
    assert run.max_iterations == 5
    assert run.budget_limit_usd == Decimal("12.50")
    assert [action.action_type for action in actions] == [OperatorActionType.APPROVE]


def test_abort_transitions_run_to_aborted(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    abort_exit = main(["abort", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    abort_payload = json.loads(capsys.readouterr().out)

    assert abort_exit == 0
    assert abort_payload["state"] == "aborted"

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
        actions = store.operator_actions.list_by_run(run_payload["run_id"])

    assert run is not None
    assert run.state.value == "aborted"
    assert [action.action_type for action in actions] == [OperatorActionType.ABORT]


def test_hold_reason_returns_current_operator_hold_reason(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)

    assert run_exit == 0

    hold_reason_exit = main([
        "hold-reason",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    hold_reason_payload = json.loads(capsys.readouterr().out)

    assert hold_reason_exit == 0
    assert hold_reason_payload["state"] == "awaiting_operator"
    assert hold_reason_payload["hold_type"] == "plan_review"
    assert hold_reason_payload["hold_reason"] == "awaiting operator review of planner output"
    assert hold_reason_payload["hold_context"]["planning_stage_id"] is not None
    assert hold_reason_payload["review_paths"]["plan"].endswith(".md")
    assert hold_reason_payload["review_paths"]["planner_response"].endswith(".md")


def test_hold_reason_plain_text_surfaces_review_paths(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)

    assert run_exit == 0

    hold_reason_exit = main([
        "hold-reason",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
    ])
    captured = capsys.readouterr()

    assert hold_reason_exit == 0
    assert "Gate: PLAN REVIEW" in captured.out
    assert "Run: " in captured.out
    assert "Plan brief:" in captured.out
    assert ".grind/artifacts/" in captured.out
    assert "approve:" in captured.out
    assert "reject:" in captured.out
    assert "resume:" in captured.out


def test_reject_replans_and_returns_to_plan_review_hold(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    calls = {"planner": 0}

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            calls["planner"] += 1
            return ModelInvocationResult(
                command=["fake-planner", str(calls["planner"])],
                stdout=json.dumps({"plan": f"ship it {calls['planner']}"}),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    reject_exit = main(["reject", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    reject_payload = json.loads(capsys.readouterr().out)

    assert reject_exit == 0
    assert reject_payload["state"] == "awaiting_operator"
    assert reject_payload["hold_type"] == "plan_review"
    assert reject_payload["hold_context"]["replan"] is True

    with open_state_store(Path(run_payload["database_path"])) as store:
        stages = store.stages.list_by_run(run_payload["run_id"])
        actions = store.operator_actions.list_by_run(run_payload["run_id"])

    assert len([stage for stage in stages if stage.stage_name == "planning"]) == 2
    assert [action.action_type for action in actions] == [OperatorActionType.REJECT]


def test_resume_persists_model_calls_and_exposes_them_via_inspect(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    def model_response(prompt: str) -> ModelInvocationResult:
        response = _model_response_for_prompt(prompt)
        return ModelInvocationResult(
            command=response.command,
            stdout=response.stdout,
            stderr=response.stderr,
            returncode=response.returncode,
            estimated_cost_usd=Decimal("0.05"),
            input_tokens=100,
            output_tokens=20,
            provider_metadata={"reported_model": "fake", "input_tokens": 100, "output_tokens": 20, "estimated_cost_usd": Decimal("0.05")},
        )

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)
    assert resume_exit == 0
    assert resume_payload["final_state"] == "completed"

    inspect_exit = main([
        "inspect",
        "model_calls",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    inspect_payload = json.loads(capsys.readouterr().out)

    assert inspect_exit == 0
    assert len(inspect_payload["model_calls"]) == 4
    assert inspect_payload["model_calls"][0]["input_tokens"] == 100
    assert Decimal(inspect_payload["model_calls"][0]["estimated_cost_usd"]) == Decimal("0.05")


def test_semantic_hard_fail_persists_records_before_checker(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["fake-planner"], stdout='{"plan":"ship it"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer"):
            (tmp_path / "surprise.txt").write_text("semantic drift\n", encoding="utf-8")
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout='{"touched_files":[],"touched_symbols":[],"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}',
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    approve_exit = main([
        "approve",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--max-iterations",
        "1",
        "--json",
    ])
    assert approve_exit == 0
    capsys.readouterr()

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"

    with open_state_store(Path(run_payload["database_path"])) as store:
        semantic_audits = store.semantic_audits.list_by_run(run_payload["run_id"])
        findings = store.findings.list_by_run(run_payload["run_id"])
        dispositions = store.dispositions.list_by_run(run_payload["run_id"])
        stages = store.stages.list_by_run(run_payload["run_id"])

    assert semantic_audits[0].hard_fail is True
    assert any(disposition.decided_by.value == "engine" for disposition in dispositions)
    assert any(finding.category.value == "scope_violation" for finding in findings)
    assert "checking" not in [stage.stage_name for stage in stages]


def test_consensus_split_persists_panel_votes_and_holds_run(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    engine_config = tmp_path / ".grind" / "engine.yaml"
    engine_config.write_text(
        engine_config.read_text(encoding="utf-8").replace("consensus_enabled: false", "consensus_enabled: true"),
        encoding="utf-8",
    )

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["fake-planner"], stdout='{"plan":"ship it"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout='{"touched_files":["tests/test_cli.py"],"touched_symbols":[],"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout=(
                    '{"summary":"one blocker","findings":[{"title":"Missing regression coverage",'
                    '"severity":"high","confidence":"proven","category":"test_coverage",'
                    '"rationale":"Critical regression path has no test coverage.",'
                    '"exact_fix_action":"Add a regression test for the failing path.",'
                    '"file_path":"tests/test_cli.py","primary_symbol":"test_consensus_split_persists_panel_votes_and_holds_run",'
                    '"line_range":"1-10"}]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            stable_id = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            decision = "open"
            if "testing_specialist" in prompt:
                decision = "rejected"
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"vote","dispositions":[{'
                    f'"stable_id":"{stable_id}","decision":"{decision}","justification":"panel vote"'
                    '}]}'
                ),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"

    status_exit = main(["status", "--run-id", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    status_payload = json.loads(capsys.readouterr().out)

    assert status_exit == 0
    assert status_payload["hold_type"] == "critical_disagreement"

    with open_state_store(Path(run_payload["database_path"])) as store:
        panels = store.adjudication_panels.list_by_run(run_payload["run_id"])
        votes = store.adjudication_votes.list_by_run(run_payload["run_id"])

    assert panels[0].status == "split"
    assert len(votes) == 3


def test_patch_policy_updates_validation_override_and_resume_uses_it(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    observed_commands: list[list[str]] = []

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    def fake_validation_runner(
        cwd: Path,
        commands: list[list[str]],
        *,
        stop_on_failure: bool,
        timeout_seconds: int | None,
    ) -> list[ValidationExecutionResult]:
        observed_commands.append([" ".join(command) for command in commands])
        return [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ]

    monkeypatch.setattr("grind.engine.orchestrator.run_validation_commands", fake_validation_runner)

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    patch_exit = main([
        "patch-policy",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--validation-command",
        "uv run pytest tests/test_cli.py -q",
        "--validation-command",
        "uv run pytest tests/test_state_store.py -q",
        "--json",
    ])
    patch_payload = json.loads(capsys.readouterr().out)

    assert patch_exit == 0
    assert patch_payload["validation_commands_override"] == [
        "uv run pytest tests/test_cli.py -q",
        "uv run pytest tests/test_state_store.py -q",
    ]

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "completed"
    assert observed_commands == [
        ["uv run pytest tests/test_cli.py -q"],
        ["uv run pytest tests/test_state_store.py -q"],
    ]

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
        actions = store.operator_actions.list_by_run(run_payload["run_id"])

    assert run is not None
    assert run.validation_commands_override == [
        "uv run pytest tests/test_cli.py -q",
        "uv run pytest tests/test_state_store.py -q",
    ]
    assert [action.action_type for action in actions] == [
        OperatorActionType.PATCH_POLICY,
        OperatorActionType.RESUME,
    ]
    assert actions[0].payload is not None
    assert actions[0].payload["effective"]["validation_commands_override"] == [
        "uv run pytest tests/test_cli.py -q",
        "uv run pytest tests/test_state_store.py -q",
    ]


def test_inspect_lists_and_reads_artifacts(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: _model_response_for_prompt(prompt),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    inspect_exit = main([
        "inspect",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    inspect_payload = json.loads(capsys.readouterr().out)

    assert inspect_exit == 0
    assert len(inspect_payload["artifacts"]) == 4
    assert inspect_payload["artifacts"][0]["artifact_type"] == "planning_prompt"

    inspect_prompt_exit = main([
        "inspect",
        "planning_prompt",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    inspect_prompt_payload = json.loads(capsys.readouterr().out)

    assert inspect_prompt_exit == 0
    assert "Objective: ship it" in inspect_prompt_payload["content"]


def test_resume_holds_when_max_iterations_reached(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["fake-planner"], stdout='{"plan":"ship it"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["tests/test_cli.py"],"touched_symbols":["test"],'
                    '"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout=(
                    '{"summary":"one blocker","findings":[{"title":"Missing regression coverage",'
                    '"severity":"high","confidence":"proven","category":"test_coverage",'
                    '"rationale":"Critical regression path has no test coverage.",'
                    '"exact_fix_action":"Add a regression test for the failing path.",'
                    '"file_path":"tests/test_cli.py","primary_symbol":"test_resume_can_complete_when_validation_passes",'
                    '"line_range":"1-10"}]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            stable_id = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"blocker confirmed","dispositions":[{'
                    f'"stable_id":"{stable_id}","decision":"open","justification":"Blocking until coverage is added."'
                    '}]}'
                ),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    approve_exit = main([
        "approve",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--max-iterations",
        "1",
        "--json",
    ])
    assert approve_exit == 0
    capsys.readouterr()

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"

    status_exit = main(["status", "--run-id", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    status_payload = json.loads(capsys.readouterr().out)

    assert status_exit == 0
    assert status_payload["hold_reason"].startswith("max_iterations:")
    assert status_payload["iteration_count"] == 1

    with open_state_store(Path(run_payload["database_path"])) as store:
        stages = store.stages.list_by_run(run_payload["run_id"])

    assert "acting" not in [stage.stage_name for stage in stages]


def test_do_prompt_includes_approved_plan_and_safe_paths(tmp_path: Path, monkeypatch, capsys) -> None:
    """Verify that the do-stage prompt surfaced to the implementer includes the
    operator-approved plan text and the policy safe_paths so the implementer
    knows what was planned and where it is allowed to make changes."""
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    (tmp_path / ".grind" / "policy" / "project.yaml").write_text(
        """schema_ver: "1"
validation_commands:
  - command: "uv run pytest tests -q"
    risk: safe
    timeout_seconds: 120
safe_paths:
  - "src/"
  - "tests/"
  - "pyproject.toml"
""",
        encoding="utf-8",
    )

    captured_do_prompts: list[str] = []

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(
                command=["fake-planner"],
                stdout='{"plan":"1. Add the feature\\n2. Run uv run pytest tests -q"}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the do stage implementer"):
            captured_do_prompts.append(prompt)
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["src/grind/engine/orchestrator.py"],'
                    '"touched_symbols":["MinimalOrchestrator.resume"],'
                    '"validation_hints":[{"command":"uv run pytest tests -q","reason":"workflow changed"}],'
                    '"claims_made":[{"claim":"done","evidence":"it is done"}],'
                    '"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout='{"summary":"no issues","findings":[]}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout='{"summary":"no dispositions needed","dispositions":[]}',
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)
    assert resume_exit == 0
    assert resume_payload["final_state"] == "completed"

    # Verify the do-stage prompt captured during the run
    assert len(captured_do_prompts) == 1
    do_prompt = captured_do_prompts[0]

    # Approved plan text should be present
    assert "Approved plan (operator-reviewed):" in do_prompt
    assert "1. Add the feature" in do_prompt
    assert "uv run pytest tests -q" in do_prompt

    # Scope constraint should be present
    assert "Scope:" in do_prompt
    assert "src/" in do_prompt
    assert "tests/" in do_prompt
    assert "pyproject.toml" in do_prompt

    # The do_prompt artifact should also contain the plan text
    inspect_exit = main([
        "inspect",
        "do_prompt",
        "--run-id",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    inspect_payload = json.loads(capsys.readouterr().out)
    assert inspect_exit == 0
    assert "Approved plan (operator-reviewed):" in inspect_payload["content"]
    assert "Scope:" in inspect_payload["content"]


def test_act_prompt_includes_safe_paths_from_policy(tmp_path: Path, monkeypatch, capsys) -> None:
    """Verify the act-stage prompt includes the policy safe_paths scope constraint."""
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    (tmp_path / ".grind" / "policy" / "project.yaml").write_text(
        """schema_ver: "1"
validation_commands:
  - command: "uv run pytest tests -q"
    risk: safe
    timeout_seconds: 120
safe_paths:
  - "src/"
  - "tests/"
""",
        encoding="utf-8",
    )

    captured_act_prompts: list[str] = []
    checker_calls = {"count": 0}

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(
                command=["fake-planner"],
                stdout='{"plan":"ship it"}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["tests/test_cli.py"],"touched_symbols":[],'
                    '"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the act stage implementer"):
            captured_act_prompts.append(prompt)
            finding_id = prompt.split("finding_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-implementer", "act"],
                stdout=(
                    '{"triage":[{'
                    f'"finding_id":"{finding_id}","action":"fixed","justification":"Fixed.",'
                    '"fix_artifact_id":null,"requested_validation_ids":[]}],'
                    '"remaining_open_issues":[],"new_uncertainties":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            checker_calls["count"] += 1
            if checker_calls["count"] == 1:
                return ModelInvocationResult(
                    command=["fake-checker"],
                    stdout=(
                        '{"summary":"one blocker","findings":[{"title":"Missing test",'
                        '"severity":"high","confidence":"proven","category":"test_coverage",'
                        '"rationale":"No coverage.",'
                        '"exact_fix_action":"Add a test.",'
                        '"file_path":"tests/test_cli.py","primary_symbol":"some_test","line_range":"1-5"}]}'
                    ),
                    stderr="",
                    returncode=0,
                )
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout='{"summary":"clean","findings":[]}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            if "stable_id:" not in prompt:
                # No candidate findings — return empty dispositions
                return ModelInvocationResult(
                    command=["fake-adjudicator"],
                    stdout='{"summary":"no findings","dispositions":[]}',
                    stderr="",
                    returncode=0,
                )
            stable_id_val = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"confirmed","dispositions":[{'
                    f'"stable_id":"{stable_id_val}","decision":"open","justification":"Blocking."'
                    '}]}'
                ),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)
    assert resume_exit == 0
    assert resume_payload["final_state"] == "completed"

    # Act prompt should contain the scope constraint
    assert len(captured_act_prompts) >= 1
    act_prompt = captured_act_prompts[0]
    assert "Scope:" in act_prompt
    assert "src/" in act_prompt
    assert "tests/" in act_prompt


def test_resume_holds_when_budget_limit_reached(tmp_path: Path, monkeypatch, capsys) -> None:
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["fake-planner"], stdout='{"plan":"ship it"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["tests/test_cli.py"],"touched_symbols":["test"],'
                    '"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
                estimated_cost_usd=Decimal("0.40"),
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout=(
                    '{"summary":"one blocker","findings":[{"title":"Missing regression coverage",'
                    '"severity":"high","confidence":"proven","category":"test_coverage",'
                    '"rationale":"Critical regression path has no test coverage.",'
                    '"exact_fix_action":"Add a regression test for the failing path.",'
                    '"file_path":"tests/test_cli.py","primary_symbol":"test_resume_can_complete_when_validation_passes",'
                    '"line_range":"1-10"}]}'
                ),
                stderr="",
                returncode=0,
                estimated_cost_usd=Decimal("0.40"),
            )
        if prompt.startswith("You are the adjudicator stage"):
            stable_id = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"blocker confirmed","dispositions":[{'
                    f'"stable_id":"{stable_id}","decision":"open","justification":"Blocking until coverage is added."'
                    '}]}'
                ),
                stderr="",
                returncode=0,
                estimated_cost_usd=Decimal("0.30"),
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    approve_exit = main([
        "approve",
        run_payload["run_id"],
        "--cwd",
        str(tmp_path),
        "--budget-limit-usd",
        "1.00",
        "--json",
    ])
    assert approve_exit == 0
    capsys.readouterr()

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"

    status_exit = main(["status", "--run-id", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    status_payload = json.loads(capsys.readouterr().out)

    assert status_exit == 0
    assert status_payload["hold_reason"].startswith("budget_exceeded:")

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
        stages = store.stages.list_by_run(run_payload["run_id"])

    assert run is not None
    assert run.total_cost_usd >= Decimal("1.00")
    assert "acting" not in [stage.stage_name for stage in stages]


def test_hold_brief_includes_direction_and_recommend_lines(tmp_path: Path, monkeypatch, capsys) -> None:
    """Gate brief must emit Direction and Recommend before the evidence block."""
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )

    exit_code = main(["run", "ship it", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "Gate: PLAN REVIEW" in captured.out
    assert "Direction:" in captured.out
    assert "Recommend:" in captured.out
    # Decision section replaces old "Next steps:" label.
    assert "Decision:" in captured.out
    # The approve/reject/resume commands are still present.
    assert "approve:" in captured.out
    assert "reject:" in captured.out
    assert "resume:" in captured.out


def test_resume_holds_when_max_check_act_cycles_reached(tmp_path: Path, monkeypatch, capsys) -> None:
    """max_check_act_cycles in engine config halts the loop before the second act stage."""
    main(["init", "--cwd", str(tmp_path)])
    # Patch config to set max_check_act_cycles = 1.
    config_path = tmp_path / ".grind" / "engine.yaml"
    import yaml as _yaml
    cfg = _yaml.safe_load(config_path.read_text()) or {}
    cfg.setdefault("execution", {})["max_check_act_cycles"] = 1
    config_path.write_text(_yaml.dump(cfg), encoding="utf-8")
    capsys.readouterr()

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["fake-planner"], stdout='{"plan":"ship it"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer"):
            return ModelInvocationResult(
                command=["fake-implementer", "do"],
                stdout=(
                    '{"touched_files":["tests/test_cli.py"],"touched_symbols":["test"],'
                    '"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the act stage implementer"):
            finding_id = prompt.split("finding_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-implementer", "act"],
                stdout=(
                    '{"triage":[{"finding_id":"' + finding_id + '","action":"fixed","justification":"fixed.",'
                    '"fix_artifact_id":null,"requested_validation_ids":[]}],'
                    '"remaining_open_issues":[],"new_uncertainties":[]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(
                command=["fake-checker"],
                stdout=(
                    '{"summary":"one blocker","findings":[{"title":"Missing coverage",'
                    '"severity":"high","confidence":"proven","category":"test_coverage",'
                    '"rationale":"No test.","exact_fix_action":"Add a test.",'
                    '"file_path":"tests/test_cli.py","primary_symbol":"test_fn","line_range":"1-10"}]}'
                ),
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the adjudicator stage"):
            stable_id = prompt.split("stable_id: ", 1)[1].split("\n", 1)[0]
            return ModelInvocationResult(
                command=["fake-adjudicator"],
                stdout=(
                    '{"summary":"blocker confirmed","dispositions":[{'
                    f'"stable_id":"{stable_id}","decision":"open","justification":"Blocking."'
                    '}]}'
                ),
                stderr="",
                returncode=0,
            )
        raise AssertionError(f"unexpected prompt: {prompt}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    resume_exit = main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"])
    resume_payload = json.loads(capsys.readouterr().out)

    # First resume: plan approved → do → validate → check (actionable) → act (cycle 1) → validate → check (actionable)
    # max_check_act_cycles=1 means we stop before second act.
    assert resume_exit == 0
    assert resume_payload["final_state"] == "awaiting_operator"
    assert resume_payload["hold_type"] == "max_check_act_cycles"
    assert resume_payload["hold_context"]["check_act_cycles"] == 1
    assert resume_payload["hold_context"]["max_check_act_cycles"] == 1


def test_survey_returns_run_analytics(tmp_path: Path, monkeypatch, capsys) -> None:
    """grind survey queries the ledger and returns a structured analytics report."""
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )

    # Create a run so there is data in the ledger.
    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    json.loads(capsys.readouterr().out)
    assert run_exit == 0

    survey_exit = main(["survey", "--cwd", str(tmp_path), "--json"])
    survey_payload = json.loads(capsys.readouterr().out)

    assert survey_exit == 0
    assert survey_payload["total_runs"] >= 1
    assert isinstance(survey_payload["runs_by_state"], dict)
    assert "awaiting_operator" in survey_payload["runs_by_state"]
    assert "terminal_stats" in survey_payload
    assert isinstance(survey_payload["finding_categories"], list)


def test_survey_plain_text_renders_summary(tmp_path: Path, monkeypatch, capsys) -> None:
    """Plain-text survey output contains the key section headers."""
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )

    main(["run", "ship it", "--cwd", str(tmp_path)])
    capsys.readouterr()

    survey_exit = main(["survey", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert survey_exit == 0
    assert "Grind Survey" in captured.out
    assert "Run states:" in captured.out


def test_survey_fails_gracefully_when_no_database(tmp_path: Path, capsys) -> None:
    """survey exits 2 with a helpful message when there is no state database."""
    exit_code = main(["survey", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "grind init" in captured.err


def test_export_task_produces_markdown_report(tmp_path: Path, monkeypatch, capsys) -> None:
    """export-task outputs a structured markdown run report to stdout."""
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )

    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0

    export_exit = main(["export-task", run_payload["run_id"], "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert export_exit == 0
    assert "# Run Report" in captured.out
    assert run_payload["run_id"] in captured.out
    assert "## Objective" in captured.out
    assert "ship it" in captured.out
    assert "## Timeline" in captured.out
    assert "## Findings" in captured.out


def test_export_task_writes_to_output_file(tmp_path: Path, monkeypatch, capsys) -> None:
    """export-task --output writes the report to the given path."""
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )

    main(["run", "ship it", "--cwd", str(tmp_path)])
    capsys.readouterr()

    output_file = tmp_path / "run-report.md"
    export_exit = main(["export-task", "--cwd", str(tmp_path), "--output", str(output_file)])
    captured = capsys.readouterr()

    assert export_exit == 0
    assert output_file.exists()
    content = output_file.read_text()
    assert "# Run Report" in content
    assert "## Objective" in content
    assert f"exported: {output_file}" in captured.out


def test_session_bridge_returns_empty_when_no_db(tmp_path: Path, monkeypatch, capsys) -> None:
    """session-bridge exits 0 with a helpful message when no AgentsView DB is present."""
    # Ensure env var is not set and the default path doesn't exist
    monkeypatch.delenv("AGENTSVIEW_DUCKDB_PATH", raising=False)
    # Point home to tmp_path so ~/.agentsview/sessions.duckdb is guaranteed absent
    monkeypatch.setattr("pathlib.Path.home", staticmethod(lambda: tmp_path))

    exit_code = main(["session-bridge", "--cwd", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 0
    assert "no AgentsView DuckDB mirror found" in captured.out


def test_session_bridge_links_overlapping_sessions(tmp_path: Path, monkeypatch, capsys) -> None:
    """session-bridge returns only sessions that temporally overlap with the grind run."""
    import duckdb
    from datetime import datetime, timezone, timedelta
    from grind.config import load_engine_config, default_engine_config_path
    from grind.state import open_state_store

    # ── Monkeypatch so grind run completes quickly ──────────────────────────
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )
    monkeypatch.delenv("AGENTSVIEW_DUCKDB_PATH", raising=False)

    # ── Create a grind run ───────────────────────────────────────────────────
    run_exit = main(["run", "ship it", "--cwd", str(tmp_path), "--json"])
    run_payload = json.loads(capsys.readouterr().out)
    assert run_exit == 0
    run_id = run_payload["run_id"]

    # ── Fetch run timestamps from the state store ────────────────────────────
    config = load_engine_config(default_engine_config_path(tmp_path))
    database_path = config.state_path(tmp_path)
    with open_state_store(database_path, db_uri=config.state_db_uri()) as store:
        run = store.runs.get(run_id)
    assert run is not None

    # ── Build an AgentsView DuckDB with one overlapping and one non-overlapping session ──
    sessions_db_path = tmp_path / "sessions.duckdb"
    conn = duckdb.connect(str(sessions_db_path))
    conn.execute(
        """
        CREATE TABLE sessions (
            id TEXT,
            project TEXT,
            agent TEXT,
            machine TEXT,
            started_at TIMESTAMPTZ,
            ended_at TIMESTAMPTZ,
            message_count INTEGER,
            user_message_count INTEGER,
            health_score INTEGER,
            health_grade TEXT,
            outcome TEXT,
            total_output_tokens INTEGER,
            parent_session_id TEXT,
            deleted_at TIMESTAMPTZ
        )
        """
    )

    # Overlapping: started before run ends, ended after run starts
    overlap_start = run.created_at - timedelta(minutes=5)
    overlap_end = run.updated_at + timedelta(minutes=5)
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "session-overlap-001",
            "my-project",
            "kilo",
            "dev-machine",
            overlap_start.isoformat(),
            overlap_end.isoformat(),
            10,
            3,
            90,
            "A",
            "completed",
            1500,
            None,
            None,
        ],
    )

    # Non-overlapping: entirely before the run
    before_start = run.created_at - timedelta(hours=2)
    before_end = run.created_at - timedelta(hours=1)
    conn.execute(
        "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            "session-before-002",
            "my-project",
            "kilo",
            "dev-machine",
            before_start.isoformat(),
            before_end.isoformat(),
            5,
            2,
            80,
            "B",
            "completed",
            500,
            None,
            None,
        ],
    )
    conn.close()

    # ── Run session-bridge ───────────────────────────────────────────────────
    bridge_exit = main(
        [
            "session-bridge",
            run_id,
            "--agentsview-db",
            str(sessions_db_path),
            "--json",
            "--cwd",
            str(tmp_path),
        ]
    )
    bridge_payload = json.loads(capsys.readouterr().out)

    assert bridge_exit == 0
    assert bridge_payload["run_id"] == run_id
    assert len(bridge_payload["sessions"]) == 1
    assert bridge_payload["sessions"][0]["id"] == "session-overlap-001"

    # Verify artifact was written to the grind ledger
    with open_state_store(database_path, db_uri=config.state_db_uri()) as store:
        artifacts = store.artifacts.list_by_run(run_id)
    agentsview_artifacts = [a for a in artifacts if a.artifact_type == "agentsview_session"]
    assert len(agentsview_artifacts) == 1


def test_resume_holds_on_finding_drift_when_fixes_chase_new_problems(tmp_path: Path, monkeypatch, capsys) -> None:
    """Fix x -> find y -> fix y -> find z, and x is still open: hold before chasing q."""
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    checker_calls = {"n": 0}
    act_prompts: list[str] = []

    def finding(symbol: str, title: str) -> str:
        return (
            f'{{"title":"{title}","severity":"high","confidence":"proven","category":"correctness",'
            f'"rationale":"{title} is broken.","exact_fix_action":"Fix {symbol}.",'
            f'"surface_ref":"hunks:src/app.py","file_path":"tests/test_cli.py","primary_symbol":"{symbol}","line_range":"1-2"}}'
        )

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["p"], stdout='{"plan":"fix x"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer") or prompt.startswith("You are the act stage implementer"):
            if prompt.startswith("You are the act stage"):
                act_prompts.append(prompt)
                return ModelInvocationResult(
                    command=["a"],
                    stdout='{"triage":[],"remaining_open_issues":[],"new_uncertainties":[],"touched_files":[],"touched_symbols":[]}',
                    stderr="",
                    returncode=0,
                )
            return ModelInvocationResult(
                command=["d"],
                stdout='{"touched_files":[],"touched_symbols":[],"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            checker_calls["n"] += 1
            chase = ["root_x", "chase_y", "chase_z", "chase_q", "chase_r"][: checker_calls["n"]]
            items = [finding("root_x", "Original bug x")] + [finding(sym, f"Side effect {sym}") for sym in chase[1:][-1:]]
            return ModelInvocationResult(command=["c"], stdout='{"summary":"s","findings":[' + ",".join(items) + "]}", stderr="", returncode=0)
        if prompt.startswith("You are the adjudicator stage"):
            ids = [chunk.split("\n", 1)[0] for chunk in prompt.split("stable_id: ")[1:]]
            dispositions = ",".join(
                f'{{"stable_id":"{sid}","decision":"open","justification":"real"}}' for sid in ids
            )
            return ModelInvocationResult(command=["j"], stdout='{"summary":"s","dispositions":[' + dispositions + "]}", stderr="", returncode=0)
        raise AssertionError(f"unexpected prompt: {prompt[:80]}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    run_payload = (main(["run", "fix x", "--cwd", str(tmp_path), "--json"]), json.loads(capsys.readouterr().out))[1]
    assert main(["approve", run_payload["run_id"], "--cwd", str(tmp_path), "--max-iterations", "8", "--json"]) == 0
    capsys.readouterr()
    assert main(["resume", run_payload["run_id"], "--cwd", str(tmp_path), "--json"]) == 0
    capsys.readouterr()

    assert main(["status", "--run-id", run_payload["run_id"], "--cwd", str(tmp_path), "--json"]) == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["hold_reason"].startswith("finding_drift:")
    assert status_payload["iteration_count"] == 3
    # The act stage was steered back to the root finding each time.
    assert act_prompts and all("Original bug x" in p.split("Actionable findings:")[0] for p in act_prompts)

    with open_state_store(Path(run_payload["database_path"])) as store:
        run = store.runs.get(run_payload["run_id"])
    context = run.current_hold_context
    assert [item["title"] for item in context["root_open"]] == ["Original bug x"]
    assert context["drift_streak"] == 2
    assert [len(step["new"]) for step in context["steps"]] == [1, 1, 1]


def test_backend_failure_holds_and_resume_retries_do_stage(tmp_path: Path, monkeypatch, capsys) -> None:
    """Regression: an expired Kilo login during the do stage marked the run failed (terminal)."""
    main(["init", "--cwd", str(tmp_path)])
    capsys.readouterr()
    backend_up = {"value": False}

    def model_response(prompt: str) -> ModelInvocationResult:
        if prompt.startswith("You are planning a grind task"):
            return ModelInvocationResult(command=["p"], stdout='{"plan":"do it"}', stderr="", returncode=0)
        if prompt.startswith("You are the do stage implementer"):
            if not backend_up["value"]:
                failed = ModelInvocationResult(command=["kilo"], stdout="", stderr="You need to sign up to keep going.", returncode=1)
                raise ModelInvocationError("You need to sign up to keep going.", result=failed)
            return ModelInvocationResult(
                command=["d"],
                stdout='{"touched_files":[],"touched_symbols":[],"validation_hints":[],"claims_made":[],"open_uncertainties":[],"artifact_refs":[]}',
                stderr="",
                returncode=0,
            )
        if prompt.startswith("You are the checker stage"):
            return ModelInvocationResult(command=["c"], stdout='{"summary":"clean","findings":[]}', stderr="", returncode=0)
        if prompt.startswith("You are the adjudicator stage"):
            return ModelInvocationResult(command=["j"], stdout='{"summary":"clean","dispositions":[]}', stderr="", returncode=0)
        raise AssertionError(f"unexpected prompt: {prompt[:80]}")

    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: model_response(prompt),
    )
    monkeypatch.setattr(
        "grind.engine.orchestrator.run_validation_commands",
        lambda cwd, commands, *, stop_on_failure, timeout_seconds: [
            _validation_result(commands, returncode=0, stdout="passed", stderr="")
        ],
    )

    main(["run", "do it", "--cwd", str(tmp_path), "--json"])
    run_id = json.loads(capsys.readouterr().out)["run_id"]
    assert main(["approve", run_id, "--cwd", str(tmp_path), "--json"]) == 0
    capsys.readouterr()

    assert main(["resume", run_id, "--cwd", str(tmp_path), "--json"]) == 0
    held = json.loads(capsys.readouterr().out)
    assert held["final_state"] == "awaiting_operator"
    assert held["hold_type"] == "backend_unavailable"
    assert "sign up" in held["hold_context"]["error"]

    backend_up["value"] = True
    assert main(["resume", run_id, "--cwd", str(tmp_path), "--json"]) == 0
    done = json.loads(capsys.readouterr().out)
    assert done["final_state"] == "completed"
