"""Engine-computed proof that new or changed tests actually test the change.

A green suite says nothing about whether the iteration's tests would have
caught the bug: a test that also passes on the code from before the change
proves nothing, and a change that deletes behaviour with no test looks
identical to a proven fix.  This module answers, for each test function added
or changed in the iteration, "did it fail on the baseline snapshot and pass on
the current tree?" by running just those tests twice.

Pytest only.  Everything here is bounded (test count, wall clock) and never
raises: any failure becomes a recorded ``error`` instead of failing the run.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time


@dataclass(frozen=True)
class TestProofOptions:
    __test__ = False  # not a pytest test class

    timeout_seconds: int = 120
    max_tests: int = 20
    # Validation commands of the run; used only to decide whether the project's
    # runner is pytest.  Empty means "assume pytest".
    validation_commands: Sequence[str] = ()


# Collected into a temp dir and loaded with ``-p``; records one outcome per
# node id so results map back to exactly what was asked for.
_PLUGIN_SOURCE = '''
import json, os

_results = {}
_collect_errors = {}
_wanted = json.loads(os.environ.get("GRIND_PROOF_SELECT", "[]"))


def _selected(nodeid):
    return any(nodeid == w or nodeid.startswith(w + "[") or nodeid.startswith(w + "::") for w in _wanted)


def pytest_collection_modifyitems(session, config, items):
    # Files are passed on the command line (an explicit node id whose module
    # fails to import aborts the whole session); narrow to the asked-for tests.
    keep = [item for item in items if _selected(item.nodeid)]
    drop = [item for item in items if not _selected(item.nodeid)]
    if drop:
        config.hook.pytest_deselected(items=drop)
    items[:] = keep


def _set(nodeid, outcome):
    rank = {"passed": 0, "skipped": 1, "failed": 2}
    if rank[outcome] >= rank.get(_results.get(nodeid), -1):
        _results[nodeid] = outcome


def pytest_runtest_logreport(report):
    if report.failed:
        _set(report.nodeid, "failed")
    elif report.skipped or hasattr(report, "wasxfail"):
        _set(report.nodeid, "skipped")
    elif report.when == "call":
        _set(report.nodeid, "passed")


def pytest_collectreport(report):
    if report.failed:
        _collect_errors[report.nodeid] = str(report.longrepr)[-800:]


def pytest_sessionfinish(session, exitstatus):
    with open(os.environ["GRIND_PROOF_OUT"], "w", encoding="utf-8") as handle:
        json.dump({"results": _results, "collect_errors": _collect_errors}, handle)
'''

_PLUGIN_MODULE = "grind_test_proof_plugin"
_TEST_DIR_NAMES = {"tests", "test", "testing"}


def is_test_file(path: str) -> bool:
    name = Path(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def is_test_support_file(path: str) -> bool:
    """Files the changed tests may depend on: test modules, conftest, tests/ helpers."""
    parts = Path(path).parts
    return is_test_file(path) or Path(path).name == "conftest.py" or any(part in _TEST_DIR_NAMES for part in parts[:-1])


def changed_test_node_ids(
    *,
    added_files: Sequence[str],
    modified_files: Sequence[str],
    baseline_texts: dict[str, str | None],
    read_current: Callable[[str], str | None],
) -> list[str]:
    """Pytest node ids of test functions that are new or whose body changed.

    Compared by AST, so whitespace and comment edits do not count as changes.
    Decorators are part of the AST, so a new parametrize case does.
    """
    node_ids: list[str] = []
    for path in sorted(set(added_files) | set(modified_files)):
        if not is_test_file(path):
            continue
        current = _test_functions(read_current(path))
        if current is None:
            continue
        before = _test_functions(baseline_texts.get(path)) if path in modified_files else {}
        for qualname, dump in current.items():
            if (before or {}).get(qualname) != dump:
                node_ids.append(f"{path}::{qualname}")
    return node_ids


def _test_functions(source: str | None) -> dict[str, str] | None:
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    found: dict[str, str] = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                found[f"{prefix}{node.name}"] = ast.dump(node)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                visit(node.body, f"{prefix}{node.name}::")

    visit(tree.body, "")
    return found


def prove_tests(
    *,
    cwd: Path,
    baseline_snapshot_path: Path | None,
    added_files: Sequence[str],
    modified_files: Sequence[str],
    baseline_texts: dict[str, str | None],
    read_current: Callable[[str], str | None],
    options: TestProofOptions,
) -> dict[str, object]:
    """Run new/changed tests on the baseline and the current tree.  Never raises."""
    try:
        # The baseline run starts in a temp dir, so a relative cwd (`grind run --cwd .`)
        # would point the repo's .venv python somewhere that does not exist.
        return _prove_tests(
            cwd=Path(cwd).resolve(),
            baseline_snapshot_path=Path(baseline_snapshot_path).resolve() if baseline_snapshot_path else None,
            added_files=added_files,
            modified_files=modified_files,
            baseline_texts=baseline_texts,
            read_current=read_current,
            options=options,
        )
    except Exception as exc:  # pragma: no cover - defensive: proof must never fail the run
        return _summary("error", reason=f"{type(exc).__name__}: {exc}")


def _prove_tests(
    *,
    cwd: Path,
    baseline_snapshot_path: Path | None,
    added_files: Sequence[str],
    modified_files: Sequence[str],
    baseline_texts: dict[str, str | None],
    read_current: Callable[[str], str | None],
    options: TestProofOptions,
) -> dict[str, object]:
    commands = [command for command in options.validation_commands if command.strip()]
    if commands and not any("pytest" in command for command in commands):
        return _summary("skipped", reason="no pytest validation command; only pytest is supported")
    if baseline_snapshot_path is None:
        return _summary("skipped", reason="no baseline snapshot")

    node_ids = changed_test_node_ids(
        added_files=added_files,
        modified_files=modified_files,
        baseline_texts=baseline_texts,
        read_current=read_current,
    )
    if not node_ids:
        return _summary("skipped", reason="no new or changed test functions")
    not_checked = node_ids[options.max_tests :]
    node_ids = node_ids[: options.max_tests]

    deadline = time.monotonic() + options.timeout_seconds
    python = _python_for(cwd)
    with tempfile.TemporaryDirectory(prefix="grind-proof-") as scratch:
        scratch_dir = Path(scratch)
        plugin_dir = scratch_dir / "plugin"
        plugin_dir.mkdir()
        (plugin_dir / f"{_PLUGIN_MODULE}.py").write_text(_PLUGIN_SOURCE, encoding="utf-8")

        baseline_dir = scratch_dir / "baseline"
        baseline_dir.mkdir()
        _extract_baseline(baseline_snapshot_path, baseline_dir)
        for path in sorted(set(added_files) | set(modified_files)):
            if is_test_support_file(path) and (cwd / path).is_file():
                target = baseline_dir / path
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(cwd / path, target)

        baseline_run = _run_pytest(
            python=python,
            root=baseline_dir,
            node_ids=node_ids,
            plugin_dir=plugin_dir,
            out_path=scratch_dir / "baseline.json",
            deadline=deadline,
        )
        current_run = _run_pytest(
            python=python,
            root=cwd,
            node_ids=node_ids,
            plugin_dir=plugin_dir,
            out_path=scratch_dir / "current.json",
            deadline=deadline,
        )

    tests = []
    for node_id in node_ids:
        baseline_outcome, baseline_detail = _outcome_for(node_id, baseline_run)
        current_outcome, current_detail = _outcome_for(node_id, current_run)
        passes_on_current: bool | str = (
            True if current_outcome == "passed" else ("error" if current_outcome in {"error", "skipped"} else False)
        )
        if baseline_outcome == "failed":
            fails_on_baseline: bool | str = True
        elif baseline_outcome == "passed":
            fails_on_baseline = False
        elif baseline_outcome == "collection_error" and current_outcome == "passed":
            # The test module cannot even import against the old code (a new
            # symbol, a changed signature) yet runs on the new code: that is a
            # baseline failure, not a harness problem.
            fails_on_baseline = True
        else:
            fails_on_baseline = "error"
        entry: dict[str, object] = {
            "node_id": node_id,
            "fails_on_baseline": fails_on_baseline,
            "passes_on_current": passes_on_current,
            "baseline_outcome": baseline_outcome,
            "current_outcome": current_outcome,
            "proven": fails_on_baseline is True and passes_on_current is True,
        }
        detail = baseline_detail or current_detail
        if detail and not entry["proven"]:
            entry["detail"] = detail
        tests.append(entry)

    proven = sum(1 for entry in tests if entry["proven"])
    return {
        "status": "completed",
        "runner": "pytest",
        "tests": tests,
        "checked_count": len(tests),
        "proven_count": proven,
        "unproven_count": len(tests) - proven,
        "not_checked": not_checked,
    }


def _summary(status: str, *, reason: str) -> dict[str, object]:
    return {
        "status": status,
        "reason": reason,
        "runner": "pytest",
        "tests": [],
        "checked_count": 0,
        "proven_count": 0,
        "unproven_count": 0,
        "not_checked": [],
    }


def _python_for(cwd: Path) -> str:
    for candidate in (cwd / ".venv" / "bin" / "python", cwd / ".venv" / "Scripts" / "python.exe"):
        if candidate.is_file():
            return str(candidate)
    return sys.executable


def _extract_baseline(snapshot_path: Path, target: Path) -> None:
    root = target.resolve()
    with tarfile.open(snapshot_path, mode="r:gz") as archive:
        members = []
        for member in archive.getmembers():
            if not (member.isfile() or member.isdir()):
                continue
            destination = (root / member.name).resolve()
            if destination != root and root not in destination.parents:
                continue
            members.append(member)
        if hasattr(tarfile, "data_filter"):
            archive.extractall(root, members=members, filter="data")
        else:  # pragma: no cover - Python without extraction filters
            archive.extractall(root, members=members)  # noqa: S202 - members filtered above


def _run_pytest(
    *,
    python: str,
    root: Path,
    node_ids: list[str],
    plugin_dir: Path,
    out_path: Path,
    deadline: float,
) -> dict[str, object]:
    # Node ids are relative to rootdir; a symlinked path (/var -> /private/var)
    # would make them "../.." paths that never match.
    root = root.resolve()
    remaining = deadline - time.monotonic()
    if remaining <= 1:
        return {"error": "proof time limit exhausted before run"}
    env = dict(os.environ)
    # Prefer the tree under test over any editable install of the same package.
    path_entries = [str(plugin_dir), str(root)]
    if (root / "src").is_dir():
        path_entries.insert(1, str(root / "src"))
    if env.get("PYTHONPATH"):
        path_entries.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(path_entries)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GRIND_PROOF_OUT"] = str(out_path)
    env["GRIND_PROOF_SELECT"] = json.dumps(node_ids)
    command = [
        python,
        "-m",
        "pytest",
        "-q",
        "-p",
        _PLUGIN_MODULE,
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        "--continue-on-collection-errors",
        f"--rootdir={root}",
        *sorted({node_id.split("::", 1)[0] for node_id in node_ids}),
    ]
    try:
        completed = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=remaining,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"error": "pytest timed out"}
    except OSError as exc:
        return {"error": f"could not start pytest: {exc}"}
    if not out_path.is_file():
        tail = (completed.stderr or completed.stdout or "").strip()[-800:]
        return {"error": f"pytest exited {completed.returncode} without results: {tail}"}
    try:
        return json.loads(out_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"unreadable pytest results: {exc}"}


def _outcome_for(node_id: str, run: dict[str, object]) -> tuple[str, str | None]:
    """passed | failed | skipped | collection_error | error, plus a short detail."""
    if "error" in run:
        return "error", str(run["error"])
    results = run.get("results") or {}
    matched = [
        outcome
        for nodeid, outcome in results.items()  # type: ignore[union-attr]
        if nodeid == node_id or nodeid.startswith(f"{node_id}[") or nodeid.startswith(f"{node_id}::")
    ]
    if matched:
        if "failed" in matched:
            return "failed", None
        if "passed" in matched:
            return "passed", None
        return "skipped", "all cases skipped or xfailed"
    file_part = node_id.split("::", 1)[0]
    errors = run.get("collect_errors") or {}
    for nodeid, text in errors.items():  # type: ignore[union-attr]
        if nodeid and (nodeid == file_part or file_part.startswith(f"{nodeid.rstrip('/')}/")):
            return "collection_error", str(text)
    return "error", "test was not collected"
