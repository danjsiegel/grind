from __future__ import annotations

from decimal import Decimal
import os
from pathlib import Path
from textwrap import dedent
from typing import Literal

import yaml
from pydantic import BaseModel, Field


DEFAULT_GITHUB_MODEL = "claude-sonnet-4.6"
DEFAULT_KILO_MODEL = "kilo/anthropic/claude-sonnet-4.6"
DEFAULT_CLAUDE_MODEL = "sonnet"

ProviderName = Literal["github_cli", "kilo_cli", "claude_cli"]
SUPPORTED_PROVIDERS: tuple[str, ...] = ("github_cli", "kilo_cli", "claude_cli")

# Zero-cost Kilo models, chosen so that maker and checker come from different
# model families (a checker sharing the maker's weights shares its blind spots).
# Free catalogs churn: run `kilo models | grep :free` and `grind verify-backend`
# after editing.
KILO_FREE_MODELS: dict[str, str] = {
    "planner": "kilo/nvidia/nemotron-3-ultra-550b-a55b:free",
    "implementer": "kilo/kilo-auto/free",
    "checker": "kilo/prime-intellect/intellect-4:free",
    "adjudicator": "kilo/nvidia/nemotron-3.5-super-vl:free",
    "actor": "kilo/kilo-auto/free",
    "supervisor": "kilo/prime-intellect/intellect-4:free",
}

# The "relay" from the Stop Merging Slop talk: a smart model plans, a cheap
# fast model executes, a rival model family reviews.
RELAY_MODELS: dict[str, tuple[str, str, str | None]] = {
    "planner": ("claude_cli", "opus", "review"),
    "implementer": ("kilo_cli", "kilo/nvidia/nemotron-3.5-lightning:free", "code"),
    "actor": ("kilo_cli", "kilo/nvidia/nemotron-3.5-lightning:free", "code"),
    "checker": ("kilo_cli", "kilo/prime-intellect/intellect-4:free", "ask"),
    "adjudicator": ("claude_cli", "opus", "review"),
    "supervisor": ("kilo_cli", "kilo/prime-intellect/intellect-4:free", "ask"),
}

INIT_PRESETS: tuple[str, ...] = ("free", "relay", "claude", "copilot")

# Kilo routers pick a model per request, so their family is unknown.
_ROUTER_SEGMENTS = {"kilo-auto", "openrouter", "~recursive"}


def model_family(provider: str, model: str) -> str | None:
    """Best-effort vendor family for a profile, or None when it cannot be known."""
    lowered = model.lower()
    if provider == "claude_cli":
        return "anthropic"
    if provider == "kilo_cli":
        parts = lowered.split("/")
        vendor = parts[1] if len(parts) >= 3 and parts[0] == "kilo" else (parts[0] if len(parts) >= 2 else None)
        if vendor is None or vendor in _ROUTER_SEGMENTS:
            return None
        return vendor
    for prefix, family in (("claude", "anthropic"), ("gpt", "openai"), ("o1", "openai"), ("o3", "openai"), ("o4", "openai"), ("gemini", "google")):
        if lowered.startswith(prefix):
            return family
    return None


class StateConfig(BaseModel):
  kind: Literal["duckdb"] = "duckdb"
  path: str = ".grind/state/grind.duckdb"
  db_uri: str | None = None
  require_quack: bool = False


class ArtifactsConfig(BaseModel):
    root: str = ".grind/artifacts"


class RetrievalConfig(BaseModel):
    enabled: bool = True
    path: str = ".grind/state/lancedb"
    embedding_provider: Literal["openai"] = "openai"
    embedding_model: str = "text-embedding-3-large"
    embedding_api_base: str = "https://api.openai.com/v1"
    embedding_api_key_env: str = "OPENAI_API_KEY"
    embedding_dimensions: int = Field(default=3072, ge=64)
    allow_local_fallback: bool = True
    chunk_size: int = Field(default=1200, ge=200)
    chunk_overlap: int = Field(default=150, ge=0)
    max_search_results: int = Field(default=5, ge=1)
    index_workspace_docs: bool = True
    index_workspace_specs: bool = True
    workspace_docs_globs: list[str] = Field(default_factory=lambda: ["README.md", "docs/**/*.md"])
    workspace_spec_globs: list[str] = Field(default_factory=lambda: [".local/specs/**/*.md"])


