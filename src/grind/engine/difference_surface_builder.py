from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
import difflib
from fnmatch import fnmatch
from hashlib import sha256
from io import BytesIO
import tarfile
from pathlib import Path
import subprocess

from grind.engine.checkpoints import EXCLUDED_PATHS
from grind.engine.test_proof import TestProofOptions, is_test_file, is_test_support_file, prove_tests
from grind.models import DifferenceSurface, Finding, FindingStatus, Run, Task
from grind.validation import ValidationExecutionResult


@dataclass(frozen=True)
class DifferenceSurfaceBuildResult:
    surface: DifferenceSurface
    capability_level: str
    unsupported_checks: list[str]
    authoritative_touched_files: list[str]
    added_files: list[str]
    modified_files: list[str]
    removed_files: list[str]
    existing_reported_files: list[str]
    missing_reported_files: list[str]
    reported_but_unchanged_files: list[str]
    unreported_changed_files: list[str]
    git_touched_files: list[str]
    diff_stats: dict[str, dict[str, int]] = field(default_factory=dict)
    claim_ledger: list[dict[str, object]] = field(default_factory=list)


# Budgets for the content-level part of the surface.  The checker must see the
# actual change to judge it, but an unbounded diff blows the prompt and buries
# the signal, so hunks are capped per file and in total.
MAX_HUNK_CHARS_PER_FILE = 6_000
MAX_HUNK_CHARS_TOTAL = 40_000
MAX_DIFFABLE_BYTES = 512_000

# Keys in observed_delta that come from the maker (model self-report).  These
# are advisory and are the only keys stripped for a fresh-context checker.
IMPLEMENTER_REPORTED_KEYS = frozenset(
    {
        "reported_touched_files",
        "reported_touched_symbols",
        "validation_hints",
        "claims_made",
        "open_uncertainties",
        "artifact_refs",
        "triage",
        "remaining_open_issues",
        "new_uncertainties",
        "existing_reported_files",
        "missing_reported_files",
        "reported_but_unchanged_files",
        "unreported_changed_files",
    }
)


def strip_implementer_report(surface: DifferenceSurface) -> DifferenceSurface:
    """Return a copy of *surface* with only engine-authoritative facts.

    A fresh-context checker must not be primed by what the maker *said* it did,
    but it still needs to see what the engine *observed* changed.
    """
    observed = {
        key: value
        for key, value in surface.observed_delta.items()
        if key not in IMPLEMENTER_REPORTED_KEYS
    }
    evidence = {
        key: value
        for key, value in surface.evidence_delta.items()
        if key not in {"claims", "claim_count", "claims_with_evidence", "claims_anchored", "claims_unanchored", "claims_contradicted"}
    }
    risk = {
        key: value
        for key, value in surface.risk_delta.items()
        if key not in {"missing_reported_files", "reported_but_unchanged_files", "unreported_changed_files", "unanchored_claims", "contradicted_claims"}
    }
    return surface.model_copy(update={"observed_delta": observed, "evidence_delta": evidence, "risk_delta": risk})


