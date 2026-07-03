-- V8: worktree fleet substrate
-- Adds task_executions table, worktree columns on tasks, and parallelism_mode on runs.
-- All DEFAULT values are intentionally absent for Quack (quack_query) compatibility.

-- tasks: worktree tracking columns
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS worktree_path   TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS worktree_branch TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS worktree_status TEXT;
ALTER TABLE tasks ADD COLUMN IF NOT EXISTS scope_paths     TEXT; -- JSON array of path prefixes

-- runs: parallelism mode and decomposition
ALTER TABLE runs ADD COLUMN IF NOT EXISTS parallelism_mode         TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS task_decomposition_json  TEXT;

-- workers: executor hierarchy
ALTER TABLE workers ADD COLUMN IF NOT EXISTS parent_worker_id TEXT;
ALTER TABLE workers ADD COLUMN IF NOT EXISTS role             TEXT;

-- task_executions: per-task execution record (supports sequential and future parallel)
CREATE TABLE IF NOT EXISTS task_executions (
    execution_id    TEXT PRIMARY KEY,
    task_id         TEXT NOT NULL REFERENCES tasks(task_id),
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    worktree_path   TEXT,
    branch          TEXT,
    status          TEXT NOT NULL
        CHECK (status IN ('pending', 'running', 'completed', 'failed')),
    error           TEXT,
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL
);

INSERT INTO schema_version (version, applied_at, description)
SELECT 8, now(), 'worktree fleet: task_executions + worktree columns + parallelism_mode'
WHERE NOT EXISTS (SELECT 1 FROM schema_version WHERE version = 8);
