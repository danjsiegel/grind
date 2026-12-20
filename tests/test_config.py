from __future__ import annotations

from pathlib import Path

from grind.config import (
    DEFAULT_GITHUB_MODEL,
    DEFAULT_KILO_MODEL,
    KILO_FREE_MODELS,
    model_family,
    default_engine_config_path,
    init_engine_workspace,
    load_engine_config,
)


def test_default_engine_config_path_uses_repo_root(tmp_path: Path) -> None:
    path = default_engine_config_path(tmp_path)

    assert path == tmp_path / ".grind" / "engine.yaml"


def test_load_engine_config_resolves_default_storage_locations(tmp_path: Path) -> None:
    config_path = init_engine_workspace(tmp_path)
    config = load_engine_config(config_path)

    assert config.state.kind == "duckdb"
    assert config.state_path(tmp_path) == tmp_path / ".grind" / "state" / "grind.duckdb"
    assert config.state_db_uri() is None
    assert config.artifacts_root(tmp_path) == tmp_path / ".grind" / "artifacts"
    assert config.retrieval_path(tmp_path) == tmp_path / ".grind" / "state" / "lancedb"
    assert config.retention_export_root(tmp_path) == tmp_path / ".grind" / "archive"


def test_load_engine_config_reads_model_profiles(tmp_path: Path) -> None:
    config_path = init_engine_workspace(tmp_path, preset="copilot")
    config = load_engine_config(config_path)

    assert config.retrieval.enabled is True
    assert config.retrieval.embedding_provider == "openai"
    assert config.retrieval.embedding_model == "text-embedding-3-large"
    assert config.retrieval.embedding_dimensions == 3072
    assert config.retrieval.workspace_docs_globs == ["README.md", "docs/**/*.md"]
    assert config.retrieval.workspace_spec_globs == [".local/specs/**/*.md"]
    assert config.models["planner"].provider == "github_cli"
    assert config.models["planner"].model == DEFAULT_GITHUB_MODEL
    assert config.retention.mode == "manual"
    assert config.retention.keep_last_terminal_runs is None
    assert config.models["implementer"].model == DEFAULT_KILO_MODEL
    assert config.models["implementer"].variant == "thinking"
    assert config.models["checker"].model == DEFAULT_KILO_MODEL
    assert config.models["checker"].agent == "ask"


def test_load_engine_config_defaults_when_file_missing(tmp_path: Path) -> None:
    config = load_engine_config(tmp_path / ".grind" / "engine.yaml")

    assert config.models["planner"].provider == "github_cli"
    assert config.validation.timeout_seconds == 120


def test_checker_config_defaults_to_non_fresh_context(tmp_path: Path) -> None:
    config_path = init_engine_workspace(tmp_path)
    config = load_engine_config(config_path)

    assert config.checker.fresh_context is False


def test_checker_config_defaults_without_engine_yaml(tmp_path: Path) -> None:
    config = load_engine_config(tmp_path / ".grind" / "engine.yaml")

    assert config.checker.fresh_context is False

def test_default_preset_is_free_kilo_with_independent_judges(tmp_path: Path) -> None:
    config = load_engine_config(init_engine_workspace(tmp_path))

    assert {profile.provider for profile in config.models.values()} == {"kilo_cli"}
    assert all(profile.model.endswith("free") for profile in config.models.values())
    assert config.models["implementer"].model == KILO_FREE_MODELS["implementer"]
    assert config.models["checker"].model != config.models["implementer"].model
    assert config.independence_warnings() == []


def test_claude_preset_uses_read_only_judges(tmp_path: Path) -> None:
    config = load_engine_config(init_engine_workspace(tmp_path, preset="claude"))

    assert config.models["implementer"].provider == "claude_cli"
    assert config.models["implementer"].agent == "code"
    assert config.models["checker"].agent == "review"
    assert config.models["checker"].model != config.models["implementer"].model


def test_relay_preset_matches_the_talk(tmp_path: Path) -> None:
    """Smart model plans, cheap model executes, rival families review."""
    config = load_engine_config(init_engine_workspace(tmp_path, preset="relay"))

    assert config.models["planner"].provider == "claude_cli"
    assert config.models["implementer"].model.endswith(":free")
    families = {model_family(m.provider, m.model) for role, m in config.models.items() if role in {"implementer", "checker", "adjudicator"}}
    assert len(families) == 3
    assert config.independence_warnings() == []


def test_same_family_judge_is_warned(tmp_path: Path) -> None:
    config = load_engine_config(init_engine_workspace(tmp_path, preset="claude"))

    warnings = config.independence_warnings()
    assert any("both anthropic models" in warning for warning in warnings)
    assert model_family("kilo_cli", "kilo/kilo-auto/free") is None
    assert model_family("github_cli", "gpt-5.4") == "openai"


def test_independence_warning_flags_self_review(tmp_path: Path) -> None:
    config = load_engine_config(init_engine_workspace(tmp_path, preset="copilot"))

    warnings = config.independence_warnings()
    assert any(warning.startswith("checker uses the same model as implementer") for warning in warnings)
