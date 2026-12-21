from __future__ import annotations

import argparse
from datetime import datetime, timezone
from decimal import Decimal
import json
import os
import secrets
import shlex
import shutil
import socket
import sys
from pathlib import Path

from grind.config import INIT_PRESETS, SUPPORTED_PROVIDERS, EngineConfig, default_engine_config_path, init_engine_workspace, load_engine_config
from grind.engine.orchestrator import MinimalOrchestrator
from grind.models import OperatorStatus, Run, RunState, Worker
from grind.models.retrieval import RetrievalQueueRecord
from grind.models.enums import TaskSourceKind
from grind.providers import extract_text_output
from grind.retrieval import LanceDBRetrievalService
from grind.state import bootstrap_state_store, current_schema_version, open_state_store
from grind.state.quack import QuackConnectionError, ensure_local_quack_server, is_local_quack_uri
from grind.validation.safety import ValidationCommandError, classify_command, normalize_shell_free_command
from grind.verification.models import VerificationOverallStatus, VerificationRequest
from grind.verification.service import DefaultBackendVerifier, VerificationConfigError


def _shell_command(parts: list[str]) -> str:
    return " ".join(shlex.quote(part) for part in parts)


def _base_command(command: str, *, cwd: Path | None, config_path: Path | None) -> list[str]:
    parts = ["grind", command]
    if cwd is not None:
        parts.extend(["--cwd", str(cwd)])
    if config_path is not None:
        parts.extend(["--config", str(config_path)])
    return parts


def _inspect_command(
    *,
    run_id: str,
    cwd: Path | None,
    config_path: Path | None,
    artifact_id: str | None = None,
) -> str:
    parts = _base_command("inspect", cwd=cwd, config_path=config_path)
    if artifact_id is not None:
        parts.append(artifact_id)
    parts.extend(["--run-id", run_id])
    return _shell_command(parts)


def _resume_command(*, run_id: str, cwd: Path | None, config_path: Path | None) -> str:
    parts = _base_command("resume", cwd=cwd, config_path=config_path)
    parts.append(run_id)
    return _shell_command(parts)


def _approve_command(*, run_id: str, cwd: Path | None, config_path: Path | None) -> str:
    parts = _base_command("approve", cwd=cwd, config_path=config_path)
    parts.append(run_id)
    return _shell_command(parts)


def _reject_command(*, run_id: str, cwd: Path | None, config_path: Path | None) -> str:
    parts = _base_command("reject", cwd=cwd, config_path=config_path)
    parts.append(run_id)
    return _shell_command(parts)


def _hold_reason_command(*, run_id: str, cwd: Path | None, config_path: Path | None) -> str:
    parts = _base_command("hold-reason", cwd=cwd, config_path=config_path)
    parts.append(run_id)
    return _shell_command(parts)


def _resolve_artifact_path(
    *,
    database_path: Path,
    artifacts_root: Path,
    artifact_id: str,
    db_uri: str | None,
) -> str | None:
    with open_state_store(database_path, db_uri=db_uri) as store:
        artifact = store.artifacts.get(artifact_id)
    if artifact is None:
        return None
    candidate = Path(artifact.path)
    if not candidate.is_absolute():
        candidate = artifacts_root / candidate
    return str(candidate)


def _plan_review_paths(
    *,
    database_path: Path,
    artifacts_root: Path,
    hold_context: dict[str, object] | None,
    db_uri: str | None,
) -> dict[str, str]:
    context = hold_context if isinstance(hold_context, dict) else {}
    resolved: dict[str, str] = {}
    artifact_ids = {
        "plan": context.get("plan_artifact_id"),
        "planner_response": context.get("response_artifact_id"),
    }
    for label, artifact_id in artifact_ids.items():
        if not isinstance(artifact_id, str):
            continue
        path = _resolve_artifact_path(
            database_path=database_path,
            artifacts_root=artifacts_root,
            artifact_id=artifact_id,
            db_uri=db_uri,
        )
        if path is not None:
            resolved[label] = path
    if "plan" in resolved:
        synthesized = _synthesize_legacy_plan_review(
            plan_path=Path(resolved["plan"]),
            planner_response_path=Path(resolved["planner_response"]) if "planner_response" in resolved else None,
        )
        if synthesized is not None:
            resolved["plan"] = str(synthesized)
    return resolved


def _extract_planner_review_text(payload: str) -> str:
    extracted = extract_text_output(payload)
    stripped = payload.strip()
    if extracted.strip() and extracted.strip() != stripped:
        sanitized = _sanitize_plan_text(extracted)
        return sanitized or extracted.strip()

    if stripped:
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None

        if isinstance(parsed, dict):
            for key in ("plan", "summary", "proposed_plan"):
                value = parsed.get(key)
                if isinstance(value, str) and value.strip():
                    sanitized = _sanitize_plan_text(value)
                    return sanitized or value.strip()
                if isinstance(value, list):
                    parts = [item.strip() for item in value if isinstance(item, str) and item.strip()]
                    if parts:
                        combined = "\n".join(parts)
                        sanitized = _sanitize_plan_text(combined)
                        return sanitized or combined

    sanitized = _sanitize_plan_text(extracted or stripped)
    return sanitized or extracted.strip() or stripped