def build_difference_surface(
    *,
    cwd: Path,
    run: Run,
    task: Task,
    iteration: int,
    observed_delta: dict[str, object],
    validation_results: list[ValidationExecutionResult],
    open_findings: list[Finding],
    baseline_snapshot_path: Path | None,
    stop_on_failure: bool,
    scope_excludes: Sequence[str] = (),
    finding_trail: dict[str, object] | None = None,
    previously_passing_commands: Sequence[str] = (),
    test_proof: TestProofOptions | None = None,
) -> DifferenceSurfaceBuildResult:
    reported_touched_files = [str(path) for path in observed_delta.get("reported_touched_files", [])]
    current_snapshot = _snapshot_workspace(cwd, scope_excludes=scope_excludes)
    baseline_snapshot = (
        _snapshot_tarball(baseline_snapshot_path, scope_excludes=scope_excludes)
        if baseline_snapshot_path
        else {}
    )

    added_files = sorted(path for path in current_snapshot if path not in baseline_snapshot)
    removed_files = sorted(path for path in baseline_snapshot if path not in current_snapshot)
    modified_files = sorted(
        path
        for path, digest in current_snapshot.items()
        if path in baseline_snapshot and baseline_snapshot[path] != digest
    )
    git_touched_files = _git_touched_files(cwd, scope_excludes=scope_excludes)
    authoritative_touched_files = sorted(set(added_files + modified_files + removed_files + git_touched_files))

    # If the implementer reported no touched files but there are git-touched files,
    # treat the git-touched set as implicitly reported.  This prevents the checker
    # from flagging every changed file as "unreported" just because the model omitted
    # the touched_files list in its response.
    effective_reported = reported_touched_files or (git_touched_files if git_touched_files else [])

    existing_reported_files = sorted(path for path in effective_reported if path in current_snapshot)
    missing_reported_files = sorted(path for path in effective_reported if path not in current_snapshot)
    reported_but_unchanged_files = sorted(
        path for path in existing_reported_files if path not in authoritative_touched_files
    )
    unreported_changed_files = sorted(
        path for path in authoritative_touched_files if path not in effective_reported
    )

    diff_stats, hunks, hunks_truncated = _content_delta(
        cwd=cwd,
        baseline_snapshot_path=baseline_snapshot_path,
        added_files=added_files,
        modified_files=modified_files,
        removed_files=removed_files,
    )
    passed_before = set(previously_passing_commands)
    regressions = sorted(
        result.command for result in validation_results if result.returncode != 0 and result.command in passed_before
    )
    proof: dict[str, object] | None = None
    if test_proof is not None:
        test_paths = {path for path in modified_files if is_test_file(path)}
        proof = prove_tests(
            cwd=cwd,
            baseline_snapshot_path=baseline_snapshot_path,
            added_files=added_files,
            modified_files=modified_files,
            baseline_texts=_tarball_texts(baseline_snapshot_path, test_paths) if baseline_snapshot_path else {},
            read_current=lambda path: _read_text(cwd / path),
            options=test_proof,
        )
    churn_added = sum(stat["added"] for stat in diff_stats.values())
    churn_removed = sum(stat["removed"] for stat in diff_stats.values())

    validation_summary = [
        {
            "command": result.command,
            "exit_code": result.returncode,
            "status": "passed" if result.returncode == 0 else "failed",
        }
        for result in validation_results
    ]
    claims = [claim for claim in observed_delta.get("claims_made", []) if isinstance(claim, dict)]
    claim_ledger = _anchor_claims(
        claims,
        touched_files=authoritative_touched_files,
        missing_files=missing_reported_files,
        validation_results=validation_results,
    )
    unanchored_claims = [entry for entry in claim_ledger if entry["status"] == "unanchored"]
    contradicted_claims = [entry for entry in claim_ledger if entry["status"] == "contradicted"]
    capability_parts = ["filesystem"]
    if baseline_snapshot_path is not None:
        capability_parts.append("baseline_snapshot")
    if git_touched_files:
        capability_parts.append("git")
    if diff_stats:
        capability_parts.append("content_diff")
    if proof is not None and proof.get("status") == "completed":
        capability_parts.append("test_proof")
    capability_level = "+".join(capability_parts)
    unsupported_checks = ["symbol_graph", "dependency_graph", "invariant_enforcement"]

    surface = DifferenceSurface(
        surface_id=_surface_id(run.run_id, iteration),
        run_id=run.run_id,
        task_id=task.task_id,
        iteration=iteration,
        requested_delta={
            "objective": task.raw_input.strip(),
            "phase": observed_delta.get("source_stage"),
        },
        observed_delta={
            **observed_delta,
            "authoritative_touched_files": authoritative_touched_files,
            "added_files": added_files,
            "modified_files": modified_files,
            "removed_files": removed_files,
            "existing_reported_files": existing_reported_files,
            "missing_reported_files": missing_reported_files,
            "reported_but_unchanged_files": reported_but_unchanged_files,
            "unreported_changed_files": unreported_changed_files,
            "git_touched_files": git_touched_files,
            "diff_stats": diff_stats,
            "hunks": hunks,
            "hunks_truncated": hunks_truncated,
        },
        evidence_delta={
            "baseline_snapshot_present": baseline_snapshot_path is not None,
            "baseline_file_count": len(baseline_snapshot),
            "current_file_count": len(current_snapshot),
            "validation_result_count": len(validation_results),
            "open_findings_before_check": len(open_findings),
            "claim_count": len(claims),
            "claims_with_evidence": sum(1 for claim in claims if claim.get("evidence")),
            "claims_anchored": sum(1 for entry in claim_ledger if entry["status"] == "anchored"),
            "claims_unanchored": len(unanchored_claims),
            "claims_contradicted": len(contradicted_claims),
            "claims": claim_ledger,
        },
        risk_delta={
            "missing_reported_files": missing_reported_files,
            "reported_but_unchanged_files": reported_but_unchanged_files,
            "unreported_changed_files": unreported_changed_files,
            "removed_files": removed_files,
            "validation_failed": any(result.returncode != 0 for result in validation_results),
            "regressions": regressions,
            "unanchored_claims": [entry["claim"] for entry in unanchored_claims],
            "contradicted_claims": [entry["claim"] for entry in contradicted_claims],
            "churn": {
                "files_changed": len(authoritative_touched_files),
                "lines_added": churn_added,
                "lines_removed": churn_removed,
            },
            **(
                {
                    "unproven_tests": proof["unproven_count"],
                    # Non-test code changed and no new/changed test was shown to
                    # fail before and pass after: green validation is all there is.
                    "unproven_change": proof["proven_count"] == 0
                    and any(not is_test_support_file(path) for path in authoritative_touched_files),
                }
                if proof is not None
                else {}
            ),
        },
        findings_delta={
            "open_findings": [finding.stable_id for finding in open_findings if finding.status == FindingStatus.OPEN],
            "trail": finding_trail or {},
        },
        validation_delta={
            "results": validation_summary,
            "stop_on_failure": stop_on_failure,
            "regressions": regressions,
            "hinted_commands": [
                hint.get("command")
                for hint in observed_delta.get("validation_hints", [])
                if isinstance(hint, dict) and hint.get("command")
            ],
            **({"proof": proof} if proof is not None else {}),
        },
        semantic_audit_delta={
            "capability_level": capability_level,
            "blocking_finding_count": 0,
            "advisory_finding_count": len(missing_reported_files) + len(unreported_changed_files),
            "unsupported_checks": unsupported_checks,
        },
        invariant_delta={},
        policy_delta={
            "iteration_count": run.iteration_count,
            "max_iterations": run.max_iterations,
            "remaining_iterations": max(run.max_iterations - iteration, 0),
            "budget_limit_usd": str(run.budget_limit_usd) if run.budget_limit_usd is not None else None,
            "total_cost_usd": str(run.total_cost_usd),
        },
    )

    return DifferenceSurfaceBuildResult(
        surface=surface,
        capability_level=capability_level,
        unsupported_checks=unsupported_checks,
        authoritative_touched_files=authoritative_touched_files,
        added_files=added_files,
        modified_files=modified_files,
        removed_files=removed_files,
        existing_reported_files=existing_reported_files,
        missing_reported_files=missing_reported_files,
        reported_but_unchanged_files=reported_but_unchanged_files,
        unreported_changed_files=unreported_changed_files,
        git_touched_files=git_touched_files,
        diff_stats=diff_stats,
        claim_ledger=claim_ledger,
    )


