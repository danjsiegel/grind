from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from grind.cli import main


class _FakePopen:
    calls: list[dict] = []

    def __init__(self, argv, **kwargs):
        self.pid = 4242
        _FakePopen.calls.append({"argv": list(argv), **kwargs})


@pytest.fixture
def fake_popen(monkeypatch):
    _FakePopen.calls = []
    monkeypatch.setattr("subprocess.Popen", _FakePopen)
    return _FakePopen


def test_background_run_starts_python_m_grind_in_callers_dir(tmp_path: Path, monkeypatch, capsys, fake_popen) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert main(["init", "--cwd", str(repo)]) == 0
    capsys.readouterr()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "objective.md").write_text("do the thing", encoding="utf-8")

    argv = ["run", "--cwd", "repo", "--objective-file", "objective.md", "--background", "--json"]
    assert main(argv) == 0
    started = json.loads(capsys.readouterr().out)

    call = fake_popen.calls[-1]
    # Not sys.argv[0]: an embedding host (an MCP server) would re-run itself.
    assert call["argv"][:3] == [sys.executable, "-m", "grind"]
    # Relative paths are untouched and resolved against the caller's own cwd:
    # the worker does not chdir into the repo (that resolved --cwd twice).
    assert call["argv"][3:] == ["run", "--cwd", "repo", "--objective-file", "objective.md", "--json"]
    assert call.get("cwd") is None
    # A host's stdin (an MCP JSON-RPC pipe) never reaches the worker or model CLIs.
    assert call["stdin"] is subprocess.DEVNULL
    assert call["start_new_session"] is True
    assert call["env"]["GRIND_PRESET_RUN_ID"] == started["run_id"]
    assert call["env"]["GRIND_BACKGROUND"] == "1"

    assert started["background"] is True and started["pid"] == 4242
    pid_file = Path(started["pid_file"])
    assert pid_file.is_absolute() and pid_file.parent == (repo / ".grind" / "state" / "logs").resolve()
    assert json.loads(pid_file.read_text(encoding="utf-8"))["pid"] == 4242
    assert Path(started["log"]).name == f"{started['run_id']}.log"


def test_background_resume_appends_to_the_run_log(tmp_path: Path, capsys, fake_popen) -> None:
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    capsys.readouterr()
    log = tmp_path / ".grind" / "state" / "logs" / "run_x.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("earlier output\n", encoding="utf-8")

    assert main(["resume", "run_x", "--cwd", str(tmp_path), "--background", "--json"]) == 0
    started = json.loads(capsys.readouterr().out)

    call = fake_popen.calls[-1]
    assert call["argv"][3:] == ["resume", "run_x", "--cwd", str(tmp_path), "--json"]
    assert call["stdin"] is subprocess.DEVNULL
    assert "GRIND_PRESET_RUN_ID" not in call["env"]
    assert started["run_id"] == "run_x"
    assert log.read_text(encoding="utf-8").startswith("earlier output")


def test_python_m_grind_is_runnable() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "grind", "--version"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        env={**os.environ},
    )
    assert completed.returncode == 0, completed.stderr
    assert "0.2.0" in completed.stdout + completed.stderr


def test_json_errors_are_parseable_on_stdout(tmp_path: Path, capsys) -> None:
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    capsys.readouterr()

    assert main(["status", "--run-id", "run_missing", "--cwd", str(tmp_path), "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["command"] == "status"
    assert "run_missing" in payload["error"]
    assert "run_missing" in captured.err  # humans still see it

    # Without --json, stdout stays empty and the message goes to stderr only.
    assert main(["status", "--run-id", "run_missing", "--cwd", str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""


def test_status_falls_back_to_the_pid_file_while_the_ledger_cannot_answer(tmp_path: Path, capsys) -> None:
    """A background worker holds the DuckDB lock for a whole stage, and a fresh run
    has no ledger row yet: polling must still say whether the worker is alive."""
    assert main(["init", "--cwd", str(tmp_path)]) == 0
    capsys.readouterr()
    logs = tmp_path / ".grind" / "state" / "logs"
    logs.mkdir(parents=True, exist_ok=True)

    (logs / "run_alive.pid").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    assert main(["status", "--run-id", "run_alive", "--cwd", str(tmp_path), "--json"]) == 0
    alive = json.loads(capsys.readouterr().out)
    assert alive["source"] == "pid_file"
    assert alive["worker_state"] == "running" and alive["worker_alive"] is True

    dead = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
    dead.wait()
    (logs / "run_dead.pid").write_text(json.dumps({"pid": dead.pid}), encoding="utf-8")
    (logs / "run_dead.log").write_text("Traceback ...\nRuntimeError: boom\n", encoding="utf-8")
    assert main(["hold-reason", "run_dead", "--cwd", str(tmp_path), "--json"]) == 0
    stalled = json.loads(capsys.readouterr().out)
    assert stalled["worker_state"] == "stalled" and stalled["worker_alive"] is False
    assert stalled["log_tail"][-1] == "RuntimeError: boom"

    # No pid file: still a normal, parseable error.
    assert main(["status", "--run-id", "run_unknown", "--cwd", str(tmp_path), "--json"]) == 2
    assert "error" in json.loads(capsys.readouterr().out)