def _sanitize_plan_text(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""

    for marker in ("Here is the operator review plan:", "Here is the plan:"):
        if marker in cleaned:
            cleaned = cleaned.split(marker, 1)[1].strip()

    lines = cleaned.splitlines()
    first_heading = next((index for index, line in enumerate(lines) if line.startswith("#")), None)
    if first_heading is not None:
        cleaned = "\n".join(lines[first_heading:]).strip()

    cut_markers = (
        "\n## Operator Actions",
        "\nNow I have all the context I need.",
        "\nI notice the current rewritten thinking",
        "\nCould you provide the next thinking",
    )
    cut_at = len(cleaned)
    for marker in cut_markers:
        index = cleaned.find(marker)
        if index != -1:
            cut_at = min(cut_at, index)
    return cleaned[:cut_at].strip()


def _looks_like_planning_prompt(text: str) -> bool:
    stripped = text.lstrip()
    return stripped.startswith("You are planning a grind task.")


def _extract_markdown_section(text: str, heading: str) -> str:
    lines = text.splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == heading:
            start = index + 1
            break
    if start is None:
        return ""

    end = len(lines)
    for index in range(start, len(lines)):
        if lines[index].startswith("## ") and lines[index].strip() != heading:
            end = index
            break
    return "\n".join(lines[start:end]).strip()


def _synthesize_legacy_plan_review(*, plan_path: Path, planner_response_path: Path | None) -> Path | None:
    if not plan_path.exists():
        return None

    if plan_path.suffix.lower() == ".md":
        try:
            plan_text = plan_path.read_text(encoding="utf-8")
        except OSError:
            return None

        objective = _extract_markdown_section(plan_text, "## Objective") or "Objective unavailable."
        response_text = ""
        if planner_response_path is not None and planner_response_path.exists():
            try:
                response_text = _extract_planner_review_text(planner_response_path.read_text(encoding="utf-8"))
            except OSError:
                response_text = ""
        if not response_text:
            response_text = _sanitize_plan_text(_extract_markdown_section(plan_text, "## Proposed Plan"))

        if not response_text or _looks_like_planning_prompt(response_text):
            return None

        proposed_section = _extract_markdown_section(plan_text, "## Proposed Plan")
        if response_text == proposed_section.strip() and "Here is the operator review plan:" not in proposed_section:
            return None

        synthesized_path = plan_path.with_name(f"{plan_path.stem}_clean.md")
        synthesized_path.write_text(
            "\n".join(
                [
                    "# Plan Review",
                    "",
                    "This review brief was cleaned from a noisy planner transcript.",
                    "",
                    "## Objective",
                    "",
                    objective.strip(),
                    "",
                    "## Proposed Plan",
                    "",
                    response_text.strip(),
                    "",
                    "## Operator Actions",
                    "",
                    "- Approve only if this plan is specific, scoped, and reviewable.",
                    "- Reject and replan if the proposal is still vague or mismatched to your goal.",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        return synthesized_path

    if plan_path.suffix.lower() != ".json":
        return None

    try:
        payload = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    objective = payload.get("objective") if isinstance(payload.get("objective"), str) else "Objective unavailable."
    response_text = ""
    if planner_response_path is not None and planner_response_path.exists():
        try:
            response_text = _extract_planner_review_text(planner_response_path.read_text(encoding="utf-8"))
        except OSError:
            response_text = ""

    if not response_text or _looks_like_planning_prompt(response_text):
        response_text = "Stored planner output is not a reviewable plan. Reject this hold and replan to generate a proper review brief."

    synthesized_path = plan_path.with_name(f"{plan_path.stem}_review.md")
    synthesized_path.write_text(
        "\n".join(
            [
                "# Plan Review",
                "",
                "This review brief was synthesized from a legacy hold artifact.",
                "",
                "## Objective",
                "",
                objective.strip(),
                "",
                "## Proposed Plan",
                "",
                response_text.strip(),
                "",
                "## Operator Actions",
                "",
                "- Approve only if this plan is specific, scoped, and reviewable.",
                "- Reject and replan if the stored output is vague or not actually a plan.",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return synthesized_path


_HOLD_TYPE_LABELS: dict[str, str] = {
    "plan_review": "PLAN REVIEW",
    "scope_expansion": "SCOPE VIOLATION",
    "scope_overlap": "SCOPE OVERLAP",
    "merge_conflict": "MERGE CONFLICT",
    "task_execution_failure": "TASK EXECUTION FAILED",
    "validation_blocked": "VALIDATION BLOCKED",
    "risky_command": "RISKY COMMAND BLOCKED",
    "max_iterations": "MAX ITERATIONS REACHED",
    "budget_exceeded": "BUDGET EXCEEDED",
    "diminishing_returns": "DIMINISHING RETURNS",
    "finding_drift": "RABBIT HOLE",
    "backend_unavailable": "BACKEND UNAVAILABLE",
    "max_check_act_cycles": "CHECK→ACT CYCLE LIMIT",
    "critical_disagreement": "CRITICAL DISAGREEMENT",
    "lease_conflict": "LEASE CONFLICT",
    "manual": "MANUAL HOLD",
    "main_diverged": "MAIN DIVERGED",
    "supervision_blocked": "SUPERVISION BLOCKED",
}


def _hold_direction(hold_type: str | None, context: dict[str, object]) -> str:
    """One-line summary of what situation led to this gate."""
    if hold_type == "plan_review":
        return "Planner submitted a proposal — awaiting review before implementation"
    if hold_type == "scope_expansion":
        violated = context.get("violated_files", [])
        n = len(violated) if isinstance(violated, list) else 1
        return f"Do stage touched {n} file(s) outside declared safe_paths"
    if hold_type == "scope_overlap":
        pairs = context.get("overlapping_pairs", [])
        return f"Task scopes overlap between {len(pairs)} task pair(s) — strict enforcement active"
    if hold_type == "merge_conflict":
        branch = context.get("branch", "unknown")
        n_conflicts = len(context.get("conflicts", []))
        return f"Git merge conflict on branch {branch!r} — {n_conflicts} conflicting file(s)"
    if hold_type == "task_execution_failure":
        task_id = context.get("task_id", "unknown")
        return f"Worktree task {task_id!r} implementer failed"
    if hold_type == "validation_blocked":
        failed = context.get("failed_commands", [])
        n = len(failed) if isinstance(failed, list) else 1
        regressions = context.get("regressions") or []
        if regressions:
            return f"Validation failed ({n} command{'s' if n != 1 else ''}); {len(regressions)} passed earlier in this run (regression)"
        return f"Validation failed ({n} command{'s' if n != 1 else ''})"
    if hold_type == "risky_command":
        cmd = context.get("command", "unknown")
        return f"Risky command blocked: {cmd}"
    if hold_type == "max_iterations":
        return f"Iteration limit reached ({context.get('iteration')} / {context.get('max_iterations')})"
    if hold_type == "budget_exceeded":
        return f"Cost ${context.get('total_cost_usd')} exceeded limit ${context.get('budget_limit_usd')}"
    if hold_type == "diminishing_returns":
        n = len(context.get("stable_ids", []))
        return (
            f"Iteration {context.get('iteration')}: {n} finding{'s' if n != 1 else ''} "
            "repeated unchanged from prior cycle"
        )
    if hold_type == "backend_unavailable":
        return f"{context.get('stage', 'a')} stage could not reach its model: {context.get('error', 'unknown error')}"
    if hold_type == "finding_drift":
        root_open = context.get("root_open", [])
        n = len(root_open) if isinstance(root_open, list) else 0
        return (
            f"{context.get('drift_streak')} fix cycles in a row found new problems; "
            f"{n} original finding{'s' if n != 1 else ''} still open"
        )
    if hold_type == "max_check_act_cycles":
        cycles = context.get("check_act_cycles", "?")
        cap = context.get("max_check_act_cycles", "?")
        return f"Check→act cycle limit reached ({cycles} / {cap})"
    if hold_type == "critical_disagreement":
        return "Adjudicators split on a critical finding — unanimous verdict required"
    if hold_type == "lease_conflict":
        return f"Run locked by worker {context.get('worker_id', 'unknown')}"
    if hold_type == "main_diverged":
        return "Main branch has advanced past this run's base SHA — merge would be stale"
    if hold_type == "supervision_blocked":
        hallucinating = context.get("hallucinating_task_ids", [])
        n = len(hallucinating) if isinstance(hallucinating, list) else 1
        return f"Supervision detected {n} hallucinating task(s) — hard-fail active"
    return "Run held — manual review required"


def _hold_recommendation(hold_type: str | None) -> str:
    """Short approve/reject/wait with one reason; always fits on one line."""
    if hold_type == "plan_review":
        return "review plan — approve if scoped and concrete, reject to replan"
    if hold_type == "scope_expansion":
        return "reject — review violated files and tighten safe_paths or abort"
    if hold_type == "scope_overlap":
        return "reject — replan with disjoint task scopes or disable strict enforcement"
    if hold_type == "merge_conflict":
        return "resolve conflict in repo — then grind resume to continue"
    if hold_type == "task_execution_failure":
        return "inspect task artifacts — then grind resume to retry or abort"
    if hold_type == "validation_blocked":
        return "reject — fix failing validation commands before proceeding"
    if hold_type == "risky_command":
        return "reject — allow via policy or choose a safer approach"
    if hold_type in ("max_iterations", "max_check_act_cycles"):
        return "extend or abort — run cannot progress without operator decision"
    if hold_type == "budget_exceeded":
        return "extend or abort — raise cost limit or terminate the run"
    if hold_type == "diminishing_returns":
        return "reject — same findings persist; diagnose root cause before retrying"
    if hold_type == "backend_unavailable":
        return "fix the backend (grind verify-backend), then grind resume to retry the stage"
    if hold_type == "finding_drift":
        return "stop — restore the pre-act checkpoint or replan around the root findings"
    if hold_type == "critical_disagreement":
        return "review findings — adjudicators disagree; manual verdict required"
    if hold_type == "lease_conflict":
        return "wait — check for concurrent grind processes on this run"
    if hold_type == "main_diverged":
        return "rebase or abort — update run base SHA after manually reconciling main, then resume"
    if hold_type == "supervision_blocked":
        return "reject — inspect hallucinating tasks, then replan or abort"
    return "review — inspect hold details before deciding"


def _print_hold_brief(
    *,
    run_id: str,
    hold_type: str | None,
    hold_reason: str | None,
    hold_context: dict[str, object] | None,
    database_path: Path,
    artifacts_root: Path,
    db_uri: str | None,
    cwd: Path | None,
    config_path: Path | None,
) -> None:
    """Print a structured Gate Brief with a recommendation-first spine."""
    bar = "━" * 60
    label = _HOLD_TYPE_LABELS.get(hold_type or "", (hold_type or "HELD").upper())
    context = hold_context if isinstance(hold_context, dict) else {}
    direction = _hold_direction(hold_type, context)
    recommend = _hold_recommendation(hold_type)

    # Fixed three-line spine — readable without scrolling the evidence.
    print(bar)
    print(f"Gate: {label}")
    print(f"Run:  {run_id}")
    print(f"Direction:  {direction}")
    print(f"Recommend:  {recommend}")

    # Evidence block — hold-type-specific detail.
    if hold_type == "plan_review":
        review_paths = _plan_review_paths(
            database_path=database_path,
            artifacts_root=artifacts_root,
            hold_context=context,
            db_uri=db_uri,
        )
        if review_paths.get("plan"):
            print()
            print(f"Plan brief:  {review_paths['plan']}")
        print()
        print("Decision:")
        print(f"  approve:  {_approve_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  reject:   {_reject_command(run_id=run_id, cwd=cwd, config_path=config_path)} --reason 'needs changes'")
        print(f"  resume:   {_resume_command(run_id=run_id, cwd=cwd, config_path=config_path)}")

    elif hold_type == "scope_expansion":
        violated = context.get("violated_files", [])
        safe = context.get("safe_paths", [])
        print()
        if violated:
            print("Violated files (outside safe_paths):")
            for f in violated[:10]:
                print(f"  {f}")
        if safe:
            print(f"Declared safe_paths: {', '.join(safe)}")
        print()
        print("Decision:")
        print(f"  inspect:  {_inspect_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  abort:    grind abort {run_id}")
        print(f"  resume:   {_resume_command(run_id=run_id, cwd=cwd, config_path=config_path)} (if safe_paths updated)")

    elif hold_type == "finding_drift":
        print()
        root_open = context.get("root_open") or []
        if root_open:
            print("Still open from the first check (what you set out to fix):")
            for item in root_open[:10]:
                print(f"  {item.get('stable_id')}  {item.get('title')}")
        steps = context.get("steps") or []
        if steps:
            print()
            print("Trail:")
            for step in steps:
                print(
                    f"  iteration {step.get('iteration')}: {len(step.get('actionable', []))} actionable, "
                    f"+{len(step.get('new', []))} new, -{len(step.get('closed', []))} closed"
                )
        print()
        print("Decision:")
        print(f"  rollback: grind restore-checkpoint {run_id}")
        print(f"  findings: grind findings --run-id {run_id}")
        print(f"  resume:   {_resume_command(run_id=run_id, cwd=cwd, config_path=config_path)}  (accept the drift and keep going)")
        print(f"  abort:    grind abort {run_id}")

    elif hold_type in ("max_iterations", "budget_exceeded", "diminishing_returns", "max_check_act_cycles"):
        print()
        if hold_type == "max_iterations":
            print(f"  iterations: {context.get('iteration')} / {context.get('max_iterations')}")
        elif hold_type == "budget_exceeded":
            print(f"  cost: ${context.get('total_cost_usd')} / limit ${context.get('budget_limit_usd')}")
        elif hold_type == "max_check_act_cycles":
            print(f"  cycles: {context.get('check_act_cycles')} / {context.get('max_check_act_cycles')}")
        elif hold_type == "diminishing_returns":
            n = len(context.get("stable_ids", []))
            print(f"  repeated findings: {n} stable ids unchanged")
        print()
        print("Decision:")
        print(f"  extend:   grind patch-policy {run_id} --max-iterations <N>  (or --budget-limit-usd <X>)")
        print(f"  resume:   {_resume_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  abort:    grind abort {run_id}")
        print(f"  findings: grind findings --run-id {run_id}")

    elif hold_type == "main_diverged":
        print()
        run_wt_path = context.get("run_worktree_path")
        run_branch = context.get("run_branch")
        run_base_sha = context.get("run_base_sha")
        if run_wt_path:
            print(f"  Workspace: {run_wt_path} (branch: {run_branch})")
        if run_base_sha:
            print(f"  Base SHA at run start: {run_base_sha}")
        diverging = context.get("diverging_commits", [])
        if diverging:
            print(f"  Commits on main since base ({len(diverging)}):")
            for sha in diverging[:5]:
                print(f"    {sha}")
        print()
        print("Decision:")
        print(f"  inspect:  {_inspect_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  resume:   {_resume_command(run_id=run_id, cwd=cwd, config_path=config_path)} (after reconciling main)")
        print(f"  abort:    grind abort {run_id}")

    elif hold_type == "supervision_blocked":
        print()
        task_verdicts = context.get("task_verdicts", {})
        hallucinating_ids = context.get("hallucinating_task_ids", [])
        if hallucinating_ids:
            print(f"  Hallucinating tasks ({len(hallucinating_ids)}):")
            for tid in hallucinating_ids:
                verdict = task_verdicts.get(tid, "HALLUCINATED") if isinstance(task_verdicts, dict) else "HALLUCINATED"
                print(f"    {tid}: {verdict}")
        print()
        print("Decision:")
        print(f"  inspect:  {_inspect_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  abort:    grind abort {run_id}")
        print(f"  findings: grind findings --run-id {run_id}")

    else:
        if hold_reason:
            print()
            print(f"Detail: {hold_reason}")
        print()
        print("Decision:")
        print(f"  details:  {_hold_reason_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  resume:   {_resume_command(run_id=run_id, cwd=cwd, config_path=config_path)}")
        print(f"  abort:    grind abort {run_id}")
        print(f"  findings: grind findings --run-id {run_id}")

    print(bar)


# Keep the old name as a thin shim so any test/external code that calls it still works.
def _print_hold_guidance(
    *,
    run_id: str,
    hold_type: str | None,
    hold_reason: str | None,
    hold_context: dict[str, object] | None,
    database_path: Path,
    artifacts_root: Path,
    db_uri: str | None,
    cwd: Path | None,
    config_path: Path | None,
) -> None:
    _print_hold_brief(
        run_id=run_id,
        hold_type=hold_type,
        hold_reason=hold_reason,
        hold_context=hold_context,
        database_path=database_path,
        artifacts_root=artifacts_root,
        db_uri=db_uri,
        cwd=cwd,
        config_path=config_path,
    )


def _background_log_path(cwd: Path, run_id: str) -> Path:
    return cwd / ".grind" / "state" / "logs" / f"{run_id}.log"


def _background_pid_path(cwd: Path, run_id: str) -> Path:
    return cwd / ".grind" / "state" / "logs" / f"{run_id}.pid"


def _spawn_background(
    *,
    argv: list[str] | None,
    cwd: Path,
    run_id: str,
    append_log: bool,
    preset_run_id: bool,
) -> dict[str, object]:
    """Start this grind command again as a detached worker and return at once.

    The worker is ``python -m grind`` (not ``sys.argv[0]``, which is some other
    program when grind is driven from a host process). It starts in the caller's
    own working directory, so every relative path in argv (--cwd, --config,
    --objective-file) means what it meant to the caller. stdin is /dev/null so a
    host's pipe (an MCP client's JSON-RPC stream) never reaches model CLIs.
    The worker is in its own session: it outlives the caller.
    """
    import subprocess

    child_argv = [sys.executable, "-m", "grind", *[a for a in (argv if argv is not None else sys.argv[1:]) if a != "--background"]]
    log_path = _background_log_path(cwd, run_id)
    pid_path = _background_pid_path(cwd, run_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "GRIND_BACKGROUND": "1"}
    if preset_run_id:
        env["GRIND_PRESET_RUN_ID"] = run_id
    with open(log_path, "a" if append_log else "w", encoding="utf-8") as log_file:
        try:
            process = subprocess.Popen(
                child_argv,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env=env,
            )
        except OSError as exc:
            raise RuntimeError(f"failed to start background worker: {exc}") from exc
    pid_path.write_text(
        json.dumps({"pid": process.pid, "run_id": run_id, "argv": child_argv}) + "\n",
        encoding="utf-8",
    )
    return {"run_id": run_id, "background": True, "pid": process.pid, "log": str(log_path), "pid_file": str(pid_path)}


def _print_background_started(*, kind: str, started: dict[str, object], as_json: bool) -> None:
    if as_json:
        print(json.dumps(started, indent=2))
        return
    run_id = started["run_id"]
    print(f"background {kind} started")
    print(f"run_id:  {run_id}")
    print(f"pid:     {started['pid']}")
    print(f"log:     {started['log']}")
    print(f"status:  grind status --run-id {run_id}")
    print(f"follow:  tail -f {started['log']}")


def _terminal_run_ids_to_prune(*, database_path: Path, db_uri: str | None, keep_last: int) -> list[str]:
    with open_state_store(database_path, db_uri=db_uri) as store:
        rows = store.connection.execute(
            """
            SELECT run_id
            FROM runs
            WHERE state IN ('completed', 'failed', 'aborted')
            ORDER BY created_at DESC
            """
        ).fetchall()
    return [row[0] for row in rows[keep_last:]]


def _prune_run_records(*, database_path: Path, db_uri: str | None, run_id: str) -> dict[str, int]:
    # Prune requires exclusive write access.  DuckDB FK constraints crash when
    # deletions from parent tables are routed through Quack's attached-catalog
    # context (the same category of Quack compat issue addressed by V7).
    # For local Quack deployments, stop the server, connect directly to the
    # DuckDB file, delete, then restart so FK verification runs against a plain
    # DuckDB connection where the path resolver works correctly.
    effective_db_uri = db_uri
    quack_token_after: str | None = None
    if db_uri and db_uri.startswith("quack:") and is_local_quack_uri(db_uri):
        from grind.state.quack import (
            _read_server_info, _terminate_pid, local_quack_runtime_dir
        )
        runtime_dir = local_quack_runtime_dir(database_path)
        info = _read_server_info(runtime_dir / "server.json")
        if info:
            _terminate_pid(int(info.get("pid", 0)))
        effective_db_uri = None  # use direct DuckDB connection

    with open_state_store(database_path, db_uri=effective_db_uri) as store:
        artifact_rows = store.artifacts.list_by_run(run_id)
        artifact_count = len(artifact_rows)
        artifact_bytes = sum(int(artifact.size_bytes or 0) for artifact in artifact_rows)
        stage_ids = [row[0] for row in store.connection.execute("SELECT stage_id FROM stages WHERE run_id = ?", [run_id]).fetchall()]
        task_ids = [row[0] for row in store.connection.execute("SELECT task_id FROM tasks WHERE run_id = ?", [run_id]).fetchall()]
        finding_ids = [row[0] for row in store.connection.execute("SELECT finding_id FROM findings WHERE run_id = ?", [run_id]).fetchall()]

        store.connection.execute("DELETE FROM adjudication_votes WHERE run_id = ?", [run_id])
        for stage_id in stage_ids:
            store.connection.execute("DELETE FROM adjudication_votes WHERE stage_id = ?", [stage_id])
        # Delete child rows that reference findings before deleting findings themselves.
        # Use explicit finding_id lists instead of subqueries to avoid Quack FK-check crashes.
        for finding_id in finding_ids:
            store.connection.execute("DELETE FROM dispositions WHERE finding_id = ?", [finding_id])
            store.connection.execute("DELETE FROM finding_evidence WHERE finding_id = ?", [finding_id])
        for stage_id in stage_ids:
            store.connection.execute("DELETE FROM dispositions WHERE stage_id = ?", [stage_id])
        store.connection.execute("DELETE FROM validations WHERE run_id = ?", [run_id])
        for stage_id in stage_ids:
            store.connection.execute("DELETE FROM validations WHERE stage_id = ?", [stage_id])
        for task_id in task_ids:
            store.connection.execute("DELETE FROM validations WHERE task_id = ?", [task_id])
        store.connection.execute("DELETE FROM model_calls WHERE run_id = ?", [run_id])
        for stage_id in stage_ids:
            store.connection.execute("DELETE FROM model_calls WHERE stage_id = ?", [stage_id])
        store.connection.execute("DELETE FROM semantic_audits WHERE run_id = ?", [run_id])
        for stage_id in stage_ids:
            store.connection.execute("DELETE FROM semantic_audits WHERE stage_id = ?", [stage_id])
        for task_id in task_ids:
            store.connection.execute("DELETE FROM semantic_audits WHERE task_id = ?", [task_id])
        store.connection.execute("DELETE FROM adjudication_panels WHERE run_id = ?", [run_id])
        for stage_id in stage_ids:
            store.connection.execute("DELETE FROM adjudication_panels WHERE stage_id = ?", [stage_id])
        for task_id in task_ids:
            store.connection.execute("DELETE FROM adjudication_panels WHERE task_id = ?", [task_id])
        store.connection.execute("DELETE FROM retrieval_index_queue WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM operator_actions WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM run_leases WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM transitions WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM workspace_checkpoints WHERE run_id = ?", [run_id])
        # Delete findings row-by-row to avoid a Quack FK-verification crash that
        # occurs when the server processes a multi-row DELETE with FK constraints.
        for finding_id in finding_ids:
            store.connection.execute("DELETE FROM findings WHERE finding_id = ?", [finding_id])
        store.connection.execute("DELETE FROM stages WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM tasks WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM artifacts WHERE run_id = ?", [run_id])
        store.connection.execute("DELETE FROM runs WHERE run_id = ?", [run_id])

    # Restart the local Quack server now that exclusive access is no longer needed.
    if effective_db_uri is None and db_uri and db_uri.startswith("quack:") and is_local_quack_uri(db_uri):
        ensure_local_quack_server(database_path, db_uri)

    return {
        "runs_pruned": 1,
        "artifacts_pruned": artifact_count,
        "artifact_bytes_pruned": artifact_bytes,
    }


def _delete_run_artifacts(*, artifacts_root: Path, run_id: str) -> None:
    run_dir = artifacts_root / run_id
    if run_dir.exists():
        shutil.rmtree(run_dir)


def _vacuum_database(*, database_path: Path, db_uri: str | None) -> None:
    # Skip VACUUM over Quack — it's a maintenance operation and not worth the
    # round-trip.  The local DuckDB file gets vacuumed naturally on next direct open.
    if db_uri and db_uri.startswith("quack:") and is_local_quack_uri(db_uri):
        return
    with open_state_store(database_path, db_uri=db_uri) as store:
        store.connection.execute("VACUUM")


def _deep_prune_aged_records(
    *,
    database_path: Path,
    db_uri: str | None,
    config: EngineConfig,
) -> dict[str, int]:
    """Delete aged-out detail records based on per-table retention windows.

    Operates only on terminal runs (completed/failed/aborted).  The run record
    itself and finding summaries are never removed here — only the bulky detail
    rows (model call tokens, semantic audit JSON, finding evidence snippets).

    Returns counts of deleted rows per table.
    """
    from datetime import datetime, timezone, timedelta

    deleted: dict[str, int] = {
        "model_calls_deleted": 0,
        "semantic_audits_deleted": 0,
        "finding_evidence_deleted": 0,
    }

    terminal_states = "('completed', 'failed', 'aborted')"
    now = datetime.now(timezone.utc)

    with open_state_store(database_path, db_uri=db_uri) as store:
        if config.retention.prune_model_call_details_after_days is not None:
            cutoff = now - timedelta(days=config.retention.prune_model_call_details_after_days)
            rows = store.connection.execute(
                f"""
                DELETE FROM model_calls
                WHERE run_id IN (
                    SELECT run_id FROM runs
                    WHERE created_at < ? AND state IN {terminal_states}
                )
                """,
                [cutoff],
            ).fetchall()
            deleted["model_calls_deleted"] = store.connection.execute(
                "SELECT changes()"
            ).fetchone()[0] or 0

        if config.retention.prune_semantic_audits_after_days is not None:
            cutoff = now - timedelta(days=config.retention.prune_semantic_audits_after_days)
            store.connection.execute(
                f"""
                DELETE FROM semantic_audits
                WHERE run_id IN (
                    SELECT run_id FROM runs
                    WHERE created_at < ? AND state IN {terminal_states}
                )
                """,
                [cutoff],
            )
            deleted["semantic_audits_deleted"] = store.connection.execute(
                "SELECT changes()"
            ).fetchone()[0] or 0

        if config.retention.prune_finding_evidence_after_days is not None:
            cutoff = now - timedelta(days=config.retention.prune_finding_evidence_after_days)
            store.connection.execute(
                f"""
                DELETE FROM finding_evidence
                WHERE finding_id IN (
                    SELECT f.finding_id FROM findings f
                    JOIN runs r ON f.run_id = r.run_id
                    WHERE r.created_at < ? AND r.state IN {terminal_states}
                )
                """,
                [cutoff],
            )
            deleted["finding_evidence_deleted"] = store.connection.execute(
                "SELECT changes()"
            ).fetchone()[0] or 0

    if any(deleted.values()):
        _vacuum_database(database_path=database_path, db_uri=db_uri)

    return deleted


def _cleanup_artifact_layout(
    *,
    database_path: Path,
    db_uri: str | None,
    artifacts_root: Path,
    quack_token: str | None = None,
    dry_run: bool = False,
) -> dict[str, object]:
    artifacts_root.mkdir(parents=True, exist_ok=True)
    orphan_files_deleted = 0
    orphan_bytes_deleted = 0
    directories_removed = 0

    with open_state_store(database_path, db_uri=db_uri, quack_token=quack_token) as store:
        artifacts = store.artifacts.list_all()
        referenced_paths = {artifacts_root / artifact.path for artifact in artifacts}

    for file_path in sorted(path for path in artifacts_root.rglob("*") if path.is_file()):
        if file_path not in referenced_paths:
            orphan_files_deleted += 1
            orphan_bytes_deleted += file_path.stat().st_size
            if not dry_run:
                file_path.unlink()

    for dir_path in sorted((path for path in artifacts_root.rglob("*") if path.is_dir()), reverse=True):
        if any(dir_path.iterdir()):
            continue
        directories_removed += 1
        if not dry_run:
            dir_path.rmdir()

    return {
        "orphan_files_deleted": orphan_files_deleted,
        "orphan_bytes_deleted": orphan_bytes_deleted,
        "directories_removed": directories_removed,
        "dry_run": dry_run,
    }


def _prune_run_ids(
    *,
    run_ids: list[str],
    database_path: Path,
    db_uri: str | None,
    artifacts_root: Path,
    retrieval_service: LanceDBRetrievalService | None,
) -> dict[str, object]:
    payload = {
        "runs_pruned": 0,
        "artifacts_pruned": 0,
        "artifact_bytes_pruned": 0,
        "retrieval_documents_pruned": 0,
        "retrieval_collections_pruned": {},
        "run_ids": run_ids,
    }
    for run_id in run_ids:
        summary = _prune_run_records(
            database_path=database_path,
            db_uri=db_uri,
            run_id=run_id,
        )
        _delete_run_artifacts(artifacts_root=artifacts_root, run_id=run_id)
        payload["runs_pruned"] += summary["runs_pruned"]
        payload["artifacts_pruned"] += summary["artifacts_pruned"]
        payload["artifact_bytes_pruned"] += summary["artifact_bytes_pruned"]

        if retrieval_service is not None:
            retrieval_summary = retrieval_service.delete_run(run_id=run_id)
            payload["retrieval_documents_pruned"] += retrieval_summary["documents_deleted"]
            collections = payload["retrieval_collections_pruned"]
            for collection, count in retrieval_summary["collections"].items():
                collections[collection] = collections.get(collection, 0) + count

    if run_ids:
        _vacuum_database(database_path=database_path, db_uri=db_uri)
    return payload


def _delete_run_artifacts_on_completion(
    *,
    cwd: Path,
    config: EngineConfig,
    run_id: str,
    final_state: str,
) -> bool:
    """Delete physical artifact files for a run that just reached a terminal state.

    Returns True if deletion was performed, False if skipped (not configured or
    not a terminal state).  DuckDB records are never touched here — only the
    .grind/artifacts/<run_id>/ directory is removed.
    """
    if not config.retention.delete_artifacts_on_completion:
        return False
    if final_state not in ("completed", "failed", "aborted"):
        return False
    _delete_run_artifacts(artifacts_root=config.artifacts_root(cwd), run_id=run_id)
    return True


def _auto_prune_if_configured(*, cwd: Path, config: EngineConfig, retrieval_service: LanceDBRetrievalService) -> dict[str, object] | None:
    if config.retention.mode != "auto":
        return None
    keep_last = config.retention.keep_last_terminal_runs
    if keep_last is None:
        return None

    run_ids = _terminal_run_ids_to_prune(
        database_path=config.state_path(cwd),
        db_uri=config.state_db_uri(),
        keep_last=keep_last,
    )
    try:
        result = _prune_run_ids(
            run_ids=run_ids,
            database_path=config.state_path(cwd),
            db_uri=config.state_db_uri(),
            artifacts_root=config.artifacts_root(cwd),
            retrieval_service=retrieval_service,
        )
        # Also run the time-based deep prune when any windows are configured.
        if any([
            config.retention.prune_model_call_details_after_days,
            config.retention.prune_semantic_audits_after_days,
            config.retention.prune_finding_evidence_after_days,
        ]):
            deep = _deep_prune_aged_records(
                database_path=config.state_path(cwd),
                db_uri=config.state_db_uri(),
                config=config,
            )
            result.update(deep)
        return result
    except Exception as exc:
        # Quack transport errors (e.g. index constraint bugs) must not turn a
        # successful run into a failure. Surface as a skipped prune.
        return {
            "runs_pruned": 0,
            "artifacts_pruned": 0,
            "artifact_bytes_pruned": 0,
            "retrieval_documents_pruned": 0,
            "retrieval_collections_pruned": {},
            "run_ids": run_ids,
            "skipped": True,
            "reason": f"auto-prune skipped for Quack transport: {exc}",
        }


def _self_host_quack_probe(*, cwd: Path, config: EngineConfig) -> dict[str, object]:
    db_uri = config.state_db_uri()
    if not db_uri or not db_uri.startswith("quack:"):
        return {
            "status": "failed",
            "reason": "self-hosting requires state.db_uri to point at a quack: URI",
            "db_uri": db_uri,
        }

    probe_suffix = secrets.token_hex(4)
    probe_run_id = f"self_host_probe_run_{probe_suffix}"
    probe_worker_id = f"self_host_probe_worker_{socket.gethostname()}_{probe_suffix}"
    database_path = config.state_path(cwd)
    quack_token: str | None = None
    if db_uri.startswith("quack:"):
        quack_token = ensure_local_quack_server(database_path, db_uri, force_restart=True)

    with open_state_store(database_path, db_uri=db_uri, quack_token=quack_token) as store:
        worker = Worker(worker_id=probe_worker_id, hostname=socket.gethostname(), pid=1)
        store.workers.register(worker)
        if store.workers.get(probe_worker_id) is None:
            return {"status": "failed", "reason": "worker registration did not persist", "db_uri": db_uri}
        store.workers.heartbeat(probe_worker_id)

        run = Run(
            run_id=probe_run_id,
            repo_path=str(cwd),
            policy_pack_path=str((cwd / ".grind").resolve()),
            policy_schema_ver="1",
            created_at=datetime(1970, 1, 1, tzinfo=timezone.utc),
            updated_at=datetime(1970, 1, 1, tzinfo=timezone.utc),
            requested_objective="self-host readiness probe",
            state=RunState.CREATED,
            operator_status=OperatorStatus.NONE,
            max_iterations=config.execution.max_iterations,
            budget_limit_usd=config.execution.budget_limit_usd,
            total_cost_usd=Decimal("0"),
        )
        store.runs.create(run)
        from grind.engine.leases import acquire_lease, release_lease
        lease = acquire_lease(store.connection, probe_run_id, probe_worker_id)
        release_lease(store.connection, lease.lease_id)

    try:
        _prune_run_records(database_path=database_path, db_uri=db_uri, run_id=probe_run_id)
    except Exception:
        pass

    return {"status": "passed", "reason": "Quack read/write probe succeeded", "db_uri": db_uri}


def _self_host_validation_probe(*, config: EngineConfig) -> dict[str, object]:
    command_reports: list[dict[str, object]] = []
    overall = "passed"
    for command in config.validation.commands:
        try:
            argv = normalize_shell_free_command(command)
            risk = classify_command(argv)
            status = "passed" if risk != "risky" else "failed"
            if status != "passed":
                overall = "failed"
            command_reports.append({
                "command": command,
                "argv": argv,
                "risk": risk,
                "status": status,
            })
        except ValidationCommandError as error:
            overall = "failed"
            command_reports.append({
                "command": command,
                "status": "failed",
                "reason": str(error),
            })
    return {"status": overall, "commands": command_reports}


def _self_host_backend_probe(*, cwd: Path, config_path: Path, strict: bool, smoke: bool) -> dict[str, object]:
    verifier = DefaultBackendVerifier()
    config = load_engine_config(config_path)
    reports: dict[str, object] = {}
    overall = VerificationOverallStatus.PASSED.value
    for role in config.models.keys():
        request = VerificationRequest(
            backend=config.models[role].provider,
            role=role,
            cwd=cwd,
            config_path=config_path,
            smoke=smoke,
            strict=strict,
        )
        report = verifier.verify(request)
        reports[role] = report.model_dump(mode="json")
        if report.overall_status == VerificationOverallStatus.FAILED:
            overall = VerificationOverallStatus.FAILED.value
        elif report.overall_status != VerificationOverallStatus.PASSED and overall == VerificationOverallStatus.PASSED.value:
            overall = VerificationOverallStatus.INCONCLUSIVE.value
    return {"status": overall, "roles": reports}


def _verify_self_host(*, cwd: Path, config_path: Path, strict: bool, smoke: bool) -> dict[str, object]:
    config = load_engine_config(config_path)
    quack = _self_host_quack_probe(cwd=cwd, config=config)
    backends = _self_host_backend_probe(cwd=cwd, config_path=config_path, strict=strict, smoke=smoke)
    validation = _self_host_validation_probe(config=config)
    statuses = {quack["status"], backends["status"], validation["status"]}
    if "failed" in statuses:
        overall = VerificationOverallStatus.FAILED.value
    elif VerificationOverallStatus.INCONCLUSIVE.value in statuses:
        overall = VerificationOverallStatus.INCONCLUSIVE.value
    else:
        overall = VerificationOverallStatus.PASSED.value
    return {
        "overall_status": overall,
        "quack": quack,
        "backends": backends,
        "validation": validation,
    }


def _survey_analytics(
    *,
    database_path: Path,
    db_uri: str | None,
    limit: int = 20,
) -> dict[str, object]:
    """Run read-only analytics against the DuckDB ledger and return a survey payload."""
    with open_state_store(database_path, db_uri=db_uri) as store:
        conn = store.connection

        # Total run count by state.
        run_states = conn.execute(
            "SELECT state, COUNT(*) FROM runs GROUP BY state ORDER BY COUNT(*) DESC"
        ).fetchall()
        total_runs = sum(r[1] for r in run_states)
        runs_by_state: dict[str, int] = {r[0]: r[1] for r in run_states}

        # Terminal run statistics (last `limit` terminal runs).
        terminal_row = conn.execute(
            """
            SELECT
                AVG(iteration_count)                   AS avg_iter,
                MAX(iteration_count)                   AS max_iter,
                AVG(CAST(total_cost_usd AS DOUBLE))    AS avg_cost,
                SUM(CAST(total_cost_usd AS DOUBLE))    AS total_cost,
                COUNT(*)                               AS n
            FROM (
                SELECT iteration_count, total_cost_usd
                FROM runs
                WHERE state IN ('completed', 'failed', 'aborted')
                ORDER BY created_at DESC
                LIMIT ?
            )
            """,
            [limit],
        ).fetchone()

        # Hold type distribution for runs currently awaiting operator.
        hold_dist = conn.execute(
            """
            SELECT current_hold_type, COUNT(*) AS n
            FROM runs
            WHERE state = 'awaiting_operator' AND current_hold_type IS NOT NULL
            GROUP BY current_hold_type
            ORDER BY n DESC
            """
        ).fetchall()

        # Historical hold type distribution: count all runs that have a
        # current_hold_type set (covers active holds and any not yet cleared).
        historical_holds = conn.execute(
            """
            SELECT current_hold_type, COUNT(*) AS n
            FROM runs
            WHERE current_hold_type IS NOT NULL
            GROUP BY current_hold_type
            ORDER BY n DESC
            """
        ).fetchall()

        # Finding category distribution across all stored findings.
        finding_dist = conn.execute(
            """
            SELECT
                category,
                COUNT(*)                                          AS total,
                SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END) AS open_count
            FROM findings
            GROUP BY category
            ORDER BY total DESC
            """
        ).fetchall()

        # Top high/critical findings that recur across runs.
        top_findings = conn.execute(
            """
            SELECT title, category, COUNT(*) AS occurrences
            FROM findings
            WHERE severity IN ('critical', 'high')
            GROUP BY title, category
            ORDER BY occurrences DESC
            LIMIT 10
            """
        ).fetchall()

        # Runs currently held (immediate attention queue).
        current_holds = conn.execute(
            """
            SELECT run_id, current_hold_type, iteration_count
            FROM runs
            WHERE state = 'awaiting_operator'
            ORDER BY updated_at DESC
            LIMIT 10
            """
        ).fetchall()

        # State distribution within the last `limit` runs (velocity snapshot).
        velocity = conn.execute(
            """
            SELECT state, COUNT(*) AS n
            FROM (SELECT state FROM runs ORDER BY created_at DESC LIMIT ?)
            GROUP BY state
            """,
            [limit],
        ).fetchall()

    avg_iter = terminal_row[0]
    max_iter = terminal_row[1]
    avg_cost = terminal_row[2]
    total_cost = terminal_row[3]
    sample_n = terminal_row[4]

    return {
        "total_runs": total_runs,
        "runs_by_state": runs_by_state,
        "terminal_stats": {
            "sample_size": sample_n or 0,
            "avg_iterations": round(float(avg_iter), 2) if avg_iter is not None else 0.0,
            "max_iterations": int(max_iter) if max_iter is not None else 0,
            "avg_cost_usd": round(float(avg_cost), 4) if avg_cost is not None else 0.0,
            "total_cost_usd": round(float(total_cost), 4) if total_cost is not None else 0.0,
        },
        "current_holds": [
            {"run_id": r[0], "hold_type": r[1], "iteration": r[2]}
            for r in current_holds
        ],
        "holds_distribution": {r[0]: r[1] for r in historical_holds},
        "awaiting_operator_by_type": {r[0]: r[1] for r in hold_dist},
        "finding_categories": [
            {"category": r[0], "total": r[1], "open": r[2]}
            for r in finding_dist
        ],
        "top_recurring_high_findings": [
            {"title": r[0], "category": r[1], "occurrences": r[2]}
            for r in top_findings
        ],
        "recent_velocity": {r[0]: r[1] for r in velocity},
    }


def _print_survey_report(report: dict[str, object]) -> None:
    """Render a survey report as a human-readable summary."""
    bar = "━" * 60
    print(bar)
    print(f"Grind Survey  —  {report['total_runs']} total run(s) in ledger")
    print(bar)

    by_state: dict[str, int] = report.get("runs_by_state", {})  # type: ignore[assignment]
    completed = by_state.get("completed", 0)
    failed = by_state.get("failed", 0)
    aborted = by_state.get("aborted", 0)
    waiting = by_state.get("awaiting_operator", 0)
    print(f"\nRun states:")
    for state, count in sorted(by_state.items(), key=lambda kv: -kv[1]):
        print(f"  {state:<22} {count}")

    ts: dict[str, object] = report.get("terminal_stats", {})  # type: ignore[assignment]
    n = ts.get("sample_size", 0)
    if n:
        print(f"\nTerminal run stats  (last {n}):")
        print(f"  avg iterations     {ts.get('avg_iterations')}")
        print(f"  max iterations     {ts.get('max_iterations')}")
        print(f"  avg cost / run     ${ts.get('avg_cost_usd')}")
        print(f"  total cost         ${ts.get('total_cost_usd')}")

    velocity: dict[str, int] = report.get("recent_velocity", {})  # type: ignore[assignment]
    v_total = sum(velocity.values())
    if v_total and n:
        v_completed = velocity.get("completed", 0)
        rate = round(100 * v_completed / v_total)
        print(f"\nRecent completion rate  ({v_total} run sample): {rate}%")

    holds_dist: dict[str, int] = report.get("holds_distribution", {})  # type: ignore[assignment]
    if holds_dist:
        print("\nHistorical hold distribution:")
        for hold_type, count in sorted(holds_dist.items(), key=lambda kv: -kv[1]):
            label = _HOLD_TYPE_LABELS.get(hold_type, hold_type.upper())
            print(f"  {label:<30} {count}×")

    categories = report.get("finding_categories", [])
    if categories:
        print("\nFinding category breakdown:")
        for row in categories:  # type: ignore[union-attr]
            print(f"  {row['category']:<28} total={row['total']}  open={row['open']}")

    top = report.get("top_recurring_high_findings", [])
    if top:
        print("\nTop recurring high/critical findings:")
        for row in top:  # type: ignore[union-attr]
            print(f"  [{row['category']}] {row['title']}  ({row['occurrences']}×)")

    current = report.get("current_holds", [])
    if current:
        print(f"\nCurrently held runs ({len(current)}):")
        for row in current:  # type: ignore[union-attr]
            label = _HOLD_TYPE_LABELS.get(row["hold_type"] or "", "UNKNOWN")
            print(f"  {row['run_id']}  [{label}]  iter={row['iteration']}")
            print(f"    grind hold-reason {row['run_id']}")
    else:
        print("\nNo runs currently held.")

    print(bar)


def _export_task_report(
    *,
    database_path: Path,
    db_uri: str | None,
    run_id: str | None,
) -> str:
    """Build a portable markdown audit report for a single run."""
    from collections import defaultdict

    with open_state_store(database_path, db_uri=db_uri) as store:
        if run_id:
            run = store.runs.get(run_id)
            if run is None:
                raise ValueError(f"run not found: {run_id}")
        else:
            recent = store.runs.list_recent(limit=1)
            if not recent:
                raise ValueError("no runs in ledger")
            run = recent[0]

        findings = store.findings.list_by_run(run.run_id)
        dispositions = store.dispositions.list_by_run(run.run_id)
        stages = store.stages.list_by_run(run.run_id)
        transitions = store.transitions.list_by_run(run.run_id)
        validations = store.validations.list_by_run(run.run_id)
        model_calls = store.model_calls.list_by_run(run.run_id)
        operator_actions = store.operator_actions.list_by_run(run.run_id)

    disposition_by_stable: dict[str, str] = {d.stable_id: d.decision.value for d in dispositions}
    cost_by_role: dict[str, object] = defaultdict(lambda: {"calls": 0, "cost": Decimal("0")})
    for mc in model_calls:
        entry = cost_by_role[mc.model_role.value]  # type: ignore[index]
        entry["calls"] += 1  # type: ignore[operator]
        entry["cost"] += mc.estimated_cost_usd or Decimal("0")  # type: ignore[operator]

    open_findings = [f for f in findings if f.status.value == "open"]
    passed_v = sum(1 for v in validations if v.status == "passed")
    failed_v = len(validations) - passed_v

    # ── header ──────────────────────────────────────────────────────────────
    lines: list[str] = [
        f"# Run Report — {run.run_id}",
        "",
        f"| Field | Value |",
        "|---|---|",
        f"| Outcome | `{run.state.value}` |",
        f"| Iterations | {run.iteration_count} |",
        f"| Total cost | ${run.total_cost_usd} |",
        f"| Repository | {run.repo_path} |",
        f"| Created | {run.created_at.strftime('%Y-%m-%d %H:%M UTC')} |",
        f"| Updated | {run.updated_at.strftime('%Y-%m-%d %H:%M UTC')} |",
        "",
        "## Objective",
        "",
        run.requested_objective.strip(),
        "",
    ]

    # ── timeline ─────────────────────────────────────────────────────────────
    lines += ["## Timeline", ""]
    for t in transitions:
        ts = t.created_at.strftime("%H:%M:%S")
        lines.append(f"- `{ts}` **{t.from_state.value}** → **{t.to_state.value}** — {t.reason}")
    lines.append("")

    # ── findings ─────────────────────────────────────────────────────────────
    lines += ["## Findings", ""]
    if findings:
        lines += [
            "| Severity | Category | Status | Disposition | Title |",
            "|---|---|---|---|---|",
        ]
        for f in findings:
            disp = disposition_by_stable.get(f.stable_id, "—")
            lines.append(
                f"| {f.severity.value} | {f.category.value} | {f.status.value} | {disp} | {f.title} |"
            )
        lines += [
            "",
            f"**{len(findings)} total** · {len(open_findings)} open · "
            f"{sum(1 for f in findings if f.status.value == 'fixed')} fixed",
        ]
    else:
        lines.append("_No findings recorded._")
    lines.append("")

    # ── validation ───────────────────────────────────────────────────────────
    lines += ["## Validation", ""]
    if validations:
        lines += [
            "| Command | Status | Return code |",
            "|---|---|---|",
        ]
        for v in validations:
            lines.append(f"| `{v.command}` | {v.status} | {v.returncode} |")
        lines += ["", f"Passed: {passed_v} · Failed: {failed_v}"]
    else:
        lines.append("_No validation records._")
    lines.append("")

    # ── cost ─────────────────────────────────────────────────────────────────
    lines += ["## Cost breakdown", ""]
    if cost_by_role:
        lines += ["| Role | Calls | Estimated cost |", "|---|---|---|"]
        for role, entry in sorted(cost_by_role.items()):
            lines.append(f"| {role} | {entry['calls']} | ${entry['cost']:.4f} |")  # type: ignore[index]
    else:
        lines.append("_No model calls recorded._")
    lines.append("")

    # ── operator actions ─────────────────────────────────────────────────────
    if operator_actions:
        lines += ["## Operator actions", ""]
        for action in operator_actions:
            ts = action.created_at.strftime("%H:%M:%S") if action.created_at else "?"
            note = f" — {action.note}" if action.note else ""
            lines.append(f"- `{ts}` **{action.action_type.value}**{note}")
        lines.append("")

    # ── stages ───────────────────────────────────────────────────────────────
    lines += ["## Stages", ""]
    if stages:
        lines += ["| Stage | Iteration | Status | Model |", "|---|---|---|---|"]
        for s in stages:
            model = s.model_name or "—"
            lines.append(f"| {s.stage_name} | {s.iteration or 1} | {s.status.value} | {model} |")
    else:
        lines.append("_No stages recorded._")
    lines.append("")

    lines += [
        "---",
        f"_Generated by grind export-task · run `{run.run_id}`_",
    ]
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="grind")
    parser.add_argument(
        "--version",
        action="version",
        version="%(prog)s 0.2.0",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level for engine activity written to stderr (default: WARNING).",
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Write structured logs to this file in addition to stderr.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init = subparsers.add_parser("init")
    init.add_argument("--cwd", type=Path)
    init.add_argument("--force", action="store_true")
    init.add_argument(
        "--preset",
        choices=list(INIT_PRESETS),
        default="free",
        help="model layout: free (zero-cost Kilo models), relay (Claude plans, cheap model executes, rival families judge), claude (Claude Code), copilot",
    )

    run = subparsers.add_parser("run")
    run.add_argument("objective", nargs="?")
    run.add_argument("--objective-file", type=Path)
    run.add_argument("--cwd", type=Path)
    run.add_argument("--config", dest="config_path", type=Path)
    run.add_argument("--policy-pack", dest="policy_pack_path", type=Path)
    run.add_argument("--background", action="store_true", help="Run in background; return immediately with run_id.")
    run.add_argument("--json", action="store_true")

    resume = subparsers.add_parser("resume")
    resume.add_argument("run_id")
    resume.add_argument("--cwd", type=Path)
    resume.add_argument("--config", dest="config_path", type=Path)
    resume.add_argument("--checkpoint-id")
    resume.add_argument("--restore-checkpoint", action="store_true")
    resume.add_argument("--background", action="store_true", help="Resume in background; return immediately.")
    resume.add_argument("--json", action="store_true")

    approve = subparsers.add_parser("approve")
    approve.add_argument("run_id")
    approve.add_argument("--reason")
    approve.add_argument("--max-iterations", type=int)
    approve.add_argument("--budget-limit-usd", type=Decimal)
    approve.add_argument("--resume", action="store_true", help="Immediately resume after approving (skips the separate grind resume call).")
    approve.add_argument("--cwd", type=Path)
    approve.add_argument("--config", dest="config_path", type=Path)
    approve.add_argument("--json", action="store_true")

    reject = subparsers.add_parser("reject")
    reject.add_argument("run_id")
    reject.add_argument("--reason")
    reject.add_argument("--cwd", type=Path)
    reject.add_argument("--config", dest="config_path", type=Path)
    reject.add_argument("--json", action="store_true")

    abort = subparsers.add_parser("abort")
    abort.add_argument("run_id")
    abort.add_argument("--reason")
    abort.add_argument("--cwd", type=Path)
    abort.add_argument("--config", dest="config_path", type=Path)
    abort.add_argument("--json", action="store_true")

    hold_reason = subparsers.add_parser("hold-reason")
    hold_reason.add_argument("run_id")
    hold_reason.add_argument("--cwd", type=Path)
    hold_reason.add_argument("--config", dest="config_path", type=Path)
    hold_reason.add_argument("--json", action="store_true")

    patch_policy = subparsers.add_parser("patch-policy")
    patch_policy.add_argument("run_id")
    patch_policy.add_argument("--reason")
    patch_policy.add_argument("--max-iterations", type=int)
    patch_policy.add_argument("--budget-limit-usd", type=Decimal)
    patch_policy.add_argument("--validation-command", action="append", dest="validation_commands")
    patch_policy.add_argument("--cwd", type=Path)
    patch_policy.add_argument("--config", dest="config_path", type=Path)
    patch_policy.add_argument("--json", action="store_true")

    restore_checkpoint = subparsers.add_parser("restore-checkpoint")
    restore_checkpoint.add_argument("run_id")
    restore_checkpoint.add_argument("--cwd", type=Path)
    restore_checkpoint.add_argument("--config", dest="config_path", type=Path)
    restore_checkpoint.add_argument("--checkpoint-id")
    restore_checkpoint.add_argument("--json", action="store_true")

    status = subparsers.add_parser("status")
    status.add_argument("--run-id")
    status.add_argument("--cwd", type=Path)
    status.add_argument("--config", dest="config_path", type=Path)
    status.add_argument("--json", action="store_true")

    findings = subparsers.add_parser("findings")
    findings.add_argument("--run-id")
    findings.add_argument("--cwd", type=Path)
    findings.add_argument("--config", dest="config_path", type=Path)
    findings.add_argument("--json", action="store_true")

    inspect = subparsers.add_parser("inspect")
    inspect.add_argument("target", nargs="?")
    inspect.add_argument("--run-id")
    inspect.add_argument("--cwd", type=Path)
    inspect.add_argument("--config", dest="config_path", type=Path)
    inspect.add_argument("--json", action="store_true")

    report = subparsers.add_parser("report")
    report.add_argument("--run-id")
    report.add_argument("--cwd", type=Path)
    report.add_argument("--config", dest="config_path", type=Path)
    report.add_argument("--json", action="store_true")

    retrieval_index = subparsers.add_parser("retrieval-index")
    retrieval_index.add_argument("--run-id")
    retrieval_index.add_argument("--cwd", type=Path)
    retrieval_index.add_argument("--config", dest="config_path", type=Path)
    retrieval_index.add_argument("--json", action="store_true")

    retrieval_search = subparsers.add_parser("retrieval-search")
    retrieval_search.add_argument("query")
    retrieval_search.add_argument("--run-id")
    retrieval_search.add_argument("--collection")
    retrieval_search.add_argument("--limit", type=int)
    retrieval_search.add_argument("--cwd", type=Path)
    retrieval_search.add_argument("--config", dest="config_path", type=Path)
    retrieval_search.add_argument("--json", action="store_true")

    prune = subparsers.add_parser("prune")
    prune.add_argument("--keep-last", type=int, default=None)
    prune.add_argument("--all", action="store_true", dest="prune_all", help="Prune every terminal run (keep-last 0). Equivalent to --keep-last 0.")
    prune.add_argument("--deep", action="store_true", dest="prune_deep", help="Also delete aged model_call, semantic_audit, and finding_evidence rows per retention config windows.")
    prune.add_argument("--cwd", type=Path)
    prune.add_argument("--config", dest="config_path", type=Path)
    prune.add_argument("--dry-run", action="store_true")
    prune.add_argument("--json", action="store_true")

    logs = subparsers.add_parser("logs")
    logs.add_argument("run_id", nargs="?", help="Run ID to show logs for; omit to list available log files.")
    logs.add_argument("--tail", type=int, default=None, help="Show last N lines only.")
    logs.add_argument("--cwd", type=Path)

    debrief = subparsers.add_parser("debrief")
    debrief.add_argument("--run-id")
    debrief.add_argument("--cwd", type=Path)
    debrief.add_argument("--config", dest="config_path", type=Path)
    debrief.add_argument("--json", action="store_true")

    verify_backend = subparsers.add_parser("verify-backend")
    verify_backend.add_argument(
        "--backend",
        choices=list(SUPPORTED_PROVIDERS),
        help="backend to verify; omit to verify all configured backends",
    )
    verify_backend.add_argument(
        "--role",
        choices=["planner", "implementer", "checker", "adjudicator", "actor", "supervisor"],
    )
    verify_backend.add_argument("--model")
    verify_backend.add_argument("--agent")
    verify_backend.add_argument("--variant")
    verify_backend.add_argument("--cwd", type=Path)
    verify_backend.add_argument("--config", dest="config_path", type=Path)

    smoke_group = verify_backend.add_mutually_exclusive_group()
    smoke_group.add_argument("--smoke", dest="smoke", action="store_true", default=True)
    smoke_group.add_argument("--no-smoke", dest="smoke", action="store_false")

    verify_backend.add_argument("--strict", action="store_true")
    verify_backend.add_argument("--json", action="store_true")

    cleanup_artifacts = subparsers.add_parser("cleanup-artifacts")
    cleanup_artifacts.add_argument("--cwd", type=Path)
    cleanup_artifacts.add_argument("--config", dest="config_path", type=Path)
    cleanup_artifacts.add_argument("--dry-run", action="store_true")
    cleanup_artifacts.add_argument("--json", action="store_true")

    verify_self_host = subparsers.add_parser("verify-self-host")
    verify_self_host.add_argument("--cwd", type=Path)
    verify_self_host.add_argument("--config", dest="config_path", type=Path)
    smoke_group2 = verify_self_host.add_mutually_exclusive_group()
    smoke_group2.add_argument("--smoke", dest="smoke", action="store_true", default=True)
    smoke_group2.add_argument("--no-smoke", dest="smoke", action="store_false")
    verify_self_host.add_argument("--strict", action="store_true")
    verify_self_host.add_argument("--json", action="store_true")

    survey = subparsers.add_parser(
        "survey",
        help="Analyse run history and surface workflow patterns from the DuckDB ledger.",
    )
    survey.add_argument("--cwd", type=Path)
    survey.add_argument("--config", dest="config_path", type=Path)
    survey.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Number of recent runs to include in trend calculations (default: 20).",
    )
    survey.add_argument("--json", action="store_true")

    export_task = subparsers.add_parser(
        "export-task",
        help="Export a complete run audit report as a portable markdown file.",
    )
    export_task.add_argument("run_id", nargs="?", help="Run ID to export; omit for most recent.")
    export_task.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Path to write the report to; omit to print to stdout.",
    )
    export_task.add_argument("--cwd", type=Path)
    export_task.add_argument("--config", dest="config_path", type=Path)

    worktrees = subparsers.add_parser(
        "worktrees",
        help="Show worktree task execution status for a run.",
    )
    worktrees.add_argument("run_id", nargs="?", help="Run ID; omit for most recent.")
    worktrees.add_argument("--cwd", type=Path)
    worktrees.add_argument("--config", dest="config_path", type=Path)
    worktrees.add_argument("--json", action="store_true")

    session_bridge = subparsers.add_parser(
        "session-bridge",
        help="Correlate AgentsView agent sessions with a grind run.",
    )
    session_bridge.add_argument("run_id", nargs="?", help="Run ID; omit for most recent.")
    session_bridge.add_argument("--run-id", dest="run_id_flag", default=None, help="Run ID (flag form; consistent with other commands).")
    session_bridge.add_argument("--agentsview-db", dest="agentsview_db", type=Path, default=None)
    session_bridge.add_argument("--cwd", type=Path)
    session_bridge.add_argument("--config", dest="config_path", type=Path)
    session_bridge.add_argument("--json", action="store_true")

    return parser


def _pid_file_status(cwd: Path, run_id: str | None, reason: str) -> dict[str, object] | None:
    """Status from a background worker's pid file, when the ledger cannot answer.

    With a plain DuckDB ledger the running worker holds the file lock for the
    whole stage, and a just-started run has no ledger row yet. The pid file still
    says whether that worker process is alive; if it died, the log tail says why.
    """
    if not run_id:
        return None
    pid_path = _background_pid_path(cwd, run_id)
    try:
        pid = int(json.loads(pid_path.read_text(encoding="utf-8"))["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    except PermissionError:
        alive = True
    payload: dict[str, object] = {
        "run_id": run_id,
        "state": None,
        "worker_alive": alive,
        "worker_state": "running" if alive else "stalled",
        "worker_pid": pid,
        "source": "pid_file",
        "detail": reason,
    }
    if alive:
        payload["note"] = "the ledger is busy or not written yet; a Quack state.db_uri gives full live status"
    else:
        log_path = _background_log_path(cwd, run_id)
        if log_path.exists():
            payload["log_tail"] = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
    return payload


def _print_payload(args: argparse.Namespace, payload: dict[str, object]) -> int:
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")
    return 0


def _fail(args: argparse.Namespace, message: object, **extra: object) -> int:
    """Report a command error and return exit code 2.

    Humans get the message on stderr. With --json, stdout also gets a parseable
    {"error": ..., "command": ...} so machine clients (skills, an MCP server) never
    have to scrape stderr.
    """
    text = str(message)
    print(text, file=sys.stderr)
    if getattr(args, "json", False):
        print(json.dumps({"error": text, "command": getattr(args, "command", None), **extra}, indent=2))
    return 2


def main(argv: list[str] | None = None) -> int:
    wants_json = "--json" in (argv if argv is not None else sys.argv[1:])
    try:
        return _run_command(argv)
    except SystemExit:
        raise
    except Exception as error:  # noqa: BLE001 - last-resort report for machine clients
        if not wants_json:
            raise
        import traceback

        traceback.print_exc(file=sys.stderr)
        print(json.dumps({"error": f"{type(error).__name__}: {error}", "unexpected": True}, indent=2))
        return 2


def _run_command(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    from grind.logging_config import configure_logging
    configure_logging(
        level=getattr(args, "log_level", "WARNING"),
        log_file=getattr(args, "log_file", None),
    )

    if args.command == "init":
        cwd = args.cwd or Path.cwd()
        try:
            config_path = init_engine_workspace(cwd, force=args.force, preset=args.preset)
        except FileExistsError as error:
            return _fail(args, str(error))

        config = load_engine_config(config_path)
        bootstrap_state_store(config.state_path(cwd), db_uri=config.state_db_uri())
        print(f"initialized: {config_path}")
        print(f"state database: {config.state_path(cwd)}")
        print(f"artifacts root: {config.artifacts_root(cwd)}")
        print(f"retention mode: {config.retention.mode}")
        print(f"model preset: {args.preset}")
        for warning in config.independence_warnings():
            print(f"warning: {warning}", file=sys.stderr)
        print(
            f"schema version: {current_schema_version(config.state_path(cwd), db_uri=config.state_db_uri())}"
        )
        return 0

    if args.command in {"run", "resume", "approve", "reject", "abort", "hold-reason", "patch-policy", "restore-checkpoint", "status", "findings", "inspect", "report", "retrieval-index", "retrieval-search", "prune", "logs", "debrief"}:
        # Absolute from here on: stages that run in temp dirs or worktrees (test
        # proof, isolated runs) must not resolve a relative --cwd against themselves.
        cwd = (args.cwd or Path.cwd()).resolve()
        config_path = args.config_path or default_engine_config_path(cwd)
        config = load_engine_config(config_path)
        try:
            orchestrator = MinimalOrchestrator(
                cwd=cwd,
                config_path=config_path,
                policy_pack_path=getattr(args, "policy_pack_path", None),
            )
        except Exception as error:
            # A background worker holding the ledger lock must not make polling fail.
            fallback = (
                _pid_file_status(cwd, getattr(args, "run_id", None), f"ledger unavailable: {error}")
                if args.command in {"status", "hold-reason"}
                else None
            )
            if fallback is None:
                raise
            return _print_payload(args, fallback)
        retrieval_service = LanceDBRetrievalService(cwd=cwd, config=config)

    if args.command == "run":
        if args.objective and args.objective_file:
            return _fail(args, "provide either an inline objective or --objective-file, not both")
        if not args.objective and not args.objective_file:
            return _fail(args, "an inline objective or --objective-file is required")

        for warning in config.independence_warnings():
            print(f"warning: {warning}", file=sys.stderr)

        if args.objective_file:
            objective = args.objective_file.read_text(encoding="utf-8")
            source_kind = TaskSourceKind.FILE
        else:
            objective = args.objective
            source_kind = TaskSourceKind.INLINE

        # --background: pre-generate run_id, start a detached worker, return immediately.
        if getattr(args, "background", False):
            from grind.engine.orchestrator import generate_run_id

            started = _spawn_background(
                argv=argv, cwd=cwd, run_id=generate_run_id(), append_log=False, preset_run_id=True
            )
            _print_background_started(kind="run", started=started, as_json=args.json)
            return 0

        preset_run_id = os.environ.get("GRIND_PRESET_RUN_ID") or None
        outcome = orchestrator.run(objective=objective, source_kind=source_kind, run_id=preset_run_id)

        payload = {
            "run_id": outcome.run_id,
            "task_id": outcome.task_id,
            "planning_stage_id": outcome.planning_stage_id,
            "checkpoint_id": outcome.checkpoint_id,
            "final_state": outcome.final_state.value,
            "operator_status": outcome.operator_status.value,
            "hold_type": outcome.hold_type,
            "hold_reason": outcome.hold_reason,
            "hold_context": outcome.hold_context,
            "database_path": str(outcome.database_path),
            "artifacts_root": str(outcome.artifacts_root),
        }
        if outcome.hold_type == "plan_review":
            payload["review_paths"] = _plan_review_paths(
                database_path=outcome.database_path,
                artifacts_root=outcome.artifacts_root,
                hold_context=outcome.hold_context,
                db_uri=config.state_db_uri(),
            )
        auto_prune = _auto_prune_if_configured(cwd=cwd, config=config, retrieval_service=retrieval_service)
        if auto_prune is not None:
            payload["auto_prune"] = auto_prune
        _delete_run_artifacts_on_completion(
            cwd=cwd, config=config, run_id=outcome.run_id,
            final_state=outcome.final_state.value,
        )
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"run_id: {outcome.run_id}")
            print(f"status: {outcome.final_state.value}")
            _print_hold_brief(
                run_id=outcome.run_id,
                hold_type=outcome.hold_type,
                hold_reason=outcome.hold_reason,
                hold_context=outcome.hold_context,
                database_path=outcome.database_path,
                artifacts_root=outcome.artifacts_root,
                db_uri=config.state_db_uri(),
                cwd=args.cwd,
                config_path=args.config_path,
            )
        return 0

    if args.command == "resume":
        if getattr(args, "background", False):
            started = _spawn_background(
                argv=argv, cwd=cwd, run_id=args.run_id, append_log=True, preset_run_id=False
            )
            _print_background_started(kind="resume", started=started, as_json=args.json)
            return 0

        try:
            outcome = orchestrator.resume(
                run_id=args.run_id,
                checkpoint_id=args.checkpoint_id,
                restore_checkpoint=args.restore_checkpoint,
            )
        except ValueError as error:
            msg = str(error)
            # Give a helpful message when someone calls resume on a terminal run.
            if "run is not awaiting operator input:" in msg:
                state = msg.split(":", 1)[-1].strip()
                terminal_hint = {
                    "completed": "grind debrief   (write session summary)",
                    "failed": "grind inspect   (view artifacts)",
                    "aborted": "grind run \"...\"  (start fresh)",
                }
                hint = terminal_hint.get(state, "grind status --run-id " + args.run_id)
                print(f"Next: {hint}", file=sys.stderr)
                return _fail(args, f"run is already {state.upper()} — nothing to resume.", state=state, next=hint)
            return _fail(args, msg)

        payload = {
            "run_id": outcome.run_id,
            "task_id": outcome.task_id,
            "validation_stage_id": outcome.validation_stage_id,
            "final_state": outcome.final_state.value,
            "operator_status": outcome.operator_status.value,
            "hold_type": outcome.hold_type,
            "hold_reason": outcome.hold_reason,
            "hold_context": outcome.hold_context,
            "restored_checkpoint_id": outcome.restored_checkpoint_id,
            "database_path": str(outcome.database_path),
            "artifacts_root": str(outcome.artifacts_root),
        }
        if outcome.hold_type == "plan_review":
            payload["review_paths"] = _plan_review_paths(
                database_path=outcome.database_path,
                artifacts_root=outcome.artifacts_root,
                hold_context=outcome.hold_context,
                db_uri=config.state_db_uri(),
            )
        auto_prune = _auto_prune_if_configured(cwd=cwd, config=config, retrieval_service=retrieval_service)
        if auto_prune is not None:
            payload["auto_prune"] = auto_prune
        _delete_run_artifacts_on_completion(
            cwd=cwd, config=config, run_id=outcome.run_id,
            final_state=outcome.final_state.value,
        )
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"run_id: {outcome.run_id}")
            print(f"status: {outcome.final_state.value}")
            if outcome.restored_checkpoint_id:
                print(f"restored_checkpoint_id: {outcome.restored_checkpoint_id}")
            _print_hold_brief(
                run_id=outcome.run_id,
                hold_type=outcome.hold_type,
                hold_reason=outcome.hold_reason,
                hold_context=outcome.hold_context,
                database_path=outcome.database_path,
                artifacts_root=outcome.artifacts_root,
                db_uri=config.state_db_uri(),
                cwd=args.cwd,
                config_path=args.config_path,
            )
        return 0

    if args.command == "prune":
        prune_all = getattr(args, "prune_all", False)
        keep_last = getattr(args, "keep_last", None)

        if prune_all:
            keep_last = 0
        elif keep_last is None:
            return _fail(args, "specify --keep-last N or --all")
        elif keep_last < 0:
            return _fail(args, "--keep-last must be >= 0")

        run_ids = _terminal_run_ids_to_prune(
            database_path=config.state_path(cwd),
            db_uri=config.state_db_uri(),
            keep_last=keep_last,
        )
        payload = {
            "keep_last": keep_last,
            "dry_run": args.dry_run,
            "run_ids": run_ids,
        }
        if not args.dry_run:
            payload.update(
                _prune_run_ids(
                    run_ids=run_ids,
                    database_path=config.state_path(cwd),
                    db_uri=config.state_db_uri(),
                    artifacts_root=config.artifacts_root(cwd),
                    retrieval_service=retrieval_service,
                )
            )
            # --deep: also age out detail rows per retention config windows.
            if getattr(args, "prune_deep", False) or any([
                config.retention.prune_model_call_details_after_days,
                config.retention.prune_semantic_audits_after_days,
                config.retention.prune_finding_evidence_after_days,
            ]):
                deep = _deep_prune_aged_records(
                    database_path=config.state_path(cwd),
                    db_uri=config.state_db_uri(),
                    config=config,
                )
                payload.update(deep)
        else:
            payload.update(
                {
                    "runs_pruned": 0,
                    "artifacts_pruned": 0,
                    "artifact_bytes_pruned": 0,
                    "retrieval_documents_pruned": 0,
                    "retrieval_collections_pruned": {},
                }
            )

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"runs selected: {len(run_ids)}")
            print(f"keep last terminal runs: {keep_last}")
            if args.dry_run:
                print("mode: dry_run")
            else:
                print(f"runs pruned: {payload['runs_pruned']}")
                print(f"artifacts pruned: {payload['artifacts_pruned']}")
                print(f"artifact bytes pruned: {payload['artifact_bytes_pruned']}")
                print(f"retrieval documents pruned: {payload['retrieval_documents_pruned']}")
                if "model_calls_deleted" in payload:
                    print(f"model_calls aged out: {payload['model_calls_deleted']}")
                    print(f"semantic_audits aged out: {payload['semantic_audits_deleted']}")
                    print(f"finding_evidence aged out: {payload['finding_evidence_deleted']}")
            for run_id in run_ids:
                print(f"run_id: {run_id}")
        return 0

    if args.command == "approve":
        try:
            payload = orchestrator.approve(
                run_id=args.run_id,
                note=args.reason,
                max_iterations=args.max_iterations,
                budget_limit_usd=args.budget_limit_usd,
            )
        except ValueError as error:
            return _fail(args, str(error))

        auto_prune = _auto_prune_if_configured(cwd=cwd, config=config, retrieval_service=retrieval_service)
        if auto_prune is not None:
            payload["auto_prune"] = auto_prune

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")

        if getattr(args, "resume", False):
            try:
                resume_outcome = orchestrator.resume(run_id=args.run_id)
            except ValueError as error:
                return _fail(args, str(error))
            if args.json:
                resume_payload = {
                    "run_id": resume_outcome.run_id,
                    "final_state": resume_outcome.final_state.value,
                    "hold_type": resume_outcome.hold_type,
                    "hold_reason": resume_outcome.hold_reason,
                }
                print(json.dumps(resume_payload, indent=2))
            else:
                print(f"run_id: {resume_outcome.run_id}")
                print(f"status: {resume_outcome.final_state.value}")
                _print_hold_brief(
                    run_id=resume_outcome.run_id,
                    hold_type=resume_outcome.hold_type,
                    hold_reason=resume_outcome.hold_reason,
                    hold_context=resume_outcome.hold_context,
                    database_path=config.state_path(cwd),
                    artifacts_root=config.artifacts_root(cwd),
                    db_uri=config.state_db_uri(),
                    cwd=args.cwd,
                    config_path=args.config_path,
                )

        return 0

    if args.command == "reject":
        try:
            payload = orchestrator.reject(run_id=args.run_id, note=args.reason)
        except ValueError as error:
            return _fail(args, str(error))

        auto_prune = _auto_prune_if_configured(cwd=cwd, config=config, retrieval_service=retrieval_service)
        if auto_prune is not None:
            payload["auto_prune"] = auto_prune

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")
        return 0

    if args.command == "abort":
        try:
            payload = orchestrator.abort(run_id=args.run_id, note=args.reason)
        except ValueError as error:
            return _fail(args, str(error))

        auto_prune = _auto_prune_if_configured(cwd=cwd, config=config, retrieval_service=retrieval_service)
        if auto_prune is not None:
            payload["auto_prune"] = auto_prune

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")
        return 0

    if args.command == "hold-reason":
        try:
            payload = orchestrator.hold_reason(run_id=args.run_id)
        except Exception as error:
            fallback = _pid_file_status(cwd, args.run_id, f"ledger unavailable: {error}")
            if fallback is not None:
                return _print_payload(args, fallback)
            if isinstance(error, ValueError):
                return _fail(args, str(error))
            raise

        # Terminal states have no hold — print a completion summary instead.
        terminal_states = {"completed", "failed", "aborted"}
        run_state = payload.get("state", "")
        if run_state in terminal_states:
            if args.json:
                print(json.dumps(payload, indent=2))
            else:
                icon = "✓" if run_state == "completed" else "✗"
                bar = "━" * 60
                print(bar)
                print(f"Run:    {payload['run_id']}")
                print(f"State:  {run_state.upper()}  {icon}")
                print()
                print("This run has reached a terminal state — there is no active hold.")
                print()
                if run_state == "completed":
                    print("Next:   grind debrief           (write session summary)")
                    print("        grind session-bridge    (link AgentsView sessions)")
                    print("        grind run \"...\"         (start a new run)")
                elif run_state == "failed":
                    print("Next:   grind inspect           (view artifacts)")
                    print("        grind run \"...\"         (retry with a new run)")
                else:
                    print("Next:   grind run \"...\"         (start a new run)")
                print(bar)
            return 0

        if payload.get("hold_type") == "plan_review":
            payload["review_paths"] = _plan_review_paths(
                database_path=config.state_path(cwd),
                artifacts_root=config.artifacts_root(cwd),
                hold_context=payload.get("hold_context"),
                db_uri=config.state_db_uri(),
            )

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            _print_hold_brief(
                run_id=payload["run_id"],
                hold_type=payload.get("hold_type"),
                hold_reason=payload.get("hold_reason"),
                hold_context=payload.get("hold_context"),
                database_path=config.state_path(cwd),
                artifacts_root=config.artifacts_root(cwd),
                db_uri=config.state_db_uri(),
                cwd=args.cwd,
                config_path=args.config_path,
            )
        return 0

    if args.command == "patch-policy":
        try:
            payload = orchestrator.patch_policy(
                run_id=args.run_id,
                note=args.reason,
                max_iterations=args.max_iterations,
                budget_limit_usd=args.budget_limit_usd,
                validation_commands_override=args.validation_commands,
            )
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")
        return 0

    if args.command == "restore-checkpoint":
        try:
            checkpoint = orchestrator.restore_checkpoint(
                run_id=args.run_id,
                checkpoint_id=args.checkpoint_id,
            )
        except ValueError as error:
            return _fail(args, str(error))

        payload = {
            "run_id": checkpoint.run_id,
            "checkpoint_id": checkpoint.checkpoint_id,
            "status": checkpoint.status.value,
            "artifact_id": checkpoint.artifact_id,
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"run_id: {checkpoint.run_id}")
            print(f"checkpoint_id: {checkpoint.checkpoint_id}")
            print(f"status: {checkpoint.status}")
            print(f"artifact_id: {checkpoint.artifact_id}")
        return 0

    if args.command == "status":
        try:
            payload = orchestrator.status(run_id=args.run_id)
        except Exception as error:
            fallback = _pid_file_status(cwd, args.run_id, f"ledger unavailable: {error}")
            if fallback is not None:
                return _print_payload(args, fallback)
            if isinstance(error, ValueError):
                return _fail(args, str(error))
            raise

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")
            # Surface session worktree path when active
            wt_path = payload.get("run_worktree_path")
            wt_branch = payload.get("run_branch")
            wt_head = payload.get("run_head_sha")
            if wt_path:
                print(f"Workspace: {wt_path} (branch: {wt_branch}, head: {wt_head})")
        return 0

    if args.command == "findings":
        try:
            payload = orchestrator.findings(run_id=args.run_id)
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            if not payload:
                print("no findings")
            for finding in payload:
                print(f"{finding['severity']} {finding['status']} {finding['title']}")
        return 0

    if args.command == "inspect":
        try:
            payload = orchestrator.inspect(run_id=args.run_id, selector=args.target)
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            artifacts = payload.get("artifacts")
            if isinstance(artifacts, list):
                for artifact in artifacts:
                    print(f"{artifact['artifact_id']} {artifact['artifact_type']} {artifact['path']}")
            else:
                artifact = payload.get("artifact")
                if artifact is not None:
                    print(f"artifact_id: {artifact['artifact_id']}")
                    print(f"artifact_type: {artifact['artifact_type']}")
                    print(f"path: {artifact['path']}")
                content = payload.get("content")
                if content is not None:
                    if isinstance(content, (dict, list)):
                        print(json.dumps(content, indent=2))
                    else:
                        print(content)
        return 0

    if args.command == "report":
        try:
            payload = orchestrator.report(run_id=args.run_id)
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(json.dumps(payload, indent=2))
        return 0

    if args.command == "retrieval-index":
        try:
            run_id = args.run_id or orchestrator.status()["run_id"]
            payload = retrieval_service.index_run(run_id=run_id)
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for key, value in payload.items():
                print(f"{key}: {value}")
        return 0

    if args.command == "retrieval-search":
        try:
            payload = retrieval_service.search(
                query=args.query,
                run_id=args.run_id,
                collection=args.collection,
                limit=args.limit,
            )
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for result in payload["results"]:
                print(f"{result['collection']} {result['chunk_id']} {result['score']}")
                print(result["chunk_text"])
        return 0

    if args.command == "cleanup-artifacts":
        cwd = args.cwd or Path.cwd()
        config_path = args.config_path or default_engine_config_path(cwd)
        config = load_engine_config(config_path)
        payload = _cleanup_artifact_layout(
            database_path=config.state_path(cwd),
            db_uri=config.state_db_uri(),
            artifacts_root=config.artifacts_root(cwd),
            dry_run=args.dry_run,
        )
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"orphan_files_deleted: {payload['orphan_files_deleted']}")
            print(f"orphan_bytes_deleted: {payload['orphan_bytes_deleted']}")
            print(f"directories_removed: {payload['directories_removed']}")
        return 0

    if args.command == "logs":
        logs_cwd = getattr(args, "cwd", None) or Path.cwd()
        logs_dir = logs_cwd / ".grind" / "state" / "logs"
        if args.run_id:
            log_path = logs_dir / f"{args.run_id}.log"
            if not log_path.exists():
                return _fail(args, f"no log file found for run {args.run_id!r}")
            lines = log_path.read_text(encoding="utf-8").splitlines()
            if args.tail is not None:
                lines = lines[-args.tail:]
            print("\n".join(lines))
        else:
            if not logs_dir.exists():
                print("no background logs found (no .grind/state/logs/ directory)")
                return 0
            log_files = sorted(logs_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            if not log_files:
                print("no background logs found")
            else:
                for log_file in log_files:
                    run_id = log_file.stem
                    size_kb = log_file.stat().st_size // 1024
                    print(f"{run_id}  {size_kb}KB  {log_file}")
        return 0

    if args.command == "debrief":
        try:
            payload = orchestrator.debrief(run_id=args.run_id)
        except ValueError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"session_file: {payload['session_file']}")
            print(f"run_id: {payload['run_id']}")
            print(f"outcome: {payload['state']}")
            print(f"findings: {payload['finding_count']} total · {payload['fixed_count']} fixed · {payload['open_finding_count']} open")
            print(f"cost: ${payload['total_cost_usd']}")
        return 0

    if args.command == "verify-self-host":
        cwd = args.cwd or Path.cwd()
        config_path = args.config_path or default_engine_config_path(cwd)
        payload = _verify_self_host(cwd=cwd, config_path=config_path, strict=args.strict, smoke=args.smoke)
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"overall_status: {payload['overall_status']}")
            print(f"quack: {payload['quack']['status']}")
            print(f"backends: {payload['backends']['status']}")
            print(f"validation: {payload['validation']['status']}")
        if payload["overall_status"] == VerificationOverallStatus.FAILED.value:
            return 1
        if payload["overall_status"] != VerificationOverallStatus.PASSED.value:
            return 2
        return 0

    if args.command == "survey":
        cwd = args.cwd or Path.cwd()
        config_path = args.config_path or default_engine_config_path(cwd)
        config = load_engine_config(config_path)
        database_path = config.state_path(cwd)
        if not database_path.exists():
            return _fail(args, "no grind state database found — run `grind init` first")
        report = _survey_analytics(
            database_path=database_path,
            db_uri=config.state_db_uri(),
            limit=args.limit,
        )
        if args.json:
            print(json.dumps(report, indent=2, default=str))
        else:
            _print_survey_report(report)
        return 0

    if args.command == "export-task":
        cwd = args.cwd or Path.cwd()
        config_path = args.config_path or default_engine_config_path(cwd)
        config = load_engine_config(config_path)
        database_path = config.state_path(cwd)
        if not database_path.exists():
            return _fail(args, "no grind state database found — run `grind init` first")
        try:
            report_md = _export_task_report(
                database_path=database_path,
                db_uri=config.state_db_uri(),
                run_id=getattr(args, "run_id", None),
            )
        except ValueError as err:
            return _fail(args, str(err))
        output_path: Path | None = getattr(args, "output", None)
        if output_path:
            output_path.write_text(report_md, encoding="utf-8")
            print(f"exported: {output_path}")
        else:
            print(report_md, end="")
        return 0

    if args.command == "worktrees":
        cwd = args.cwd or Path.cwd()
        config_path = args.config_path or default_engine_config_path(cwd)
        config = load_engine_config(config_path)
        database_path = config.state_path(cwd)
        if not database_path.exists():
            return _fail(args, "no grind state database found — run `grind init` first")
        run_id_arg = getattr(args, "run_id", None)
        with open_state_store(database_path, db_uri=config.state_db_uri()) as store:
            if run_id_arg:
                run = store.runs.get(run_id_arg)
                if run is None:
                    return _fail(args, f"run not found: {run_id_arg}")
                target_run_id = run_id_arg
            else:
                recent = store.runs.list_recent(limit=1)
                if not recent:
                    return _fail(args, "no runs in ledger")
                target_run_id = recent[0].run_id
            executions = store.task_executions.list_by_run(target_run_id)

        if args.json:
            payload = {
                "run_id": target_run_id,
                "executions": [
                    {
                        "execution_id": e.execution_id,
                        "task_id": e.task_id,
                        "branch": e.branch,
                        "worktree_path": e.worktree_path,
                        "status": e.status.value,
                        "error": e.error,
                        "started_at": e.started_at.isoformat() if e.started_at else None,
                        "completed_at": e.completed_at.isoformat() if e.completed_at else None,
                    }
                    for e in executions
                ],
            }
            print(json.dumps(payload, indent=2))
        else:
            bar = "━" * 60
            print(bar)
            print(f"Worktree executions — run {target_run_id}")
            print(bar)
            if not executions:
                print("No worktree task executions recorded for this run.")
                print("(Worktrees are only created when parallelism.enabled=true and")
                print(" the planner emits a valid task_decomposition block.)")
            else:
                header = f"  {'task_id':<14} {'status':<12} {'branch':<40} {'error'}"
                print(header)
                print("  " + "─" * 80)
                for e in executions:
                    err_short = (e.error or "")[:40]
                    print(f"  {e.task_id:<14} {e.status.value:<12} {(e.branch or '—'):<40} {err_short}")
            print(bar)
        return 0

    if args.command == "session-bridge":
        from grind.providers.agentsview import AgentsViewBridge, AgentsViewBridgeError
        import secrets as _secrets

        cwd = args.cwd or Path.cwd()
        config_path = args.config_path or default_engine_config_path(cwd)
        config = load_engine_config(config_path)
        database_path = config.state_path(cwd)

        # --run-id flag takes precedence over positional run_id argument.
        resolved_run_id: str | None = getattr(args, "run_id_flag", None) or getattr(args, "run_id", None)

        # DB path resolution: --agentsview-db > env var > ~/.agentsview/sessions.duckdb
        db_path: Path | None = args.agentsview_db
        if db_path is None:
            env_val = os.environ.get("AGENTSVIEW_DUCKDB_PATH")
            if env_val:
                db_path = Path(env_val)
        if db_path is None:
            db_path = Path.home() / ".agentsview" / "sessions.duckdb"

        if not db_path.exists():
            print("no AgentsView DuckDB mirror found — run: agentsview duckdb push")
            return 0

        try:
            bridge = AgentsViewBridge(db_path=db_path)
        except AgentsViewBridgeError as exc:
            print(str(exc))
            return 0

        # Resolve run
        if not database_path.exists():
            return _fail(args, "no grind state database found — run `grind init` first")

        with open_state_store(database_path, db_uri=config.state_db_uri()) as store:
            if resolved_run_id:
                run = store.runs.get(resolved_run_id)
                if run is None:
                    return _fail(args, f"run not found: {resolved_run_id}")
            else:
                recent = store.runs.list_recent(limit=1)
                if not recent:
                    return _fail(args, "no runs in ledger")
                run = recent[0]

        sessions = bridge.sessions_for_run(run=run)

        # Write artifacts + enqueue retrieval for each session
        if sessions:
            from grind.artifacts import LocalArtifactStore
            artifacts_root = config.artifacts_root(cwd)
            artifact_store = LocalArtifactStore(artifacts_root)
            with open_state_store(database_path, db_uri=config.state_db_uri()) as store:
                for session in sessions:
                    session_id_slug = str(session["id"])[:16]
                    artifact_id = f"agentsview_session_{session_id_slug}_{_secrets.token_hex(4)}"
                    artifact = artifact_store.write_text(
                        run_id=run.run_id,
                        artifact_id=artifact_id,
                        artifact_type="agentsview_session",
                        content=bridge.session_summary_text(session),
                    )
                    store.artifacts.create(artifact)
                    store.retrieval_queue.create(
                        RetrievalQueueRecord(
                            queue_id=f"queue_{_secrets.token_hex(8)}",
                            run_id=run.run_id,
                            artifact_id=artifact_id,
                            collection="run_summaries",
                        )
                    )

        if args.json:
            print(json.dumps(
                {
                    "run_id": run.run_id,
                    "sessions": [
                        {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in s.items()}
                        for s in sessions
                    ],
                },
                indent=2,
            ))
        else:
            if not sessions:
                print(f"no AgentsView sessions overlap with run {run.run_id}")
            else:
                bar = "━" * 80
                print(bar)
                print(
                    f"{'session id':<36} {'agent':<18} {'started_at':<22} "
                    f"{'ended_at':<22} {'tokens':>8} {'outcome':<12} {'health'}"
                )
                print(bar)
                for s in sessions:
                    tokens_str = str(s.get("total_output_tokens") or "—")
                    print(
                        f"{s['id']:<36} {(s['agent'] or ''):<18} "
                        f"{str(s['started_at'])[:19]:<22} {str(s['ended_at'])[:19]:<22} "
                        f"{tokens_str.rjust(8)} {(s['outcome'] or ''):<12} {s.get('health_grade') or ''}"
                    )
                print(bar)
        return 0

    if args.command != "verify-backend":
        parser.error(f"unsupported command: {args.command}")

    if args.backend:
        backends: list[str] = [args.backend]
    else:
        # Verify what this repo is actually configured to use, not every backend
        # Grind knows about: an uninstalled, unused CLI is not a failure.
        verify_cwd = args.cwd or Path.cwd()
        verify_config = load_engine_config(args.config_path or default_engine_config_path(verify_cwd))
        backends = sorted({profile.provider for profile in verify_config.models.values()}) or list(SUPPORTED_PROVIDERS)

    verifier = DefaultBackendVerifier()
    worst_exit = 0

    for backend in backends:
        request = VerificationRequest(
            backend=backend,
            role=args.role,
            model=args.model,
            agent=args.agent,
            variant=args.variant,
            cwd=args.cwd,
            config_path=args.config_path,
            smoke=args.smoke,
            strict=args.strict,
        )

        try:
            report = verifier.verify(request)
        except VerificationConfigError as error:
            return _fail(args, str(error))

        if args.json:
            print(json.dumps(report.model_dump(mode="json"), indent=2))
        else:
            print(f"backend: {report.backend}")
            print(f"role: {report.role or '-'}")
            print(f"overall_status: {report.overall_status}")
            for probe in report.probes:
                print(f"- {probe.probe_id}: {probe.status} ({probe.status_reason})")

        if report.overall_status == VerificationOverallStatus.FAILED:
            worst_exit = max(worst_exit, 1)
        elif report.overall_status != VerificationOverallStatus.PASSED:
            worst_exit = max(worst_exit, 2)

        if len(backends) > 1:
            print()

    return worst_exit
