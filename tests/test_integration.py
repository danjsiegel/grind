from __future__ import annotations

import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import duckdb
import yaml

from grind.cli import main
from grind.engine.orchestrator import MinimalOrchestrator
from grind.providers import ModelInvocationResult
from grind.state import bootstrap_state_store, open_state_store
from grind.state.quack import QuackConnectionError

from conftest import QUACK_AUTOSTART_MODULES


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET6) as probe:
        probe.bind(("::1", 0))
        return probe.getsockname()[1]


def _patch_quack_route(monkeypatch, tmp_path: Path) -> None:
    remote_path = tmp_path / "remote.duckdb"
    monkeypatch.setenv("GRIND_DB_URI", "quack:localhost")
    monkeypatch.setenv("GRIND_DB_TOKEN", "test-token")
    def fake_ensure_local_quack_server(path, uri):
        bootstrap_state_store(remote_path, db_uri=str(remote_path))
        return "test-token"

    for module in QUACK_AUTOSTART_MODULES:
        monkeypatch.setattr(f"{module}.ensure_local_quack_server", fake_ensure_local_quack_server)
    monkeypatch.setattr(
        "grind.state.store.quack_connect",
        lambda uri, token, **kw: duckdb.connect(str(remote_path)),
    )


def _patch_prompt_runner(monkeypatch) -> None:
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"ship it"}',
            stderr="",
            returncode=0,
        ),
    )


def _patch_probe_commands(monkeypatch, *, kilo_model: str) -> None:
    def fake_run(command, **kwargs):
        if command[:4] == ["gh", "auth", "status", "--json"]:
            return subprocess.CompletedProcess(command, 0, '{"hosts":[{"hostname":"github.com"}]}', "")
        if command[:2] == ["gh", "copilot"] and "--help" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                "--prompt --model --output-format --allow-all-tools",
                "",
            )
        if command[:2] == ["gh", "copilot"] and "--prompt" in command:
            return subprocess.CompletedProcess(command, 0, "OK\n", "")
        if command[:3] == ["kilo", "auth", "list"]:
            return subprocess.CompletedProcess(command, 0, "default\n", "")
        if command[:2] == ["kilo", "models"]:
            return subprocess.CompletedProcess(command, 0, f"{kilo_model}\n", "")
        if command[:2] == ["kilo", "run"] and "--help" in command:
            return subprocess.CompletedProcess(
                command,
                0,
                "",
                "--model --agent --format --dir --variant --auto",
            )
        if command[:2] == ["kilo", "run"] and "--auto" in command:
            return subprocess.CompletedProcess(command, 0, '{"event":"step_finish"}\nOK\n', "")
        if command[:3] == ["kilo", "debug", "config"]:
            return subprocess.CompletedProcess(command, 0, "config ok\n", "")
        if command[:3] == ["kilo", "agent", "list"]:
            return subprocess.CompletedProcess(command, 0, "code\nask\n", "")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr("grind.verification.probes.subprocess.run", fake_run)


