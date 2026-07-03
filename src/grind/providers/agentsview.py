from __future__ import annotations

import os
from pathlib import Path

import duckdb

from grind.models.run import Run


class AgentsViewBridgeError(RuntimeError):
    pass


class AgentsViewBridge:
    """Read-only bridge to an AgentsView DuckDB mirror."""

    def __init__(self, *, db_path: Path | None = None) -> None:
        if db_path is None:
            env_val = os.environ.get("AGENTSVIEW_DUCKDB_PATH")
            if env_val:
                db_path = Path(env_val)
        if db_path is None:
            raise AgentsViewBridgeError("no AgentsView DuckDB path configured")
        if not db_path.exists():
            raise AgentsViewBridgeError(f"AgentsView DuckDB not found: {db_path}")
        self._conn = duckdb.connect(str(db_path), read_only=True)

    def sessions_for_run(self, *, run: Run) -> list[dict]:
        """Return sessions that temporally overlap with the given grind run.

        Overlap condition: started_at <= run.updated_at AND ended_at >= run.created_at
        Excludes child/sub-agent sessions (parent_session_id IS NULL).
        """
        rows = self._conn.execute(
            """
            SELECT id, agent, project, started_at, ended_at,
                   total_output_tokens, outcome, health_grade, message_count
            FROM sessions
            WHERE started_at <= ?
              AND (ended_at IS NULL OR ended_at >= ?)
              AND parent_session_id IS NULL
              AND deleted_at IS NULL
            ORDER BY started_at
            """,
            [run.updated_at, run.created_at],
        ).fetchall()

        columns = [
            "id",
            "agent",
            "project",
            "started_at",
            "ended_at",
            "total_output_tokens",
            "outcome",
            "health_grade",
            "message_count",
        ]
        return [dict(zip(columns, row)) for row in rows]

    def session_summary_text(self, session: dict) -> str:
        """Return a human-readable one-paragraph summary of the session."""
        tokens = session.get("total_output_tokens") or 0
        return (
            f"Agent session {session['id']} ran agent '{session['agent']}' "
            f"on project '{session['project']}' "
            f"from {session['started_at']} to {session['ended_at']}. "
            f"Outcome: {session.get('outcome', 'unknown')}. "
            f"Health grade: {session.get('health_grade', '?')}. "
            f"Output tokens: {tokens}. "
            f"Messages exchanged: {session['message_count']}."
        )
