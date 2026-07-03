from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, Field

from grind.models.enums import TaskExecutionStatus


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TaskExecution(BaseModel):
    """Per-task execution record for the worktree fleet.

    One row per task dispatch.  In sequential mode there is one execution per
    task.  In future parallel mode multiple executions may exist concurrently.
    """

    execution_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    worktree_path: str | None = None
    branch: str | None = None
    status: TaskExecutionStatus = TaskExecutionStatus.PENDING
    error: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime = Field(default_factory=_utc_now)

    @property
    def worktree_path_resolved(self) -> Path | None:
        if self.worktree_path is None:
            return None
        return Path(self.worktree_path)
