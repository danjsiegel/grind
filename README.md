# grind

**Make AI code changes prove themselves.**

Grind is an orchestrator for AI coding agents built on three ideas:

1. **The judge looks at facts, not the story.** It reviews an engine-built *difference surface*, not the maker's summary.
2. **A different model judges.** A model reviewing its own family's work gives itself a high five for the same mistake it made.
3. **Chat history is not state.** The run lives in a DuckDB ledger, so grind knows what you set out to fix, what each fix changed, and when you've wandered off.

## 1. The difference surface

Models generate. That is what they do. Ask one to review a change and it
generates review: more suggestions, more "hardening", more code. Ask it again
and you get more. Adversarial review on its own just points the generator at
your diff, and the diff gets bigger until nobody can maintain it.

Grind points the generator at something else: the **difference surface**.

Before any model judges a change, the engine computes what actually happened:
which files changed and how (real hunks, from a baseline snapshot, not the
model's summary), which of the implementer's claims are anchored to evidence,
which are contradicted by it, and what validation actually proved. A separate
model, from a different model family by default, then rules on that surface.
Its output is still "something", but that something is a verdict with a
citation: proof the change is right, or proof it is wrong. It is not a fresh
pile of changes made for their own sake.

> Facts are computed, not claimed. Hypotheses must prove they satisfy the facts.

```text
 plan ──► do ──► validate ──► difference surface ──► check ──► adjudicate ──► act / done
            ▲                  (engine-built, not        (judges the     (evidence, not
            │                   model-reported)           surface only)   persuasion)
            └───────────────── only adjudicated, evidence-backed findings ─────┘
```

### What's on the difference surface

| Layer | What the engine puts there | Why it matters |
|---|---|---|
| `observed_delta` | Authoritative touched files, line-level `diff_stats`, bounded unified-diff `hunks` | The judge sees the change itself, not the maker's description of it |
| `evidence_delta.claims` | Every implementer claim, marked **anchored**, **unanchored** or **contradicted** | "Tests pass" only counts if the cited command ran and passed |
| `risk_delta` | Unreported changes, reported-but-unchanged files, contradicted claims, **churn**, `unproven_tests` / `unproven_change` when test proof is on | Scope creep and growth without purpose show up as numbers |
| `validation_delta` | What ran, what passed, what failed; with `validation.prove_new_tests`, a `proof` of whether each new or changed test **failed on the baseline and passes now** | Validation is a fact, not an opinion, and a test that passes on the old code proves nothing |
| `findings_delta` | Finding status across iterations | Fixes must close findings, not move them |
| `policy_delta` | Iteration and budget headroom | The loop knows when to stop |

The checker is asked to cite a surface fact (`surface_ref`) for each finding,
and the evidence verifier checks every cited file, line range and symbol
against the workspace. The adjudicator sees those verification results and is
told to reject findings that fail them, and findings that ask for work the
objective does not need. The act stage is told
that growth without a closed finding counts against it. An empty findings list
is a valid, expected verdict.

"Tests pass" is the weakest fact on the surface: a change can delete behaviour
that no test covers, or add tests that would have passed before the fix, and
the suite stays green either way. Set `validation.prove_new_tests: true` and the
engine runs each new or changed test on the pre-change baseline and on the
current tree, so the judges see which tests actually prove the change
(pytest only; bounded by time and test count; see
[Test proof](docs/reference.md#test-proof)).

## 2. Different models, not more of the same model

A model checking its own work, or its own family's, shares its blind spots. It
will look at a failing change and find it reasonable, because that is the
reasoning that produced it. Grind's default layout is the relay from the
[Stop Merging Slop](https://danjsiegel.substack.com) talk:

| Step | Role | Why |
|---|---|---|
| A smart model plans | `planner` | Architecture and decomposition need the most reasoning |
| A cheap, fast model executes | `implementer`, `actor` | Writing code against an approved plan is throughput work |
| A rival model family reviews | `checker`, `adjudicator` | Removes self-grading bias |

`grind init` and `grind run` warn when a judge is the same model as the maker
(self-review), or the same vendor family (same-family review).

## 3. Chat history is not state

You know this loop. Fix x. Now it's y. Fix y, then z, then q. Meanwhile x is
still broken, and fixing z broke b. In a chat window nobody is keeping score,
and you can't reconstruct what changed or why.

Grind keeps score in its ledger:

- **The objective never moves.** Every stage gets the original objective, not the latest tangent.
- **Root findings are tracked.** The first actionable findings of a run are its root. Each surface carries the trail: what each fix cycle closed, what it newly found, and which root findings are still open. The act stage is told to fix root findings first and to report, not chase, problems outside its list.
- **Rabbit holes hold the run.** When consecutive fix cycles keep producing new findings while root findings stay open (`execution.max_finding_drift`, default 2), the run stops with a `finding_drift` hold. You get the trail and a one-command rollback: `grind restore-checkpoint`.
- **Regressions are named.** A validation command that passed earlier in the run and fails now is reported as a regression, not as just another failure.
- **Every change is a checkpoint.** Baseline and pre-act snapshots let you go back to before the detour.

## Why not just adversarial review?

| | Adversarial review | Grind |
|---|---|---|
| Judge reads | The diff plus the maker's narrative | An engine-built surface; `fresh_context` strips the narrative entirely |
| A finding is | An opinion | A claim tied to a surface fact, checked by the evidence verifier |
| Loop stops when | The reviewer runs out of ideas, often never | Actionable set is empty, or iterations, budget, repeated findings or finding drift say stop |
| Failure mode | Hardened until unmaintainable | Churn and unanchored claims are measured and fed back |
| Same model judging itself | Common | Warned on at `init` and `run`; the default relay uses three different families |

## Install

```bash
uv tool install git+https://github.com/danjsiegel/grind
grind --version
```

Grind drives existing agent CLIs rather than reimplementing them. Use any mix:

| Backend | `provider` | Install and log in |
|---|---|---|
| Kilo (free models) | `kilo_cli` | install Kilo CLI, then `kilo auth login` |
| Claude Code | `claude_cli` | install Claude Code, then run `claude` once to log in, or set `ANTHROPIC_API_KEY` |
| GitHub Copilot CLI | `github_cli` | `gh auth login` with a Copilot entitlement |

## Quick start

```bash
cd your-repo
grind init --preset relay       # Claude plans and adjudicates, a free model executes, a rival free model checks
# or: grind init                # every role on free Kilo models, $0
grind verify-backend            # probes only the backends your config uses
grind run "Fix the off-by-one in pagination; uv run pytest tests -q must pass"
grind status                    # the run holds at plan review
grind approve <run_id> && grind resume <run_id>
grind findings                  # verdicts, each with the surface fact it rests on
```

### Model presets

`grind init --preset <name>` writes `.grind/engine.yaml` with one of these layouts:

| Preset | Planner | Makers (implementer, actor) | Judges (checker, adjudicator) | Cost |
|---|---|---|---|---|
| `relay` | Claude Code `opus` | `nemotron-3.5-lightning:free` | `intellect-4:free`, Claude Code `opus` | Claude for planning and verdicts only |
| `free` (default) | `nemotron-3-ultra:free` | `kilo/kilo-auto/free` | `intellect-4:free`, `nemotron-3.5-super-vl:free` | $0 |
| `claude` | Claude Code `opus` | Claude Code `sonnet` | Claude Code `opus` (warned: same family) | Claude |
| `copilot` | Copilot | Kilo | same model as maker (warned: self-review) | Copilot |

`kilo-auto/free` is a router, so grind can't tell which family it picked. Use
`relay`, or a named model, when independence matters.

Free catalogs change. Run `kilo models | grep :free` and `grind verify-backend`
after editing. Claude Code judges run with `--tools Read,Grep,Glob`; writers get
`--permission-mode acceptEdits` and no shell unless you list it in `allowed_tools`.
Grind runs validation itself.

## Use it from Claude Code

This repo is also a Claude Code plugin marketplace:

```text
/plugin marketplace add danjsiegel/grind
/plugin install grind@grind
```

Then use `/grind:run`, `/grind:approve`, `/grind:resume`, `/grind:status`,
`/grind:findings` and `/grind:debrief`.

## What else is in the box

- **DuckDB ledger** for runs, stages, artifacts, validations, findings, dispositions, model calls and operator actions.
- **Operator holds** with evidence-first briefs: `plan_review`, `validation_blocked`, `scope_expansion`, `finding_drift`, `diminishing_returns`, `merge_conflict` and others.
- **Isolated worktrees** per run, with optional fan-out into non-overlapping task branches.
- **Consensus adjudication** with per-member model overrides for high-severity findings.
- **Quack** shared state for multiple workers on one ledger, **LanceDB** retrieval for planning context, and retention and pruning.
- `grind survey`, `grind debrief`, `grind export-task`, `grind session-bridge` for history, audit reports and AgentsView correlation.

Full configuration and command reference: [docs/reference.md](docs/reference.md).

## Not done yet

- Symbol, dependency and invariant graphs on the surface. The tables exist, but `unsupported_checks` says so honestly.
- Arithmetic validation signals (timings, failure sets, JUnit) as first-class surface facts.
- Concurrent fan-out (sequential in 0.x), object-store artifacts, OpenTelemetry.

## Background

Grind came out of building a real-time anomaly platform on a $0 budget, which
got rebuilt from the ground up four times. Frontier models kept un-fixing
established fixes, declared smoking guns whose fixes did collateral damage,
and wrote tests that validated their own mistakes. The talk
*Stop Merging Slop: Why I Built an Agent Orchestrator to Ship an 8μs Nervous
System* walks through it, and there's a longer write-up on
[danjsiegel.substack.com](https://danjsiegel.substack.com).

## Prior art and credit

Grind started as a shell script for my own work. The stage, gate and
fresh-context vocabulary owes a lot to [Spacedock](https://spacedock.md/),
which is about putting human judgement at the right gates. Grind's focus is
narrower: what the judge is allowed to look at.

## Development

```bash
uv sync --group dev
uv run pytest
```

MIT licensed.