def _content_delta(
    *,
    cwd: Path,
    baseline_snapshot_path: Path | None,
    added_files: list[str],
    modified_files: list[str],
    removed_files: list[str],
) -> tuple[dict[str, dict[str, int]], dict[str, str], bool]:
    """Line-level stats and bounded unified-diff hunks for every changed file.

    Without a baseline snapshot there is nothing authoritative to diff against,
    so the content delta is empty rather than guessed.
    """
    if baseline_snapshot_path is None:
        return {}, {}, False

    wanted = set(modified_files) | set(removed_files)
    baseline_texts = _tarball_texts(baseline_snapshot_path, wanted)
    stats: dict[str, dict[str, int]] = {}
    hunks: dict[str, str] = {}
    truncated = False
    budget = MAX_HUNK_CHARS_TOTAL

    for path in sorted(set(added_files) | wanted):
        before = baseline_texts.get(path, "") if path in wanted else ""
        after = "" if path in removed_files else _read_text(cwd / path)
        if before is None or after is None:
            stats[path] = {"added": 0, "removed": 0, "binary": 1}
            continue
        diff_lines = list(
            difflib.unified_diff(
                before.splitlines(),
                after.splitlines(),
                fromfile=f"a/{path}",
                tofile=f"b/{path}",
                lineterm="",
                n=2,
            )
        )
        added = sum(1 for line in diff_lines if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in diff_lines if line.startswith("-") and not line.startswith("---"))
        stats[path] = {"added": added, "removed": removed}
        text = "\n".join(diff_lines)
        if len(text) > MAX_HUNK_CHARS_PER_FILE:
            text = text[:MAX_HUNK_CHARS_PER_FILE] + "\n... [hunk truncated]"
            truncated = True
        if budget <= 0:
            truncated = True
            continue
        if len(text) > budget:
            text = text[:budget] + "\n... [surface hunk budget exhausted]"
            truncated = True
        budget -= len(text)
        hunks[path] = text
    return stats, hunks, truncated


def _read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_DIFFABLE_BYTES:
            return None
        payload = path.read_bytes()
    except OSError:
        return ""
    return _decode_text(payload)


