# Contributing to tether

Thanks for helping. Tether stays **lightweight, reliable, extensible, model-agnostic, easy to use, resourceful and a token saver**: that list (the *Philosophy Gate*) and the architectural rules live in [AGENTS.md](AGENTS.md), which is the authoritative guide for contributors and coding agents. Read its sections 1-3 before changing behaviour.

## Setup and checks

```bash
uv sync                                                        # environment
uv run ruff check . && uv run ruff format --check .            # lint and format (also formats Python in docs)
uv run mypy tether/                                            # types
uv run pytest --cov=tether --cov-report=term-missing --cov-fail-under=100   # unit tests, 100% coverage (CI)
uv run pytest integration -q                                   # integration: scripted model, no network (CI)
TETHER_E2E=1 uv run pytest e2e                                 # e2e, local only (needs the tether-ollama container)
```

Four test layers, each with its own rules in [tests/README.md](https://github.com/igormcsouza/tether/blob/main/tests/README.md):
**unit** (`tests/`, 100% coverage, fakes only), **integration** (`integration/`, the real CLI with
the proxy playing the model, runs in CI), **e2e** (`e2e/`, a real model, local before every merge)
and **benchmarks** (`bench/`, after each release).

## Pull requests

- One PR per task, Conventional Commits (`feat(scope): ... (#N)`, `fix(...)`, `docs(...)`, `release: vX.Y.Z ...`), squash-merged to `main`.
- Update the docs in the same PR (README, the MkDocs pages, `docs/release-notes.md`); see *Two audiences, two jobs* in AGENTS.md section 5.6 for what belongs where.
- A behaviour change carries a measured result in the PR body (bench or e2e delta), reported honestly even when it is flat. Put the `TETHER_E2E=1 uv run pytest e2e` result in the PR; CI cannot run it.

## Testing: golden traces, e2e scenarios and the model bench

Tether is a deterministic envelope around a random model, so a change to framing, folding,
nudges, tools or retries can silently change what the model is shown. Golden traces make that
visible without a model, a network or any judgment.

Each `tests/golden/<name>.json` is a scripted session: workspace files, stubbed network
tools, the model's recorded steps and optional `send` phases. `tests/test_golden.py` replays
it through the **real** harness, multiplexer, `edit`/`done`/`mem` tools, context assembly and
folding, and compares everything against `<name>.snap.json`: the exact messages sent at every
step, event types, token estimates, final status/result and final workspace files.

- A PR that changes nothing the model sees keeps every snapshot green. A PR that does shows a
  JSON diff to approve or reject in review.
- Intended change: `UPDATE_GOLDEN=1 uv run pytest tests/test_golden.py`, then review the diff.
- Record a real run: `python scripts/record_golden.py <db> <session_id> tests/golden/<name>.json --stub web`
  (trim or sanitise third-party text first).

Shipped traces: a real researcher run (web stubbed, plain-text `done` nudges), a synthetic
coding run covering the edit failure modes seen with small models, and a `done --ask` /
`send` resume, and a range ping-pong (alternating views of one file; the latest read of each range stays unfolded, older ones fold). Add one for every behaviour that must not regress.

### Integration scenarios (CI, real processes, scripted model)

`integration/` drives the real `tether` CLI in a throwaway workspace. A small fault-injecting proxy
(`integration/proxy.py`) stands in for the model, so a scenario can force the situation instead of
hoping a model produces it: answer `429`/`503`, trickle a never-ending body, stall, or **script the
reply** (a fixed tool call, no model). Every scenario asserts on what tether sent and recorded
(requests, events, DB state, exit codes, files). Host-dependent ones (bwrap, Landlock, git) skip
with the reason when the host lacks them. Run with `uv run pytest integration -q`; CI runs it on
every push.

### End-to-end scenarios (local, real processes, real ollama)

`e2e/` holds only the scenarios that call a real model (the `model` fixture, or `@pytest.mark.ollama`).
They reuse the fixtures and the proxy from `integration/`, which passes the model's requests through to
ollama. Assertions hold for any model; task success with a real model is only a *soft* signal (a
warning), never a gate.

```bash
TETHER_E2E=1 uv run pytest e2e                       # ollama at localhost:11435 by default
TETHER_E2E_OLLAMA=http://localhost:11434 TETHER_E2E_MODELS=qwen3.5:9b,gemma4:e4b uv run pytest e2e
```

It is local only (never runs in CI) and skips itself when `TETHER_E2E` is unset, and skips the
model scenarios when ollama does not answer (#307). A model scenario runs once per model in `TETHER_E2E_MODELS`.

| Feature / bug | Scenario | Layer |
|---|---|---|
| Zero optional tools by default, single `act` schema (Rule 2) | `test_defaults::no_optional_tools_by_default` | e2e |
| One short index line per enabled tool (Rule 4) | `enabled_tools_are_one_short_line_each` | e2e |
| Static prefix, KV-cache immutability (Rule 1) | `prefix_is_immutable_across_steps` | e2e |
| Static framing within the token budget (Rule 1/4) | `static_framing_fits_the_token_budget` (ollama's own `prompt_eval_count`) | e2e |
| Disabled built-in teaches how to enable it; JIT `--help` (Rule 4) | `disabled_builtin_tool_error...`, `missing_args_return_compact_help` | integration |
| `done`, `done --ask` + `send`, exit codes 0/2/3/4/5 | `test_lifecycle` | integration |
| `max_steps` is an absolute ceiling, resume never overshoots (#75) | `max_steps_exit_4_and_resume...` | integration |
| Verify gates: fail + circuit breaker, broken gate = `gate_error` (#33), pass | `gate_*`, `broken_gate_*`, `passing_gate_*` | integration |
| `--output-schema` rejects then accepts | `output_schema_rejects_then_accepts` | integration |
| Headless run / wait / read / status | `headless_run_wait_read_status` | integration |
| `429` retried, honoring `Retry-After` (#98) | `test_faults::429_is_retried...` | e2e |
| Persistent 5xx fails loudly, exit 5 (#70) | `persistent_5xx_fails_loudly...` | integration |
| Trickling response hits the per-attempt deadline (#88) | `trickling_response_hits_the_per_attempt_deadline` | integration |
| Auth error names the variable, never the value (#71) | `auth_error_names_the_variable...` | integration |
| Killed worker reported `FAILED`, not `RUNNING` (#85) | `killed_worker_is_reported_failed...` | integration |
| Sandbox: no writes outside the workspace, protected files, env scrub, SSRF guard, read-only profile (Rule 6) | `test_sandbox` | integration |
| Heredoc in `cmd` becomes `stdin` (#97), bare shell command redirected to `bash`, `$`/backtick wrappers, literal `\n` | `test_quirks` | integration |
| Plain-text reply nudged, never completes; loop and cycle stalls (#39) | `plain_text_reply...`, `identical_repeat...`, `two_command_cycle...` | integration |
| `.py` parse warning, SEARCH/REPLACE blocks (#100) | `lost_indentation...`, `search_replace_block...` | integration |
| One done-nudge after a quiet stretch (#74) | `quiet_stretch_after_a_change...` | integration |
| Folding to a recallable tombstone (Rule 5), per-range reads (#99) | `old_observations_fold...`, `two_ranges_of_one_file...` | integration |
| `mem` pin/search; skills enable tools without touching the schema | `mem_pins_...`, `skill_enables_its_tools...` | integration |
| Sub-agents: spawn is async, `wait` digest is compact, `read --full`, `query`, `send` resumes a finished child | `test_agents::agent_*` | integration |
| Child sandbox never wider than its parent | `child_sandbox_is_never_wider_than_the_parent` | integration |
| Pipelines: stages in order, upstream digest reaches the next stage, `act` stays the only schema | `pipeline_runs_stages_in_order...` | integration |
| OpenAI and Anthropic wire formats, declared `command` provider | `test_surface::*_wire_format`, `declared_command_provider` | integration |
| `web search` via `SEARXNG_URL`, `web fetch` (private hosts allowed explicitly) | `web_search_uses_searxng_override`, `web_fetch_reads_a_page...` | integration |
| A skill's own `tools.py`: listed tool runs, unlisted stays unknown and warns | `skill_tools_py_runs_when_listed`, `skill_tool_not_listed...` | integration |
| `stats` / `events` / `misses`; `retro` never edits a skill without `--apply` | `stats_events_and_misses...`, `retro_proposes_rules...` | integration |
| MCP server over stdio runs a session | `mcp_server_runs_a_session_over_stdio` | integration |
| `--no-network` cuts what the default allows (with a control), hard context budget trims old history (with a control) | `test_limits::*` | integration |

**Not covered yet** (add a scenario when touching them): the `claude`/`vllm` flavours of the HTTP
providers beyond the wire format, Anthropic prompt caching, `web fetch` against the real SSRF
list beyond loopback and metadata, `tether pipeline` verify gates and per-stage model routing,
`mem pin --project` across sessions, `retro --apply`, and the real-model-only checks that need a
judge (answer quality).

**Merge gate (manual, because CI cannot run it):** before merging a PR run `TETHER_E2E=1 uv run pytest e2e`, paste the summary into the PR, and mitigate every failure: fix the code, fix a wrong scenario, or write down in the PR why it is acceptable and what follows up. No unexplained red scenario is merged.

**Rule:** a new feature or bug fix ships with a scenario here. If a model must misbehave to
trigger it, script the reply; if infrastructure must fail, add a fault to the proxy.

### Model conformance bench (developers only)

`bench/` holds nine tasks (the `focus` task checks that an exact single-file goal is not lost in a distractor-heavy repo) with hidden-test graders and three runners (Tether, a plain tool loop,
Claude Code) so the same model can be compared across harnesses and releases. It needs real
models, so it is not in CI and not in the package: use it when onboarding a model or before a
release to see friction that scripted tests cannot (the shell-wrapper, bare-command and
tool-name failures behind #109 were found this way). Anything it finds that can be scripted
becomes a unit, golden or e2e test. See `bench/README.md`.

## Releasing

PyPI is published only from a GitHub Release, never from a push or tag.

0. Re-run the commands in `docs/guides/` against the release candidate and fix any output that changed.
1. Bump `__version__` in `tether/__init__.py` (and the version assertion in `tests/test_tether.py`) and update `docs/release-notes.md`.
2. Merge to `main`.
3. Create a GitHub Release with tag `v<version>` (for example `v0.1.0`). The tag must match `__version__` (a leading `v` is ignored) or the workflow fails before building.

The `delivery.yml` workflow then verifies the tag, builds the sdist and wheel, publishes to PyPI with trusted publishing (no secrets) and attaches both files to the release. Pre-releases are skipped: nothing is published or attached.