class RetentionConfig(BaseModel):
    mode: Literal["manual", "auto"] = "manual"
    export_root: str = ".grind/archive"
    keep_artifacts_days: int | None = None
    keep_last_terminal_runs: int | None = Field(default=None, ge=0)
    delete_artifacts_on_completion: bool = False
    prune_model_call_details_after_days: int | None = None   # drop input/output token rows
    prune_semantic_audits_after_days: int | None = None      # drop semantic audit records
    prune_finding_evidence_after_days: int | None = None     # drop per-finding evidence rows


class ValidationConfig(BaseModel):
  commands: list[str] = Field(default_factory=lambda: ["uv run pytest tests -q"])
  stop_on_failure: bool = True
  timeout_seconds: int = Field(default=120, ge=1)
  # Opt-in: run each test function added or changed in the iteration against
  # the baseline snapshot and the current tree, and record on the difference
  # surface whether it failed before and passes after (validation_delta.proof,
  # risk_delta.unproven_tests).  Pytest only; other runners are skipped.
  prove_new_tests: bool = False
  # Wall-clock budget for both proof runs together.
  prove_timeout_seconds: int = Field(default=120, ge=1)
  # Tests beyond this many are listed as not_checked rather than run.
  prove_max_tests: int = Field(default=20, ge=1)


class ExecutionConfig(BaseModel):
    max_iterations: int = Field(default=3, ge=1)
    budget_limit_usd: Decimal | None = None
    # Cap on the number of completed check→act cycles within a single resume
    # session.  When reached the run holds with max_check_act_cycles before
    # launching another act stage.  None means no per-session cap (only
    # max_iterations and diminishing_returns apply).
    max_check_act_cycles: int | None = Field(default=None, ge=1)
    # Rabbit-hole guard.  Hold with finding_drift once this many consecutive
    # act cycles have each produced new findings while the root findings (the
    # first actionable set of the run) are still open.  None disables it.
    max_finding_drift: int | None = Field(default=2, ge=1)


class CheckerConfig(BaseModel):
    # When fresh_context is True the checker prompt strips implementer-reported
    # touches and claims from the difference surface before invocation.  The
    # checker then discovers what changed purely from the authoritative
    # filesystem delta — no hints from the maker.  Equivalent to Spacedock's
    # `fresh: true` validation stage.  Defaults to False for backward compat.
    fresh_context: bool = False
    # When adversarial_probe is True the checker prompt includes an extra
    # adversarial-review section: the checker must identify the implementation's
    # strongest claim, propose the smallest edit that would invalidate it, and
    # assess whether the validation suite catches that breakage.  A test_coverage
    # finding is filed when the suite has a gap; "Refuted nothing material" is
    # a valid outcome when validation is solid.
    adversarial_probe: bool = False
    # Strategy for the adversarial probe section (only active when adversarial_probe=True).
    # claim_break: find strongest claim, propose minimal breaking edit, assess test gap (default).
    # property_derive: derive expected invariants from objective, verify each against surface.
    # both: property_derive first, then claim_break.
    adversarial_probe_strategy: Literal["claim_break", "property_derive", "both"] = "claim_break"


class AdjudicationConfig(BaseModel):
    require_model_review_on_semantic_hard_fail: bool = False
    # consensus_enabled activates multi-vote adjudication for high-severity or
    # hard-fail findings.  The critical_disagreement hold path is fully wired.
    consensus_enabled: bool = False
    consensus_member_labels: list[str] = Field(
        default_factory=lambda: ["security_auditor", "senior_architect", "testing_specialist"]
    )
    # Maps member label → model ID string for per-member model overrides.
    # When a label has no entry, the default adjudicator profile is used
    # (zero behavior change for unconfigured labels).
    consensus_model_profiles: dict[str, str] = Field(default_factory=dict)


class ModelProfileConfig(BaseModel):
    provider: ProviderName
    model: str = Field(min_length=1)
    # kilo_cli: Kilo agent name (code, ask, ...).
    # claude_cli: "code" = may edit files, anything else ("ask", "review") = read-only.
    agent: str | None = None
    # kilo_cli: --variant.  claude_cli: --effort (low|medium|high|xhigh|max).
    variant: str | None = None
    timeout_seconds: int = Field(default=300, ge=30)
    # claude_cli only: extra --allowedTools rules for write-capable roles,
    # e.g. ["Bash(uv run pytest *)"].  Grind runs validation itself, so the
    # default grants no shell access.
    allowed_tools: list[str] = Field(default_factory=list)
    # claude_cli only: --max-turns cap for one invocation.
    max_turns: int | None = Field(default=None, ge=1)

    @property
    def identity(self) -> tuple[str, str]:
        return (self.provider, self.model)