def _decode_text(payload: bytes) -> str | None:
    if len(payload) > MAX_DIFFABLE_BYTES or b"\x00" in payload[:8192]:
        return None
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _tarball_texts(snapshot_path: Path, wanted: set[str]) -> dict[str, str | None]:
    texts: dict[str, str | None] = {}
    if not wanted:
        return texts
    with tarfile.open(snapshot_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile() or member.name not in wanted:
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            texts[member.name] = _decode_text(extracted.read())
    return texts


def _anchor_claims(
    claims: list[dict[str, object]],
    *,
    touched_files: list[str],
    missing_files: list[str],
    validation_results: list[ValidationExecutionResult],
) -> list[dict[str, object]]:
    """Bind each implementer claim to something the engine can check.

    anchored      the evidence names a file the engine saw change, or a
                  validation command that actually ran and passed.
    contradicted  the evidence leans on a validation command that failed, or on
                  a file the implementer reported but that does not exist.
    unanchored    the evidence names nothing checkable.  Not necessarily wrong,
                  but it is assertion, not proof.
    """
    passed = [result.command for result in validation_results if result.returncode == 0]
    failed = [result.command for result in validation_results if result.returncode != 0]
    ledger: list[dict[str, object]] = []
    for index, claim in enumerate(claims, start=1):
        claim_text = str(claim.get("claim") or "").strip()
        evidence_text = str(claim.get("evidence") or "").strip()
        haystack = f"{claim_text}\n{evidence_text}"
        cited_files = sorted({path for path in touched_files if path and path in haystack})
        cited_missing = sorted({path for path in missing_files if path and path in haystack})
        cited_passed = [command for command in passed if command and command in haystack]
        cited_failed = [command for command in failed if command and command in haystack]
        if cited_failed or cited_missing:
            status = "contradicted"
        elif cited_files or cited_passed:
            status = "anchored"
        else:
            status = "unanchored"
        ledger.append(
            {
                "claim_id": f"c{index}",
                "claim": claim_text or evidence_text or "(empty claim)",
                "status": status,
                "anchors": {
                    "files": cited_files,
                    "passing_validations": cited_passed,
                    "failing_validations": cited_failed,
                    "missing_files": cited_missing,
                },
            }
        )
    return ledger


def _surface_id(run_id: str, iteration: int) -> str:
    return f"surface_{run_id}_{iteration}"


def _snapshot_workspace(cwd: Path, *, scope_excludes: Sequence[str] = ()) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    for path in sorted(cwd.rglob("*")):
        if not path.is_file():
            continue
        relative_path = path.relative_to(cwd)
        if _is_excluded(relative_path, scope_excludes=scope_excludes):
            continue
        snapshot[str(relative_path)] = _digest_bytes(path.read_bytes())
    return snapshot


def _snapshot_tarball(snapshot_path: Path, *, scope_excludes: Sequence[str] = ()) -> dict[str, str]:
    snapshot: dict[str, str] = {}
    with tarfile.open(snapshot_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            member_path = Path(member.name)
            if _is_excluded(member_path, scope_excludes=scope_excludes):
                continue
            extracted = archive.extractfile(member)
            if extracted is None:
                continue
            snapshot[str(member_path)] = _digest_bytes(extracted.read())
    return snapshot


def _git_touched_files(cwd: Path, *, scope_excludes: Sequence[str] = ()) -> list[str]:
    try:
        completed = subprocess.run(
            ["git", "status", "--short", "--untracked-files=all"],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if completed.returncode != 0:
        return []
    touched_files: list[str] = []
    for line in completed.stdout.splitlines():
        if len(line) < 4:
            continue
        candidate = line[3:].strip()
        if not candidate:
            continue
        # git status --short encodes renames as "old -> new"; extract both paths so
        # neither the old name nor the new name is silently dropped.
        if " -> " in candidate:
            parts = candidate.split(" -> ", 1)
        else:
            parts = [candidate]
        for part in parts:
            part = part.strip()
            if not part:
                continue
            path = Path(part)
            if _is_excluded(path, scope_excludes=scope_excludes):
                continue
            touched_files.append(part)
    return sorted(set(touched_files))


def _digest_bytes(payload: bytes) -> str:
    return sha256(payload).hexdigest()


def _is_excluded(relative_path: Path, *, scope_excludes: Sequence[str] = ()) -> bool:
    if any(part in EXCLUDED_PATHS for part in relative_path.parts):
        return True

    path_text = relative_path.as_posix()
    return any(_matches_scope_rule(path_text, pattern) for pattern in scope_excludes)


def _matches_scope_rule(path_text: str, pattern: str) -> bool:
    normalized = pattern.strip().replace("\\", "/")
    if not normalized:
        return False
    if any(char in normalized for char in "*?["):
        return fnmatch(path_text, normalized)
    prefix = normalized.rstrip("/")
    return path_text == prefix or path_text.startswith(f"{prefix}/")