def _assert_quack_run_smoke(tmp_path: Path, capsys) -> None:
    exit_code = main(["run", "quack smoke", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    with open_state_store(tmp_path / ".grind" / "state" / "grind.duckdb") as store:
        run = store.runs.get(payload["run_id"])

    assert run is not None
    assert run.run_id == payload["run_id"]


def test_github_cli_quack_smoke(tmp_path: Path, monkeypatch, capsys) -> None:
    _patch_quack_route(monkeypatch, tmp_path)
    _patch_prompt_runner(monkeypatch)
    _patch_probe_commands(monkeypatch, kilo_model="kilo/openai/test-model")

    assert main(["init", "--cwd", str(tmp_path), "--preset", "copilot"]) == 0
    capsys.readouterr()

    exit_code = main([
        "verify-backend",
        "--strict",
        "--backend",
        "github_cli",
        "--role",
        "planner",
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["overall_status"] == "passed"

    _assert_quack_run_smoke(tmp_path, capsys)


def test_kilo_cli_quack_smoke(tmp_path: Path, monkeypatch, capsys) -> None:
    _patch_quack_route(monkeypatch, tmp_path)
    _patch_prompt_runner(monkeypatch)
    kilo_model = "kilo/openai/test-model"
    _patch_probe_commands(monkeypatch, kilo_model=kilo_model)

    assert main(["init", "--cwd", str(tmp_path)]) == 0
    capsys.readouterr()

    exit_code = main([
        "verify-backend",
        "--strict",
        "--backend",
        "kilo_cli",
        "--model",
        kilo_model,
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["overall_status"] == "passed"

    _assert_quack_run_smoke(tmp_path, capsys)


def test_orchestrator_can_require_quack_via_config(tmp_path: Path) -> None:
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    config_path = tmp_path / ".grind" / "engine.yaml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace("require_quack: false", "require_quack: true"),
        encoding="utf-8",
    )

    try:
        MinimalOrchestrator(cwd=tmp_path)
    except QuackConnectionError as error:
        assert "Quack is required by configuration" in str(error)
    else:  # pragma: no cover - defensive
        raise AssertionError("expected QuackConnectionError")


def test_verify_self_host_passes_for_quack_workspace(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "grind.cli._verify_self_host",
        lambda *, cwd, config_path, strict, smoke: {
            "overall_status": "passed",
            "quack": {"status": "passed", "reason": "mocked quack probe", "db_uri": "quack:localhost"},
            "backends": {"status": "passed", "roles": {}},
            "validation": {"status": "passed", "commands": []},
        },
    )

    exit_code = main([
        "verify-self-host",
        "--cwd",
        str(tmp_path),
        "--json",
    ])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["overall_status"] == "passed"
    assert payload["quack"]["status"] == "passed"
    assert payload["backends"]["status"] == "passed"
    assert payload["validation"]["status"] == "passed"


def test_orchestrator_pins_local_quack_token_for_store_opens(tmp_path: Path, monkeypatch) -> None:
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    config_path = tmp_path / ".grind" / "engine.yaml"
    config_data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config_data["state"]["db_uri"] = "quack:localhost"
    config_path.write_text(yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")

    captured_bootstrap_tokens: list[str | None] = []
    captured_open_tokens: list[str | None] = []

    monkeypatch.delenv("GRIND_DB_TOKEN", raising=False)
    monkeypatch.setattr("grind.engine.orchestrator.ensure_local_quack_server", lambda path, uri: "pinned-token")
    monkeypatch.setattr(
        "grind.engine.orchestrator.bootstrap_state_store",
        lambda database_path, **kwargs: captured_bootstrap_tokens.append(kwargs.get("quack_token")),
    )

    class _DummyStore:
        def __init__(self) -> None:
            self.connection = object()
            self.workers = SimpleNamespace(register=lambda worker: None)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return None

    monkeypatch.setattr(
        "grind.engine.orchestrator.open_state_store",
        lambda database_path, **kwargs: captured_open_tokens.append(kwargs.get("quack_token")) or _DummyStore(),
    )

    orchestrator = MinimalOrchestrator(cwd=tmp_path)
    orchestrator._heartbeat_worker_once = lambda: None

    assert captured_bootstrap_tokens == ["pinned-token"]
    assert captured_open_tokens == ["pinned-token"]


def test_quack_live_server_shared_state_e2e(tmp_path: Path) -> None:
    """Spec §7.1 acceptance: runs created by one client are visible from another.

    Spins up a real local Quack server, inserts a run via one QuackConnection,
    and reads it back via an independent second QuackConnection.  Exercises:
    - Server startup and token issuance
    - INSERT / SELECT / UPDATE routing through quack_query()
    - Worker registration (fleet substrate)
    - Shared canonical state visible across client connections
    """
    from grind.state.quack import ensure_local_quack_server, quack_connect

    db_path = tmp_path / ".grind" / "state" / "grind.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    uri = f"quack:localhost:{_free_port()}"

    token = ensure_local_quack_server(db_path, uri)
    assert token, "server must return an auth token"

    conn1 = quack_connect(uri, token)
    try:
        # Initial state is empty
        count = conn1.execute("SELECT count(*) FROM runs").fetchone()[0]
        assert count == 0

        # INSERT a run
        conn1.execute(
            """INSERT INTO runs (
                run_id, repo_path, policy_pack_path, policy_schema_ver,
                created_at, updated_at, state, requested_objective, operator_status,
                iteration_count, max_iterations, total_cost_usd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                "run_live_e2e_001", "/repo", "/policy", "1",
                "2026-07-02 00:00:00", "2026-07-02 00:00:00",
                "created", "spec acceptance smoke test", "none",
                0, 3, 0.0,
            ],
        )

        # Read it back on the same connection
        row = conn1.execute(
            "SELECT run_id, state FROM runs WHERE run_id = ?", ["run_live_e2e_001"]
        ).fetchone()
        assert row is not None
        assert row[0] == "run_live_e2e_001"
        assert row[1] == "created"

        # Update state
        conn1.execute(
            "UPDATE runs SET state = ? WHERE run_id = ?", ["planning", "run_live_e2e_001"]
        )

        # Register a worker (fleet substrate)
        conn1.execute(
            "INSERT INTO workers (worker_id, hostname, pid, registered_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
            ["worker_live_01", "localhost", 99999, "2026-07-02 00:00:00", "2026-07-02 00:00:00"],
        )
        worker_rows = conn1.execute("SELECT worker_id FROM workers").fetchall()
        assert len(worker_rows) == 1

        # Second client sees the same shared state — key fleet acceptance criterion
        conn2 = quack_connect(uri, token)
        try:
            shared_rows = conn2.execute("SELECT run_id, state FROM runs").fetchall()
            assert len(shared_rows) == 1
            assert shared_rows[0][0] == "run_live_e2e_001"
            assert shared_rows[0][1] == "planning"  # update from conn1 is visible
        finally:
            conn2.close()
    finally:
        conn1.close()


def test_sequential_worktree_fanout_produces_real_git_branches(tmp_path: Path) -> None:
    """Checklist item 14: sequential fan-out creates real git worktrees visible to git.

    This test drives the worktrees module directly with a real git repo.
    Verification is against unfakeable git state (git log, git branch, git worktree list).
    """
    import subprocess as _sp
    from grind.engine.worktrees import (
        create_worktree,
        commit_worktree,
        merge_worktree_branch,
        remove_worktree,
        list_worktrees,
        cleanup_run_worktrees,
    )
    from grind.state import bootstrap_state_store, open_state_store
    from grind.models import TaskExecution
    from grind.models.enums import TaskExecutionStatus

    # Initialise a real git repo.
    _sp.run(["git", "init", "--initial-branch=main"], cwd=str(tmp_path), check=True, capture_output=True)
    _sp.run(["git", "config", "user.email", "grind-test@example.com"], cwd=str(tmp_path), check=True, capture_output=True)
    _sp.run(["git", "config", "user.name", "GrindTest"], cwd=str(tmp_path), check=True, capture_output=True)
    (tmp_path / "README.md").write_text("initial", encoding="utf-8")
    _sp.run(["git", "add", "-A"], cwd=str(tmp_path), check=True, capture_output=True)
    _sp.run(["git", "commit", "-m", "initial"], cwd=str(tmp_path), check=True, capture_output=True)

    run_id = "run_wt_fanout_e2e"
    task_ids = ["t1", "t2"]

    # 1. Create two worktrees — verify they appear in `git worktree list`.
    worktree_paths = {}
    branches = {}
    for task_id in task_ids:
        path, branch = create_worktree(cwd=tmp_path, run_id=run_id, task_id=task_id)
        worktree_paths[task_id] = path
        branches[task_id] = branch
        (path / f"{task_id}_file.py").write_text(f"# task {task_id}", encoding="utf-8")

    # --- Unfakeable verification: git sees the worktrees ---
    active = list_worktrees(cwd=tmp_path)
    assert len(active) == 2, f"expected 2 active worktrees, got {len(active)}"
    active_branches = {wt.branch for wt in active}
    assert "grind/run_wt_fanout_e2e/t1" in active_branches
    assert "grind/run_wt_fanout_e2e/t2" in active_branches

    git_branch_out = _sp.run(
        ["git", "branch", "--list", "grind/*"],
        cwd=str(tmp_path), capture_output=True, text=True
    )
    assert "grind/run_wt_fanout_e2e/t1" in git_branch_out.stdout
    assert "grind/run_wt_fanout_e2e/t2" in git_branch_out.stdout

    # 2. Commit each worktree.
    for task_id in task_ids:
        commit_worktree(worktree_path=worktree_paths[task_id], message=f"grind: task {task_id}")

    # 3. Sequential merge — both branches into HEAD.
    for task_id in task_ids:
        merge_worktree_branch(cwd=tmp_path, branch=branches[task_id])

    # --- Unfakeable: git log shows the merge commits ---
    log_result = _sp.run(
        ["git", "log", "--oneline", "-6"],
        cwd=str(tmp_path), capture_output=True, text=True,
    )
    log = log_result.stdout
    assert "grind: merge grind/run_wt_fanout_e2e/t1" in log, f"merge commit missing:\n{log}"
    assert "grind: merge grind/run_wt_fanout_e2e/t2" in log, f"merge commit missing:\n{log}"
    assert "grind: task t1" in log
    assert "grind: task t2" in log

    # --- Files from both tasks are in HEAD ---
    assert (tmp_path / "t1_file.py").exists(), "t1_file.py not merged into HEAD"
    assert (tmp_path / "t2_file.py").exists(), "t2_file.py not merged into HEAD"

    # 4. Cleanup — worktrees and branches gone after remove.
    for task_id in task_ids:
        remove_worktree(cwd=tmp_path, worktree_path=worktree_paths[task_id], delete_branch=True)

    # --- Unfakeable: no grind/* branches remain ---
    branch_check = _sp.run(
        ["git", "branch", "--list", "grind/*"],
        cwd=str(tmp_path), capture_output=True, text=True,
    )
    assert branch_check.stdout.strip() == "", f"branches not cleaned up: {branch_check.stdout}"
    assert list_worktrees(cwd=tmp_path) == [], "worktrees not cleaned up"


def test_decomposition_parser_extracts_valid_block() -> None:
    """Checklist item 7: _parse_task_decomposition returns None on absent/invalid blocks, valid on good input."""
    from grind.engine.orchestrator import MinimalOrchestrator

    # No decomposition block → None (single-mode fallback)
    assert MinimalOrchestrator._parse_task_decomposition('{"plan":"ship it"}') is None

    # A block with mode: single → None (not a fan-out)
    single_text = '```json\n{"mode":"single","tasks":[]}\n```'
    assert MinimalOrchestrator._parse_task_decomposition(single_text) is None

    # A valid parallel block with 2 tasks → parses correctly
    valid_text = '''
{"plan":"do things"}

```json
{"mode":"parallel","tasks":[
  {"task_id":"t1","title":"Task 1","objective":"do A","scope":["src/a/"]},
  {"task_id":"t2","title":"Task 2","objective":"do B","scope":["src/b/"]}
]}
```
'''
    decomp = MinimalOrchestrator._parse_task_decomposition(valid_text)
    assert decomp is not None
    assert decomp.mode == "parallel"
    assert len(decomp.tasks) == 2
    assert decomp.tasks[0].task_id == "t1"
    assert decomp.tasks[1].scope == ["src/b/"]

    # A block with < 2 tasks → None (not meaningful parallel)
    one_task = '```json\n{"mode":"parallel","tasks":[{"task_id":"t1","title":"x","objective":"y","scope":[]}]}\n```'
    assert MinimalOrchestrator._parse_task_decomposition(one_task) is None


def test_scopes_overlap_detection() -> None:
    """_scopes_overlap correctly identifies conflicting task scopes."""
    from grind.engine.orchestrator import MinimalOrchestrator, TaskDecompositionPayload, TaskItemPayload

    no_overlap = TaskDecompositionPayload(
        mode="parallel",
        tasks=[
            TaskItemPayload(task_id="t1", title="A", objective="a", scope=["src/a/"]),
            TaskItemPayload(task_id="t2", title="B", objective="b", scope=["src/b/"]),
        ]
    )
    assert MinimalOrchestrator._scopes_overlap(no_overlap) == []

    with_overlap = TaskDecompositionPayload(
        mode="parallel",
        tasks=[
            TaskItemPayload(task_id="t1", title="A", objective="a", scope=["src/"]),
            TaskItemPayload(task_id="t2", title="B", objective="b", scope=["src/grind/"]),
        ]
    )
    overlaps = MinimalOrchestrator._scopes_overlap(with_overlap)
    assert len(overlaps) == 1
    assert set(overlaps[0]) == {"t1", "t2"}


def test_task_execution_repository_round_trip(tmp_path: Path) -> None:
    """Checklist item 4: TaskExecutionRepository creates, reads, and updates rows."""
    from grind.state import bootstrap_state_store, open_state_store
    from grind.models import TaskExecution, Run, Task
    from grind.models.enums import TaskExecutionStatus, RunState, OperatorStatus, TaskSourceKind

    db_path = tmp_path / "grind.duckdb"
    bootstrap_state_store(db_path)

    with open_state_store(db_path) as store:
        run = Run(
            run_id="run_exec_test",
            repo_path=str(tmp_path),
            policy_pack_path=str(tmp_path),
            policy_schema_ver="1",
            requested_objective="test",
            state=RunState.DOING,
            operator_status=OperatorStatus.NONE,
        )
        store.runs.create(run)
        task = Task(
            task_id="task_exec_test",
            run_id="run_exec_test",
            sequence=0,
            source_kind=TaskSourceKind.INLINE,
            raw_input="test objective",
        )
        store.tasks.create(task)

        execution = TaskExecution(
            execution_id="exec_001",
            task_id="task_exec_test",
            run_id="run_exec_test",
            worktree_path="/tmp/wt/t1",
            branch="grind/run_exec_test/t1",
            status=TaskExecutionStatus.PENDING,
        )
        store.task_executions.create(execution)

        retrieved = store.task_executions.get("exec_001")
        assert retrieved is not None
        assert retrieved.status == TaskExecutionStatus.PENDING
        assert retrieved.branch == "grind/run_exec_test/t1"

        store.task_executions.mark_running("exec_001")
        retrieved = store.task_executions.get("exec_001")
        assert retrieved.status == TaskExecutionStatus.RUNNING
        assert retrieved.started_at is not None

        store.task_executions.mark_completed("exec_001")
        retrieved = store.task_executions.get("exec_001")
        assert retrieved.status == TaskExecutionStatus.COMPLETED

        by_run = store.task_executions.list_by_run("run_exec_test")
        assert len(by_run) == 1
        assert by_run[0].execution_id == "exec_001"


def test_run_full_workflow_on_quack(tmp_path: Path, monkeypatch, capsys) -> None:
    """Spec §7.1 acceptance: grind run creates orchestrated state visible from a second Quack client.

    Unlike the raw-SQL e2e test, this exercises the full grind orchestration path:
    - MinimalOrchestrator connects over Quack
    - grind run invokes the planner and lands the run in awaiting_operator
    - A second independent QuackConnection can SELECT the run and its state
    """
    from grind.state.quack import ensure_local_quack_server, quack_connect

    uri = f"quack:localhost:{_free_port()}"

    # Only mock model invocation; all Quack infrastructure is real.
    monkeypatch.setattr(
        "grind.engine.orchestrator.invoke_text_prompt",
        lambda profile, *, prompt, cwd, timeout_seconds=300: ModelInvocationResult(
            command=["fake-planner"],
            stdout='{"plan":"quack e2e plan — ship it"}',
            stderr="",
            returncode=0,
        ),
    )
    monkeypatch.setenv("GRIND_DB_URI", uri)

    # grind init initializes workspace config; Quack server starts on first run.
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    capsys.readouterr()

    # Full grind run against the real Quack-backed state store.
    exit_code = main(["run", "quack e2e workflow smoke", "--cwd", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0, f"grind run failed: {payload}"
    assert payload.get("hold_type") == "plan_review", f"unexpected hold: {payload}"
    run_id = payload["run_id"]

    # Spec §7.1: a second independent Quack client can see the run.
    db_path = tmp_path / ".grind" / "state" / "grind.duckdb"
    token = ensure_local_quack_server(db_path, uri)  # reuses the already-running server
    conn2 = quack_connect(uri, token)
    try:
        rows = conn2.execute(
            "SELECT run_id, state FROM runs WHERE run_id = ?", [run_id]
        ).fetchall()
        assert len(rows) == 1, f"run {run_id!r} not visible from second Quack client; rows={rows}"
        assert rows[0][0] == run_id
        assert rows[0][1] == "awaiting_operator"

        # Workers table must also have the orchestrator's worker registered.
        worker_rows = conn2.execute("SELECT worker_id FROM workers").fetchall()
        assert len(worker_rows) >= 1, "no workers registered in shared ledger"

        # Transitions created by the orchestrator must be visible.
        transition_rows = conn2.execute(
            "SELECT from_state, to_state FROM transitions WHERE run_id = ? ORDER BY created_at",
            [run_id],
        ).fetchall()
        assert len(transition_rows) >= 2, f"expected at least CREATED→PLANNING and PLANNING→AWAITING; got {transition_rows}"
    finally:
        conn2.close()


def test_consensus_adjudication_uses_distinct_models_when_profile_override_set(tmp_path: Path) -> None:
    """Consensus adjudication with two members where one has a profile override uses distinct model names.

    Verifies that _run_consensus_adjudication_stage resolves per-member ModelProfileConfig when
    consensus_model_profiles is set, and that the recorded model_calls contain both the default
    adjudicator model and the overridden model name.
    """
    from grind.config import AdjudicationConfig, EngineConfig, ModelProfileConfig
    from grind.engine.orchestrator import (
        MinimalOrchestrator,
        SemanticAuditStageResult,
        SemanticAuditResponsePayload,
        AdjudicatorResponsePayload,
    )
    from grind.engine.evidence_verifier import EvidenceVerificationReport
    from grind.models.difference_surface import DifferenceSurface
    from grind.models import Run, Task
    from grind.models.enums import RunState, OperatorStatus, TaskSourceKind

    DEFAULT_MODEL = "default-model-abc"
    OVERRIDE_MODEL = "alternative-model-xyz"

    # Build a minimal config with two consensus members, one having a model override.
    adjudication_config = AdjudicationConfig(
        consensus_enabled=True,
        consensus_member_labels=["label_a", "label_b"],
        consensus_model_profiles={"label_b": OVERRIDE_MODEL},
    )
    engine_config = EngineConfig(adjudication=adjudication_config)
    engine_config.models["adjudicator"] = ModelProfileConfig(
        provider="github_cli",
        model=DEFAULT_MODEL,
    )

    # Build a stub orchestrator without invoking __init__.
    orch = object.__new__(MinimalOrchestrator)
    orch.config = engine_config
    orch.cwd = tmp_path

    # Stub artifact_store: write_text and write_json return objects with .artifact_id.
    def _make_artifact(artifact_type="stub"):
        art = MagicMock()
        art.artifact_id = f"artifact_{artifact_type}"
        return art

    artifact_store = MagicMock()
    artifact_store.write_text.side_effect = lambda **kw: _make_artifact(kw.get("artifact_type", "text"))
    artifact_store.write_json.side_effect = lambda **kw: _make_artifact(kw.get("artifact_type", "json"))
    orch.artifact_store = artifact_store

    # Track which model names were passed to invoke_text_prompt.
    invoked_models: list[str] = []

    stub_response_json = json.dumps({"summary": "ok", "dispositions": []})

    def fake_invoke(profile, *, prompt, cwd, timeout_seconds=300):
        invoked_models.append(profile.model)
        return ModelInvocationResult(
            command=["fake-adjudicator"],
            stdout=stub_response_json,
            stderr="",
            returncode=0,
        )

    # Stub store: model_calls.create, adjudication_panels, adjudication_votes, stages, artifacts.
    store = MagicMock()
    model_call_records: list[MagicMock] = []
    store.model_calls.create.side_effect = lambda rec: model_call_records.append(rec)

    # Stub the methods called on self that don't need real implementations.
    orch._adjudicator_prompt = MagicMock(return_value="prompt text")
    orch._record_invocation_cost = MagicMock()
    orch._normalize_disposition_signature = MagicMock(return_value="same-sig")
    orch._persist_dispositions = MagicMock(return_value=([], []))
    orch._transition = MagicMock()

    # Build minimal domain objects.
    run = Run(
        run_id="run_consensus_test",
        repo_path=str(tmp_path),
        policy_pack_path=str(tmp_path),
        policy_schema_ver="1",
        requested_objective="test consensus",
        state=RunState.ADJUDICATING,
        operator_status=OperatorStatus.NONE,
    )
    task = Task(
        task_id="task_consensus_test",
        run_id=run.run_id,
        sequence=0,
        source_kind=TaskSourceKind.INLINE,
        raw_input="test consensus objective",
    )
    surface = DifferenceSurface(
        surface_id="surf_1",
        run_id=run.run_id,
        task_id=task.task_id,
        iteration=1,
    )
    audit_report = SemanticAuditResponsePayload(
        audit_id="audit_1",
        capability_level="filesystem",
        hard_fail=False,
    )
    semantic_audit = SemanticAuditStageResult(
        stage_id="stage_audit_1",
        surface=surface,
        surface_artifact_id="art_surface",
        report=audit_report,
        report_artifact_id="art_report",
    )
    evidence = EvidenceVerificationReport(report_id="ev_1")

    with patch("grind.engine.orchestrator.invoke_text_prompt", side_effect=fake_invoke):
        result = orch._run_consensus_adjudication_stage(
            store=store,
            run=run,
            task=task,
            findings=[],
            iteration=1,
            semantic_audit=semantic_audit,
            evidence_verification=evidence,
            evidence_verification_artifact_id="art_ev",
        )

    # Both members should have been invoked.
    assert len(invoked_models) == 2, f"expected 2 invocations, got {invoked_models}"

    # The two invocations must use distinct model names.
    assert set(invoked_models) == {DEFAULT_MODEL, OVERRIDE_MODEL}, (
        f"expected distinct models {{{DEFAULT_MODEL!r}, {OVERRIDE_MODEL!r}}}, got {invoked_models}"
    )

    # label_a (no override) must use the default model.
    assert invoked_models[0] == DEFAULT_MODEL
    # label_b (override) must use the override model.
    assert invoked_models[1] == OVERRIDE_MODEL

    # model_calls recorded for the store must also carry the correct model names.
    recorded_model_names = [rec.model_name for rec in model_call_records]
    assert DEFAULT_MODEL in recorded_model_names, f"default model not in model_calls: {recorded_model_names}"
    assert OVERRIDE_MODEL in recorded_model_names, f"override model not in model_calls: {recorded_model_names}"


def test_concurrent_workers_in_separate_worktrees(tmp_path: Path) -> None:
    """Per-run worktree isolation: two orchestrators each complete run+resume with
    isolate_runs=True; git log shows two separate merge commits.

    This test drives the full orchestration path against a real git repo with
    invoke_text_prompt mocked.  The key verification is git-level: both
    'grind: run <run_id>' commits must appear in the log, proving that each run
    used its own branch and merged back into HEAD independently.
    """
    import threading
    import subprocess as _sp
    import yaml as _yaml

    from grind.models.enums import TaskSourceKind

    _sp.run(["git", "init", "--initial-branch=main"], cwd=str(tmp_path), check=True, capture_output=True)
    _sp.run(["git", "config", "user.email", "grind-test@example.com"], cwd=str(tmp_path), check=True, capture_output=True)
    _sp.run(["git", "config", "user.name", "GrindTest"], cwd=str(tmp_path), check=True, capture_output=True)
    (tmp_path / "README.md").write_text("initial", encoding="utf-8")
    _sp.run(["git", "add", "-A"], cwd=str(tmp_path), check=True, capture_output=True)
    _sp.run(["git", "commit", "-m", "initial"], cwd=str(tmp_path), check=True, capture_output=True)

    # --- 2. grind init, then patch engine.yaml to enable isolate_runs ---
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    config_path = tmp_path / ".grind" / "engine.yaml"
    config_data = _yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config_data["parallelism"] = {"isolate_runs": True}
    config_path.write_text(_yaml.safe_dump(config_data, sort_keys=False), encoding="utf-8")
    # Patch the policy pack validation commands to use a trivially-passing command
    # so the run can reach COMPLETED regardless of the working directory
    # (session worktree vs main checkout).
    policy_path = tmp_path / ".grind" / "policy" / "project.yaml"
    policy_path.write_text(
        'schema_ver: "1"\nvalidation_commands:\n  - command: "python3 -c pass"\n    risk: safe\n    timeout_seconds: 120\nsafe_paths: []\n',
        encoding="utf-8",
    )

    # --- 3. Minimal do-stage response (empty payload is valid) ---
    _do_response = json.dumps({
        "touched_files": [],
        "touched_symbols": [],
        "validation_hints": [],
        "claims_made": [],
        "open_uncertainties": [],
        "artifact_refs": [],
    })

    # Responses for the different stages that the orchestrator parses.
    _semantic_audit_response = json.dumps({
        "audit_id": "fake-audit",
        "capability_level": "adequate",
        "hard_fail": False,
        "blocking_findings": [],
        "advisory_findings": [],
        "invariant_violations": [],
        "dependency_impacts": [],
        "unsupported_checks": [],
        "artifact_refs": [],
    })
    _checker_response = json.dumps({"summary": "ok", "findings": []})
    _adjudicator_response = json.dumps({"summary": "ok", "dispositions": []})

    def _fake_invoke(profile, *, prompt, cwd, timeout_seconds=300):
        is_do_stage = "do stage implementer" in prompt
        is_semantic_audit = "semantic audit" in prompt.lower() or "difference surface" in prompt.lower()
        is_checker = "checker" in prompt.lower() and "findings" in prompt.lower() and not is_semantic_audit
        is_adjudicator = "adjudicator" in prompt.lower() or "dispositions" in prompt.lower()
        if is_do_stage:
            # Write a uniquely-named sentinel file so each run's session worktree
            # has a distinct commit for git to merge (avoids "already up-to-date").
            # With whole-run isolation, cwd is the session worktree path:
            # .grind/worktrees/<run_id>/run → parent.name = <run_id>
            cwd_path = Path(cwd)
            run_part = cwd_path.parent.name  # .grind/worktrees/<run_id>/run → <run_id>
            unique_name = f"grind_output_{run_part}.py"
            (cwd_path / unique_name).write_text(f"# grind output {run_part}", encoding="utf-8")
            stdout = _do_response
        elif is_semantic_audit:
            stdout = _semantic_audit_response
        elif is_adjudicator:
            stdout = _adjudicator_response
        elif is_checker:
            stdout = _checker_response
        else:
            # Planning and other stages: return a plan string (used as text, not JSON)
            stdout = "Approved plan: add a file"
        return ModelInvocationResult(
            command=["fake-implementer"],
            stdout=stdout,
            stderr="",
            returncode=0,
        )

    # --- 4. Run two orchestration sequences, each with a distinct run_id.
    #       We run them sequentially (not truly concurrent) because DuckDB local
    #       file does not support concurrent writers.  The point of this test is
    #       git isolation (two separate merge commits), not DB concurrency. ---
    run_ids: list[str] = ["run_isolate_worker_1", "run_isolate_worker_2"]
    errors: list[BaseException] = []

    def _run_worker(run_id: str) -> None:
        try:
            with patch("grind.engine.orchestrator.invoke_text_prompt", side_effect=_fake_invoke):
                orch = MinimalOrchestrator(cwd=tmp_path)
                outcome = orch.run(
                    objective="add a file",
                    source_kind=TaskSourceKind.INLINE,
                    run_id=run_id,
                )
                orch.resume(run_id=outcome.run_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    # Run sequentially using threads to validate thread-safety of setup, but
    # serialize DB access by joining each thread before starting the next.
    t1 = threading.Thread(target=_run_worker, args=(run_ids[0],))
    t1.start()
    t1.join()

    t2 = threading.Thread(target=_run_worker, args=(run_ids[1],))
    t2.start()
    t2.join()

    assert not errors, f"worker(s) raised: {errors}"

    # --- 5. Unfakeable verification: git log shows both merge commits ---
    # With whole-run worktree isolation (isolate_runs=True), each run creates a
    # session branch grind/<run_id>/run.  _finalize_run_worktree commits it with
    # "grind: run <run_id>" and then merges it back into main.
    log_result = _sp.run(
        ["git", "log", "--oneline", "-10"],
        cwd=str(tmp_path), capture_output=True, text=True,
    )
    log = log_result.stdout
    assert f"grind: run {run_ids[0]}" in log, f"merge commit for run_1 missing:\n{log}"
    assert f"grind: run {run_ids[1]}" in log, f"merge commit for run_2 missing:\n{log}"