class SupervisionConfig(BaseModel):
    # When enabled, a supervision stage runs after parallel Do to verify agent claims.
    # Runs only when parallelism is enabled and tasks are decomposed.
    enabled: bool = False
    hard_fail_on_hallucination: bool = True
    # Falls back to checker profile if supervisor key absent from config.models
    model_role: str = "supervisor"


class ParallelismConfig(BaseModel):
    # When enabled, the planner is asked to emit a task_decomposition JSON block
    # and the orchestrator fans out to one git worktree per task before merging.
    # Defaults to disabled (single-mode — zero behavior change).
    enabled: bool = False
    max_workers: int = Field(default=1, ge=1)
    # advisory: scope overlaps are logged but do not block fan-out.
    # strict: overlapping task scopes hold the run with scope_overlap.
    scope_enforcement: Literal["advisory", "strict"] = "advisory"
    # When True, each worktree runs its acceptance_checks before merge.
    per_task_validation: bool = False
    # When True, the non-decomposition do stage runs in a dedicated git worktree
    # at .grind/worktrees/<run_id>/work. Requires the target repo to be a git
    # repo. Enables multiple concurrent grind workers to operate without
    # filesystem conflicts while sharing the same Quack-backed DuckDB ledger.
    # Should be True when enabled=True (whole-run isolation). False is safe only
    # for single-worker runs where collision risk is acceptable.
    isolate_runs: bool = False
    # Parallel execution mode:
    #   branch_isolation (default): each task executor gets its own linked git worktree.
    #     Safe for any scope quality. Attribution via git diff per task branch.
    #   lease_coordination: all executors write into the session worktree (same checkout).
    #     Faster but requires scope_enforcement=strict and airtight scope declarations.
    parallel_mode: Literal["branch_isolation", "lease_coordination"] = "branch_isolation"


def default_model_profiles() -> dict[str, ModelProfileConfig]:
    return {
        "planner": ModelProfileConfig(provider="github_cli", model=DEFAULT_GITHUB_MODEL),
        "implementer": ModelProfileConfig(
            provider="kilo_cli",
            model=DEFAULT_KILO_MODEL,
            agent="code",
            variant="thinking",
        ),
        "checker": ModelProfileConfig(
            provider="kilo_cli",
            model=DEFAULT_KILO_MODEL,
            agent="ask",
            variant="instant",
        ),
        "adjudicator": ModelProfileConfig(provider="github_cli", model=DEFAULT_GITHUB_MODEL),
        "actor": ModelProfileConfig(provider="github_cli", model=DEFAULT_GITHUB_MODEL),
        "supervisor": ModelProfileConfig(
            provider="kilo_cli",
            model=DEFAULT_KILO_MODEL,
            agent="ask",
            variant="instant",
        ),
    }


