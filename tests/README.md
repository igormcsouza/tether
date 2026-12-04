# Testing tether: four layers, four checkpoints

*For: anyone (human or agent) who plans, builds, reviews, merges or releases a change to tether. After reading this you know which tests a change needs, where they live, when each layer runs, and what a failure in each layer means.*

tether is a deterministic harness around a non-deterministic model. The layers below separate the two: the first two prove the harness does exactly what it says with no model in the loop, the last two show how the harness copes with a real one.

| layer | where | model | runs | gate |
|---|---|---|---|---|
| **Unit** | `tests/` | none (fakes) | CI, every push | 100% line coverage of `tether/`, must pass |
| **Integration** | `integration/` | scripted (the proxy plays the model) | CI, every push | must pass |
| **E2E** | `e2e/` | real (`ollama/qwen3.5:9b` by default) | locally, before every merge | every failure explained in the PR |
| **Benchmarks** | `bench/` | real, 3 models | after each release is cut, overnight | the release's row in the table |

## 1. Unit tests (`tests/`, CI)

One function or class at a time, fakes for the provider, the store in a temp dir. Every line of `tether/` is covered (`--cov-fail-under=100`); coverage is measured on this layer only, so a path is never "covered" just because an integration test passed through it. Token budgets (prompt < 150 tokens, `--help` ≤ 60 tokens) and golden traces (`tests/golden/`, behaviour the model sees) live here.

```bash
uv run pytest --cov=tether --cov-report=term-missing --cov-fail-under=100
```

## 2. Integration tests (`integration/`, CI)

The real CLI as a subprocess, real SQLite, real sandbox, and the fault-injecting proxy (`integration/proxy.py`) in place of the model: `chaos.script(...)` queues the exact replies, so every run takes the same path. This is where every **feature and flow** of the application is proven end to end: each deterministic path (notes, nudges, stall guard, gates, restart, final answer, hand-back, approvals, folding, workers, MCP, worktrees) has a scenario, and [docs/architecture/deterministic-paths.md](../docs/architecture/deterministic-paths.md) maps each path to its test.

- Assert strictly: exact notice text, event types, rules, session status, what was sent in the next request. Nothing here may depend on a model's skill or mood.
- Inject faults (status codes, stalls, broken bodies) here, not in e2e.
- A test that needs something the host may lack (bwrap user namespaces, Landlock, docker) skips with the reason; it never fails for that.

```bash
uv run pytest integration -q
```

## 3. E2E (`e2e/`, local, before every merge)

A real model (`TETHER_E2E_MODELS`, default `qwen3.5:9b` on the `tether-ollama` container, port 11435) runs short real tasks through the harness. What is under test is **whether the deterministic harness stays malleable when the model is inconsistent**: it recovers from a bad reply, the notices still land, the session still ends in a usable state. The model will not do the same thing twice, so:

- Assert on outcomes and on what tether did (the session ended, the file exists, the note fired when its trigger happened), not on exact model text or exact step counts. Use `soft(...)` for model-dependent expectations that should be reported, not fail the run.
- A scenario that needs the exact same replies every time belongs in `integration/`, not here.
- A flaky e2e scenario is a finding about the harness (too strict a path), or a scenario that asserts on the model; fix whichever it is, never retry until green.

```bash
TETHER_E2E=1 uv run pytest e2e -q
```

## 4. Benchmarks (`bench/`, after a release is cut)

Model + harness scores, run on the **released** version while development continues on the next one (prefer overnight; never block a PR on them).

- One command runs it all: `python3 bench/matrix.py --version vX.Y.Z --tether-bin <release venv>/bin/tether --out <dir>` (`--dry-run` prints the plan), then `python3 bench/matrix_report.py <dir> --version vX.Y.Z --append --write-docs`. See [Release matrix](../docs/benchmarks/matrix.md).
- Suites: SWE-bench Verified (a 50-instance subset, bash only, `bench/swebench/run.py` then `grade.py`, graded by the official harness), and the coding ladder (`bench/ladder/run.py --single`). Polyglot-Python (34 exercises, `bench/run.py --tasks polyglot --poly-verify --seeded`) stays selectable with `--suites polyglot`.
- Models: `ollama/qwen3.5:9b` (the north-star model, weakest), Claude Haiku (`claude-softmedium/haiku`, see `~/.tether/providers.yaml`) and Nemotron (`nvidia/nvidia/nemotron-3-ultra-550b-a55b`).
- **3 runs per model and suite; report the mean** (and min-max). A single Polyglot run's noise is about ±2 of 34; a single SWE-bench run on 50 instances is about ±7 points.
- Parallelism: qwen3.5:9b is the slowest and owns the local GPU, so its 3 runs go **one after another**; while they run, the hosted models run beside them: **3 Haiku runs at once**, and **as many Nemotron runs as the rate limit allows** (NVIDIA free tier 40 requests/min; `rpm:` in `providers.yaml` is shared across processes, so more parallel runs only queue).
- `matrix_report.py --append` adds one row per (model, suite) to `bench/history.jsonl` (mean, min, max over the runs, tokens, wall) and `--write-docs` regenerates the per-version table.
- Floors: qwen3.5:9b single Polyglot run ≥ 21/34 (AGENTS.md North Star); a stronger model never below qwen. A drop beyond the noise is a regression to explain before the next release.

## Checkpoints (read this file at each one)

1. **Planning a card:** list the unit tests, the integration scenario(s) for each new path or flow, and whether a real-model e2e scenario is worth adding. A feature without an integration scenario is not done.
2. **Before opening a PR:** unit (100%), integration and lint pass locally; new deterministic paths are in `docs/architecture/deterministic-paths.md`.
3. **Before merging:** CI green (unit + integration); `TETHER_E2E=1 uv run pytest e2e` run locally, result in the PR body, every failure fixed or explained.
4. **After cutting a release:** start the benchmark matrix on the release (3 runs × 3 models × SWE-bench + ladder), keep working on the next version, and add the means to the table when it finishes.
