-- V9: session worktree state on runs
-- Adds per-run session worktree tracking columns to support whole-run isolation (M1).
-- Also adds supervision_diff_artifact_id and commit_sha to task_executions (M3).
-- All DEFAULT values intentionally absent for Quack compatibility.

-- runs: session worktree tracking
ALTER TABLE runs ADD COLUMN IF NOT EXISTS run_worktree_path TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS run_branch        TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS run_base_sha      TEXT;
ALTER TABLE runs ADD COLUMN IF NOT EXISTS run_head_sha      TEXT;

-- task_executions: supervision evidence + commit attribution
ALTER TABLE task_executions ADD COLUMN IF NOT EXISTS supervision_diff_artifact_id TEXT;
ALTER TABLE task_executions ADD COLUMN IF NOT EXISTS commit_sha TEXT;

INSERT INTO schema_version (version, applied_at, description)
SELECT 9, now(), 'session worktree columns on runs + supervision/commit columns on task_executions'
WHERE NOT EXISTS (SELECT 1 FROM schema_version WHERE version = 9);