class EngineConfig(BaseModel):
    state: StateConfig = Field(default_factory=StateConfig)
    artifacts: ArtifactsConfig = Field(default_factory=ArtifactsConfig)
    retrieval: RetrievalConfig = Field(default_factory=RetrievalConfig)
    retention: RetentionConfig = Field(default_factory=RetentionConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)
    execution: ExecutionConfig = Field(default_factory=ExecutionConfig)
    checker: CheckerConfig = Field(default_factory=CheckerConfig)
    adjudication: AdjudicationConfig = Field(default_factory=AdjudicationConfig)
    parallelism: ParallelismConfig = Field(default_factory=ParallelismConfig)
    supervision: SupervisionConfig = Field(default_factory=SupervisionConfig)
    models: dict[str, ModelProfileConfig] = Field(default_factory=default_model_profiles)

    def independence_warnings(self) -> list[str]:
        """Roles that would grade their own work.

        The difference surface only means something if the judge is not the
        maker.  Same provider+model for implementer and checker (or adjudicator)
        is allowed, but it is self-review and is reported as such.
        """
        warnings: list[str] = []
        maker = self.models.get("implementer")
        if maker is None:
            return warnings
        maker_family = model_family(maker.provider, maker.model)
        for judge_role in ("checker", "adjudicator"):
            judge = self.models.get(judge_role)
            if judge is None:
                continue
            if judge.identity == maker.identity:
                warnings.append(
                    f"{judge_role} uses the same model as implementer ({maker.provider}:{maker.model}); "
                    "the check is self-review. Use a different model family for an independent verdict."
                )
            elif maker_family is not None and model_family(judge.provider, judge.model) == maker_family:
                warnings.append(
                    f"{judge_role} and implementer are both {maker_family} models; same-family review shares "
                    "blind spots. A rival family catches what the maker's family waves through."
                )
        return warnings

    def state_db_uri(self) -> str | None:
        return os.getenv("GRIND_DB_URI") or self.state.db_uri

    def state_path(self, cwd: Path) -> Path:
        return resolve_path(self.state.path, cwd=cwd)

    def artifacts_root(self, cwd: Path) -> Path:
        return resolve_path(self.artifacts.root, cwd=cwd)

    def retrieval_path(self, cwd: Path) -> Path:
        return resolve_path(self.retrieval.path, cwd=cwd)

    def retention_export_root(self, cwd: Path) -> Path:
        return resolve_path(self.retention.export_root, cwd=cwd)


def default_engine_config_path(cwd: Path | None = None) -> Path:
    base_dir = cwd or Path.cwd()
    return base_dir / ".grind" / "engine.yaml"


def resolve_path(value: str, *, cwd: Path) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    return cwd / path


def load_engine_config(path: Path) -> EngineConfig:
    if not path.exists():
        return EngineConfig()
    with path.open("r", encoding="utf-8") as handle:
        raw_config = yaml.safe_load(handle) or {}
    return EngineConfig.model_validate(raw_config)


def render_default_engine_config(preset: str = "free") -> str:
    template = (
        """\
        # Grind engine configuration
        #
        # Storage
        # - state.path is the canonical DuckDB ledger location.
        # - artifacts.root holds prompts, responses, validation output, checkpoints,
        #   and other append-only run artifacts.
        #
        # Retention
        # - mode=manual means Grind does not auto-delete ledger data; use
        #   `grind prune` for explicit cleanup of old terminal runs.
        # - mode=auto prunes terminal runs after state-changing commands when
        #   keep_last_terminal_runs is set.
        # - export_root is reserved for future archive/export flows.
        # - keep_artifacts_days is still informational until policy-driven
        #   retention lands.
        #
        # Backends
        # - kilo_cli: model and agent values come from `kilo models` and
        #   `kilo agent list`. Free models end in `:free`.
        # - claude_cli: Claude Code headless (`claude -p`). model is an alias
        #   (opus, sonnet, haiku) or a full model ID. agent: code may edit
        #   files; any other value runs read-only (Read, Grep, Glob).
        # - github_cli: GitHub Copilot CLI (`gh copilot`).
        # Run `grind verify-backend` after editing.
        state:
          kind: duckdb
          path: .grind/state/grind.duckdb
          db_uri:
          require_quack: false

        artifacts:
          root: .grind/artifacts

        retrieval:
          enabled: true
          path: .grind/state/lancedb
          embedding_provider: openai
          embedding_model: text-embedding-3-large
          embedding_api_base: https://api.openai.com/v1
          embedding_api_key_env: OPENAI_API_KEY
          embedding_dimensions: 3072
          allow_local_fallback: true
          chunk_size: 1200
          chunk_overlap: 150
          max_search_results: 5
          index_workspace_docs: true
          index_workspace_specs: true
          workspace_docs_globs:
            - README.md
            - docs/**/*.md
          workspace_spec_globs:
            - .local/specs/**/*.md

        retention:
          mode: manual
          export_root: .grind/archive
          keep_artifacts_days:
          keep_last_terminal_runs:

        validation:
          commands:
            - uv run pytest tests -q
          stop_on_failure: true
          # Run new/changed tests on the pre-change baseline too, and record
          # whether each one failed before and passes now (pytest only).
          prove_new_tests: false

        execution:
          max_iterations: 3
          budget_limit_usd:
          # Hold with finding_drift when this many fix cycles in a row find new
          # problems while the run's first findings are still open.
          max_finding_drift: 2

        adjudication:
          require_model_review_on_semantic_hard_fail: false
          consensus_enabled: false
          consensus_member_labels:
            - security_auditor
            - senior_architect
            - testing_specialist

        checker:
          # fresh_context: true strips implementer claims from the checker surface
          # so the checker reviews only the authoritative filesystem delta, not
          # what the implementer said it touched (adversarial review mode).
          fresh_context: false
          # adversarial_probe_strategy: claim_break  # claim_break | property_derive | both

        supervision:
          # enabled: true activates per-task hallucination detection after parallel Do.
          # Requires task decomposition with scope_paths. Zero behavior change when disabled.
          enabled: false
          hard_fail_on_hallucination: true

{models_block}        """
    )
    return dedent(template.replace("{models_block}", render_models_block(preset)))


def init_engine_workspace(cwd: Path, *, force: bool = False, preset: str = "free") -> Path:
    config_path = default_engine_config_path(cwd)
    config_path.parent.mkdir(parents=True, exist_ok=True)

    config = EngineConfig()
    config.state_path(cwd).parent.mkdir(parents=True, exist_ok=True)
    config.artifacts_root(cwd).mkdir(parents=True, exist_ok=True)
    config.retrieval_path(cwd).mkdir(parents=True, exist_ok=True)
    config.retention_export_root(cwd).mkdir(parents=True, exist_ok=True)
    policy_dir = cwd / ".grind" / "policy"
    policy_dir.mkdir(parents=True, exist_ok=True)

    if config_path.exists() and not force:
        raise FileExistsError(f"configuration already exists: {config_path}")

    config_path.write_text(render_default_engine_config(preset), encoding="utf-8")
    policy_path = policy_dir / "project.yaml"
    if not policy_path.exists():
        template_path = Path(__file__).resolve().parents[2] / "templates" / "policy" / "project.yaml"
        policy_path.write_text(template_path.read_text(encoding="utf-8"), encoding="utf-8")
    return config_path


def _profile_yaml(role: str, provider: str, model: str, *, agent: str | None = None, variant: str | None = None, timeout: int | None = None) -> str:
    lines = [f"  {role}:", f"    provider: {provider}", f"    model: {model}"]
    if agent:
        lines.append(f"    agent: {agent}")
    if variant:
        lines.append(f"    variant: {variant}")
    if timeout:
        lines.append(f"    timeout_seconds: {timeout}")
    return "\n".join(lines)


def render_models_block(preset: str = "free") -> str:
    """YAML for the `models:` section of a freshly initialised engine.yaml.

    free     every role on zero-cost Kilo models
    relay    Claude plans, a cheap fast model executes, rival families judge
    claude   every role on Claude Code; Opus judges, Sonnet makes
    copilot  the original GitHub Copilot + Kilo layout
    """
    if preset not in INIT_PRESETS:
        raise ValueError(f"unknown preset {preset!r}; choose one of {', '.join(INIT_PRESETS)}")
    write_roles = {"implementer", "actor"}
    entries: list[str] = []
    roles = ("planner", "implementer", "checker", "adjudicator", "actor", "supervisor")
    for role in roles:
        timeout = 1800 if role in write_roles else 600
        if preset == "free":
            entries.append(_profile_yaml(role, "kilo_cli", KILO_FREE_MODELS[role], agent="code" if role in write_roles else "ask", timeout=timeout))
        elif preset == "claude":
            model = "sonnet" if role in write_roles or role == "supervisor" else "opus"
            entries.append(_profile_yaml(role, "claude_cli", model, agent="code" if role in write_roles else "review", variant="high", timeout=timeout))
        elif preset == "relay":
            provider, model, agent = RELAY_MODELS[role]
            variant = "high" if provider == "claude_cli" else None
            entries.append(_profile_yaml(role, provider, model, agent=agent, variant=variant, timeout=timeout))
        else:  # copilot
            if role in {"planner", "adjudicator", "actor"}:
                entries.append(_profile_yaml(role, "github_cli", DEFAULT_GITHUB_MODEL))
            else:
                entries.append(_profile_yaml(role, "kilo_cli", DEFAULT_KILO_MODEL, agent="code" if role == "implementer" else "ask", variant="thinking" if role == "implementer" else "instant"))
    body = "\n\n".join(entries)
    body = "\n".join(("        " + line) if line else "" for line in body.splitlines())
    return f"        models:\n{body}\n"
