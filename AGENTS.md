# AGENTS.md — Tether Architectural & Engineering Guide

This document is the authoritative specification for AI coding agents and human contributors working on **Tether**. Read this file before planning, designing, or modifying any code in this repository.

---

## Guardrails

These win over any other line in this repo. If one contradicts them, follow the guardrail and rewrite that line in the same PR.

1. **Merging.** A change reaches `main` only through a PR with a green CI, **or**, when GitHub Actions is not available (billing, outage), a PR comment showing that the same gates passed locally on top of `origin/main`: commit SHA, commands, results (`pre-commit run --all-files`). A repo with no CI uses the comment route. Agents merge once this holds; do not wait for Actions or for the owner. Product approvals a repo asks for (UI screenshots, content or research direction) are not merge permissions and still apply. Never use `--no-verify`, never force push or push straight to `main`.
2. **Deploying.** Only through GitHub Actions, **or**, when Actions is not available, by hand from `origin/main` with the same steps as the deploy workflow, in the same order. The manual route is pre-authorized: run it without asking. No feature branch, no dirty tree, no improvised command. Stop only for a failed gate, a `cdk diff` change that no merged PR declares, or one on the always-ask list.
3. **Is Actions really unavailable?** The billing block is a red check with **zero steps**. A failed job that ran steps is a real failure: fix it.

   - Tell them apart: `gh api repos/{owner}/{repo}/actions/runs/<run-id>/jobs -q '.jobs[]|{name,steps:(.steps|length)}'`.
4. **Always ask first**, declared or not: deleting or replacing anything that holds data or identities (table, bucket, user pool, KMS key, hosted zone), the deploy role or its OIDC trust, DNS records, a new service with a fixed monthly cost. Also secret or parameter writes and data deletion.

## Project docs

These drive every decision. Read the one that covers your change, follow it, and update it in the same PR.

- `README.md`: setup, run, operate.
- `docs/ARCHITECTURE.md`: before changing code or infrastructure.
- `docs/STYLEGUIDE.md`: before changing anything a user sees.

## Monthly audit (security and cost)

When you start work here, run `gh issue list --label monthly-audit --state all --limit 1 --json number,createdAt,state`. If the last one is over 30 days old, or there is none, finish your task first, then audit: open the report issue (label `monthly-audit`), review code, running cloud resources, cost and attack surface, file one `security` or `cost` issue per finding, close the report with a summary. Read-only: fix nothing, never write a secret's value; in a public repo report security findings privately.

## 0. Architecture Decisions (read first, binding)

[`docs/architecture/decisions.md`](docs/architecture/decisions.md) is the **single source of truth for tether's architecture**: numbered decisions (`AD-n`), open questions (`OQ-n`) and rejected ideas with their evidence. It overrides anything you infer from code or old notes.

1. **Before you plan or change code, read the decisions your change touches** and follow them. Cite the IDs (`AD-12`) in the PR body. If a change would contradict a decision, stop and ask the product owner; do not work around it.
2. **Never edit or reverse a decision on your own.** Change one only when the product owner asks, and in the same PR as the code: update the entry (decision, why, cost, status).
3. **Record every new decision there in the PR that introduces it** (a constant, a default, a trade-off, a rejected alternative). A decision that is not in that page is not decided. Add unresolved questions to `OQ-n`, and tried-and-rejected ideas to "Not adopted" with the evidence.
4. Keep this file's rules and that page in step: if they disagree, the page wins and this file is fixed in the same PR.
5. Orchestration logs (gru store) are local and git-ignored; anything durable they contain belongs in that page.

---

## 1. Mission & Core Philosophy

**Tether** is a general-purpose, headless-first **LLM-Native Micro-Harness** written in Python (`3.12+`), designed to orchestrate both Small Language Models (SLMs like **`ollama/qwen3.5:9b`**) and frontier models (`Claude`, `GPT`, `OpenRouter`, `vLLM`) with minimal context overhead.

Most agent frameworks drown small models in thousands of tokens of JSON schemas and raw tool outputs. Tether flips this model: **it loads zero optional tools by default, keeps fixed framing overhead under 150 tokens, and reserves the context window for business logic.**

### Architectural Grounding: Maia et al. (2026)
Tether implements the architectural principles from *"LLM-Native Applications as a Paradigm for AI-Driven Software Architecture"* (Maia et al., 2026):
1. **Probabilistic Core, Deterministic Envelope:** The LLM is the central reasoning kernel, while tool routing, CLI argument parsing, context eviction, SQLite state transitions, and task termination (`done`) are strictly deterministic.
2. **Explicit Context Governance:** Context is treated as a bounded L1 working memory backed by an ACID SQLite store (`.tether/tether.db` in WAL mode)—never an unbounded append-only transcript.
3. **First-Class AI Quality Attributes:** Every change must be evaluated against **Token Economy**, **KV-Cache Prefix Immutability**, **Self-Healing Probabilistic Execution**, and **Observability**.

### Philosophy Gate (every issue, PR and review is judged against this)
Tether stays **lightweight, reliable, extensible, model-agnostic, easy to use, resourceful and a token saver**, and lets the model drive. A change that fails any line below is rejected or reworked, however useful it looks:
1. **Lightweight:** no new heavy dependency (Rule 7); prefer stdlib and existing modules over new ones; no code for hypothetical needs.
2. **Token saver:** no growth of the static prompt (< 150 tokens, Rule 1/4). Every per-turn addition (a note, a hint, a trace) has a character cap, fires only when its trigger is true, is justified with a token-budget test, and shows a measured gain; one that stops paying for itself is removed, not kept in case.
3. **Reliable:** failures self-heal or fail loudly with an actionable message, never hang or crash silently; the deterministic envelope (loop, SQLite, sandbox, `done`) never relies on the LLM.
4. **Extensible, no if/else hell:** new behaviour comes through providers, skills, `@tool`, config or an existing mechanism (normalizers, notes, gates, restore), not a hardcoded special case in the harness core. A fix is one general rule, never a branch for one model, one command, one exercise or one failure seen in a benchmark; it must hold on a task outside the benchmark that found it. Before adding a branch, extend the mechanism that already handles the case; a PR that adds a special case removes or merges another, or says in its body why it cannot.
5. **Model-agnostic:** no behaviour tied to one vendor or model; small local models and frontier models take the same code path.
6. **Easy to use:** zero-config defaults, short CLI/SDK surface, errors that say what to do next, docs in the same PR (5.4).
7. **Resourceful:** reuse existing primitives (`act`, SQLite store, FTS5 recall) before adding a new one.
8. **The model orchestrates, the harness informs and bounds:** the harness gives the model facts (test results, failing test source, what changed, what was restored) and keeps it safe and bounded (sandbox, step/token budgets, `done` gates); it does not plan for the model, pick its approach or police its style. Undoing or refusing a model's action is limited to safety (Rule 6), lost files (AD-51), a file it left unparsable (F5), putting back its own best version and not re-running a stalled repeat (AD-21, including the pointer for a re-read of an unchanged file, #199); quirk fixes (5.3) keep the command's intent; measured steering (refusing whole-file rewrites, nudge wording variants) cost passes or changed nothing (see Not adopted in `docs/architecture/decisions.md`).
9. **Easy on small models:** one action primitive, plain one-line notices in one fixed form (`[TAG] what happened. what to do`), no new syntax, flags or protocols the model must learn; tolerate its quirks (5.3) instead of asking it to be precise. A feature `qwen3.5:9b` cannot use correctly without extra prompting is not a default.
10. **Less is a feature:** deleting a mechanism that no longer measures a gain is a valid PR (with its `north star:` line); behaviour is judged by what the model does with it, not by how sensible it sounds.

Reviewers and the Team Leader cite the failing line when they reject a change.

### North Star (reached and accepted; tracker #173, closed 2026-12-02)
**Polyglot-Python pass rate on `ollama/qwen3.5:9b` (our weakest model), default config, 34 exercises.** The target was 74% by v0.4.0. On 2026-12-02 the product owner accepted the v0.3.15 result: **76% overall (26 of 34 exercises pass in at least one of three full runs) and 68% in a single run (23 of 34; single runs land at 21-23 of 34, noise about ±2).** The remaining failures are the model's own limits (a wrong first design never revised, patches it cannot apply), not harness friction, so the number is now a **floor to defend**, not a goal to chase. Work goes back to features and minor bugs; harness steering aimed only at the never-passed exercises (bowling, connect, forth, hangman, paasio, poker, react, sgf-parsing in the last three full runs) is not planned for:
1. Every behaviour change must show it does not lower this number (or tokens per solved exercise at the same pass rate). A full single run below 21 of 34 (68% minus the noise) is a regression to explain before release. A change aimed at the number must say how it moves it; a benchmark that cannot show a change in it is not run.
1b. The general-purpose default (no role) is the official number. A shipped `swe` role (#172, not built) would be reported next to it and must never score below the default.
2. Weakest-model rule: every stronger model must score at least what `qwen3.5:9b` scores (at least 68% single run).
3. Other indicators (tokens per pass, steps, wall-clock, prompt size, coverage) may slow or pause but never degrade between releases.
4. Floor, a promise rather than a goal: every task delivers a real, honest, usable result in a fair time; no unretried outage, no empty result, no unrelated hallucinated deliverable (#171).
5. Every behaviour-change PR body ends with `north star: <before> -> <after> (runs, noise, run dir)`, flat included; `bench/history.jsonl` is updated at every release.

---

## 2. The Golden Rules (Non-Negotiable Invariants)

### Rule 1: Static Prefix & KV-Cache Immutability
- **NEVER** dynamically mutate the system prompt prefix or the JSON `tools` array sent to the model provider mid-session.
- Local inference engines (`Ollama`, `llama.cpp`, `vLLM`) rely on exact prefix matching for KV-cache reuse.

### Rule 2: The Single Action Primitive (`act`) & Zero Default Tool Bloat
- Tether exposes **only one JSON tool schema** to the LLM: `act(cmd: str, stdin: str | None = None)`.
- **By default, no optional tools are loaded**—only the mandatory `done` termination command is active unless the caller explicitly loads tools via CLI (`--tools web,bash` or `--tools all`), SDK (`tools=[...]`), or a Skill (`tools: [...]` in YAML frontmatter).
- Multiline payloads (file contents, code patches, final markdown reports, scripts) **must** be passed via `stdin` rather than complex shell-escaped strings inside `cmd`.

### Rule 3: Explicit Termination (`act("done", stdin="...")`), Interactive Inquiry (`done --ask`), & Pre-`done` Verification Gates
- Sessions do **not** terminate simply because the model emitted a text response without a tool call (small 9B models frequently "think out loud" before acting).
- A task only completes when the agent explicitly calls `act("done", stdin="<final deliverable>")` (or `act("done '<short answer>'")`), pauses for human/parent input via `act("done --ask", stdin="<question>")` (transitioning the session to `WAITING_INPUT` and releasing the worker process until resumed via `send`), or hits `max_steps` (handed back as `WAITING_INPUT`, `send` resumes it with a fresh budget). A bare `done` (no answer, no stdin) completes with the result `Done.` and still runs the `verify` gates; `done --ask` with no question is an error (#169).
- A bash command that needs approval to run outside the jail (#59) also pauses as `WAITING_INPUT` (`[APPROVAL NEEDED] <command>`, JSON `approval: {command, prefix}`); `send approve` runs it and resumes, any other reply refuses it.
- If the model emits plain text without calling `act`, the harness appends a brief deterministic nudge reminding it to either execute a command or call `done`. A reply of 80 or more characters may be the answer: the nudge says it was not delivered and to pass it to `done`, and a session that still ends `WAITING_INPUT` (stuck or out of steps) carries the last such reply in its result, marked "never confirmed with `done`" (at most 2,000 chars, #173). Lookups by built-in tools (`web search|fetch`, `mem search|recall`, `agent status|wait|read|query`) count as reads, not changes.
- When the steps run out without `done` (or a stuck session is handed back), one last answer-only model call asks for the final answer (`[FINAL ANSWER]`; Ollama gets no tools, OpenAI-compatible and Anthropic get `tool_choice: none`): a plain-text or `done` reply leads the `[STUCK ...]` summary, a command in it is never run and is answered once. Before any change, 12 read-only steps in a row (then every 8 more) append a one-line `[NUDGE]` to make the edit or call `done` (#127); with neither `bash` nor `edit` enabled it asks for the answer or one more lookup. Seven reads of one file in a row with no change are a `cycle_stall`, a rewrite back to a content the file already had is a quiet step, and a bare `echo` (no redirect, pipe, substitution or second statement) runs but counts as a stall with a `[NUDGE]` (AD-50), and 4 stall warnings without a change (#92) first get one `[WRAP UP]` turn (a read-only session is asked for its final answer, a session that already changed something is asked to call `done` with what is done and what is left, unless its `verify` gates or green test already finish it; that model call is answer-only like the `[FINAL ANSWER]` one, and a `done` in its reply, native or as text, completes the session as usual, AD-56). Being stuck any way (the stall guard's warnings still unanswered after the wrap-up, or the same check command failing 3 times with an edit in between; a run on files the model has not changed does not count, AD-21, and a run that fails fewer tests than any before it starts that count over, AD-59) restarts the session: one `restart` turn (event_type `restart`, at most 6000 chars: the files as the model left them, the last failing output, counts of what was tried; failed commands are not replayed) and the history continues from that turn alone. After 2 restarts, being stuck again hands the task back: the session ends `WAITING_INPUT` (exit code 2) with a `[STUCK ...]` summary as its result, so the caller can refine the request and `send` it. 0 static prompt tokens, no extra model call; `tether stop <id>` terminates a detached worker (#89). When that restart comes from the same check command failing 3 times, the files the model changed go back to the best version so far (the run that failed fewest tests while passing most), or to how they started when there is none (Olausson et al. ICLR 2024); the message names that version's failing tests instead of quoting the failed code; files it created stay (AD-21). A run counts as near a pass when at most 3 tests fail (counted from the runner's summary line, so `| head` cannot hide failures) and more tests pass than fail: the harness keeps that version, and once 3 later runs fail to beat it, its files go back in place with one `[RESTORED]` line and the history stays (no restart turn, #173).
- When `verify` gate commands are configured (via `Harness(verify=[...])`, CLI `--verify`, or Skill YAML `verify: [...]`), `Harness.execute_session` deterministically executes each command inside the session's `SandboxPolicy` before allowing `done` to transition to `COMPLETED` (consuming 0 static prompt tokens until a gate fails). A gate runs under its own timeout, 300 s by default (`TETHER_GATE_TIMEOUT` seconds overrides it). A gate that errors instead of failing (sandbox violation, exit 124/126/127) ends the session `FAILED` at once as `gate_error` ("gate misconfigured"), without counting toward the consecutive-failure abort. Before the first model call every gate is pre-checked (`tether/gates.py`): an empty gate, one that cannot be parsed, or a program that does not exist (every command of a `&&`/`||`/`;`/`|` chain; relative paths are looked up in the workspace) ends the session the same way with no tokens spent (#82). When the stall guard is about to restart or hand back a session and gates are configured, it runs them first: a change was made and every gate passes, so the session ends `COMPLETED` ("Finished by the harness"), since the deterministic gate is the completion criterion the caller asked for (#163). With no gates, the model's own last passing test run (runner-recognised, nothing changed since, still green when re-run) is the implicit gate, at a stall and at the step cap; a passing run after a change also appends a one-line `[NUDGE]` to call `done` (#177).
- Opt-in monitor (#412, `Harness(monitor=)`, `tether run --monitor MODEL`), off by default: when a stall or explore-nudge detector fires, a second model answers `continue`, `note` or `escalate` (at most 6 calls per session, 0 tokens otherwise, `tether/monitor.py`). It never changes the prefix, the tools, the budgets or the gates; `escalate` hands the session back as `WAITING_INPUT` (AD-67).

### Rule 4: Progressive `--help` (JIT Schema Disclosure)
- The system prompt lists at most **1 line per enabled tool namespace** (`- <name>: <short summary>`, target **≤ 12 tokens per entry**).
- Full parameter signatures, defaults, and docstrings are revealed **Just-In-Time (JIT)** when:
  1. The model explicitly runs `<cmd> --help`, OR
  2. The model invokes `<cmd>` with missing/invalid arguments (self-healing error response, never an unhandled Python exception).
  3. The model invokes a built-in tool that is not enabled: the error says it is disabled, lists the enabled tools and how to enable more (error responses are history, never prefix). A shell command with `bash` off says the session has no shell and points to the enabled tool that does the job (`curl` -> `web fetch`), not to the flags only the caller can pass.
  4. A JSON reply to `web fetch` is read by path (`<url>#info/version`, a JSON Pointer with the leading `/` optional); one bigger than a page prints an outline of its keys and sizes with the command to open one (AD-53).
- Auto-generated `--help` output must remain ultra-compact (**≤ 60 tokens** per command).

### Rule 5: Ephemeral Observation Folding
- Raw tool outputs (`bash` stdout/stderr, `web` page contents, `--help` outputs) are stored in full inside SQLite (`observations` table). While the history fits in half of `max_context_tokens` (the target) nothing is folded by age. Above it, by default (auto mode, #205) observations older than $K$ turns ($K = 2$) fold oldest-first only until the history is back under the target, so crossing it by a little folds a little. ANY unedited re-read of a file (not only a re-read of a folded observation) lengthens $K$ by one for the session, bounded by 8 (`AUTO_FOLD_MAX_K`). An explicit `--fold-after N` (or `fold_after` in providers.yaml/MCP) keeps the fixed rule: above the target every observation older than $N$ turns folds. `fold_rules` (providers.yaml entry key or `Harness(fold_rules=)`, #385) change which observations fold by age per command prefix (`keep_live`, `fold_after`, `fold_first`); the window budget still folds any of them under pressure.
- After $K$ turns, the `ContextAssembler` deterministically folds old observations (when selected by the rule above) into a 1-line tombstone:
  ```text
  [obs_3 folded: `web fetch https://...` (3,420 chars) | use `mem recall obs_3` to expand]
  ```
- Exception: the latest read of each of the last 8 files (`edit view <p>`, `bash cat/head/tail/sed -n <p>`; paths normalized against the workspace) is not folded until `<p>` is changed in the workspace (found by comparing the files before and after each command) or re-read. The head+tail elision still applies (an observation may use up to a third of `max_context_tokens`, at least 2,400 chars), and under `max_context_tokens` pressure it is folded like any other (oldest first). The `mem recall` hint is shown only when `mem` is enabled (else "re-run the command").
- A recognised test command piped to `head` (`<tests> 2>&1 | head -N`, nothing else piped) runs without the pipe and is cut by `bash` itself: first N lines, a `[... K lines cut by head ...]` marker, the last 6 lines and the tests' own `[exit N]`, so the summary and exit code survive (0 static prompt tokens, #173).
- When a recognised test command fails, the harness appends the source of up to 3 failing test functions named in the traceback (`[failing test source]`, workspace files only, at most 1,500 chars, skipped when the output already shows it) so the model sees the test's inputs (0 static prompt tokens, no model call, #173). When a command fails with `cannot import name 'X' from 'm'` or `module 'm' has no attribute 'X'` and `m.py` is a workspace file, one `[HINT]` line says where `X` is defined (inside `class C`/`def f`) or that the file has no top-level `X` (AD-52). `No module named 'X'` for a non-workspace module, or a missing/refused pip, gets one `[HINT]` with a no-root workspace-venv install (`uv venv && uv pip install X`), once per package (AD-54). When the same suite ran before (same test count; after a restore, the restored version's run) and tests that passed then fail now, one `[REGRESSION]` line names them and the newly passing ones (at most 5 names each, 400 chars, #173). When a command that writes existing workspace files (`edit write|replace <p>`, `> p`, `>> p`, `tee p`) leaves all of them with the same code (identical bytes, or for `.py` an identical AST), one `[NUDGE]` line says so (`tether/unchanged.py`, at most 200 chars, 0 static prompt tokens, #173).
- A `bash` command that leaves a workspace `.py` file unparsable (it parsed before the command) is undone: the old bytes are written back and one `[REVERTED]` line per file (at most 3) says so, quoting the line the parser stopped at (at most 120 chars), before the auto-test and the notes run (F5, `tether/unchanged.py` `broken_by_command`, 0 static prompt tokens, no model call). `edit` commands are not reverted (`edit` warns on its own).
- Repair loop around tests (#173, 0 static prompt tokens, no model call): once the model has run a recognised test command, the harness re-runs it after each command that writes an existing workspace file and appends the result (`[auto-test]`, Aider's auto-test), so no version is typed blind; it keeps the broadest test command (most tests run), and a green run of fewer tests than that is neither the done nudge nor the implicit gate (AD-60). When the same tests fail again after a change, or at most 3 fail, a runtime trace of the smallest failing test is appended once per failing set (`tether/trace.py`: calls into workspace code with arguments and results, 2 levels deep, at most 30 lines / 1,500 chars; LDB, Zhong et al. ACL 2024).
- History is replayed as structured `tool_calls` + `tool` results (providers with `structured_history = True`; textual `act('...')` form only as fallback), with `stdin` replayed as a real 400-char prefix, never a `<N chars>` placeholder. A whole-file write in a bash heredoc (`cat > p << 'EOF'`) is replayed in full only while it is the latest whole write of `p`; once `p` is written whole again, its body is replayed as a 400-char prefix too (AD-63). A call and its result are trimmed together.

### Rule 6: Deterministic Security Envelope (Never Trust the LLM for Safety)
- Safety boundaries around `bash` and `edit` are enforced **deterministically by `sandbox.py` and the OS kernel**, never by system prompt instructions.
- Default profile is `workspace-write`:
  - All `edit` and `bash` paths are canonicalized (`Path.resolve()`) and confined to `workspace_root`.
  - Sensitive files/directories (`.env*`, `.git/config`, `.git/hooks`, `~/.ssh`, `.tether/`) are deterministically protected from mutation or read exfiltration. A session store placed in the workspace outside `.tether/` (`TETHER_DB`, `Harness(db_path=)`) is protected too: its file and `-wal`/`-shm`/`-journal` siblings are masked under `bwrap`, and `bash` commands and `edit` paths naming it are refused under every jail (AD-55).
  - `bash` subprocesses get an allowlisted environment only (secrets with any name are dropped; opt-in via `TETHER_ENV_PASSTHROUGH`). `web fetch` blocks loopback/private/metadata addresses (SSRF guard). `SandboxPolicy(network=False)` / `--no-network` adds `--unshare-net` (fails closed without `bwrap`, Landlock cannot do it; children can only narrow it).
  - On Linux, `bash` uses **`bwrap` when available, else Landlock (Linux 5.13+, no privileges), else fail closed** (AD-35). Landlock keeps the secret-file text rules on (the path and `..` rules are the kernel's, as under `bwrap`, so `ls /usr/bin` reads), cannot hide secrets inside the workspace, and cannot block network or unix-socket connects (signals are scoped off on ABI 6+), so `--no-network` still needs `bwrap`. With `bwrap`: `bwrap` (Bubblewrap) / `unshare` (read-only `/`, hidden `/home` and `/var/tmp` tmpfs (existing `PATH` dirs under them, e.g. `~/.local/bin`, are re-bound read-only so `uv`/`node` still run, #76), `/run` unix sockets such as `docker.sock` masked, read-write bind on `workspace_root` with secret-looking files at any depth (`.env*`, `*.pem`, `*.key`, ...), `.tether/`, `.git/config` and `.git/hooks` masked at the mount level, `PR_SET_NO_NEW_PRIVS`), falling back to a strict deterministic command allowlist/denylist (path, `..` and `.env` text rules run only in this fallback, the mounts enforce them under `bwrap`, #125; `.env.example`-style templates are not secrets) (`rm -rf /`, `sudo`, `dd`, `mkfs`, `chmod 777`, etc. blocked). Without a jail (neither `bwrap` nor Landlock), write sessions fail closed unless the caller opts out (`--allow-unsandboxed`, `allow_unsandboxed=True`, MCP `allow_unsandboxed`, or `TETHER_SANDBOX=container`); children inherit the opt-out and can only drop it.
  - Optional rlimits on `bash` (and `--verify` gates): `SandboxPolicy(limits=)` / `--limit cpu=S mem=MB procs=N fsize=MB` / MCP `limits`; off by default, Linux only, validated by `parse_limits` (unknown key, non-integer, <1 or too large is a ValueError); a hit appends one `[limit hit: ...] Instead:` line; children can only lower limits.
  - A command that deletes files that were in the workspace before the session gets them back right after it (tracker bytes, 256 kB each) with one `[KEPT]` line, unless the goal asks to delete/remove/move/rename/clean up (AD-51, #350).
  - Sub-agents spawned via `agent spawn` strictly inherit or narrow their parent session's `SandboxPolicy` (no privilege escalation), and their tools: a child gets the named tools the parent has (all of the parent's when none survive; a skill's own `tools.py` tools pass), and the spawn output names any left out (AD-57).
  - Commands that run outside the jail come only from the allowlist (`--allow`, `.tether/allow.json`, MCP `allow`, #59). Matching is by whole tokens, with no shell (metacharacters are refused), never in read-only or `--no-network` sessions, and git options such as `-c`/`-C`/`--receive-pack` stay jailed. MCP `allow` is an exception to "callers can only narrow", like `allow_unsandboxed`, and only on a server started with `--permit-widen` (#306).
  - Escalation (#59): a command whose prefix is in `SandboxPolicy.escalate` (default `git push|pull|fetch|clone|worktree|config`, `gh`, `docker`; replaceable) and not allowlisted pauses the session as `WAITING_INPUT` with `[APPROVAL NEEDED]`. Only the caller approves (`Harness.send`, `tether send <id> approve`, `tether allow`, MCP `tether_send`), never a model's `agent send`; the approved prefix (2 words for git, else 1) goes to the project's `.tether/allow.json`. Never offered for metacharacters, unsafe git options, read-only or `--no-network` sessions.

### Rule 7: Zero Framework Bloat
- **Do NOT add heavy dependencies** like `langchain`, `llamaindex`, `crewai`, `litellm`, `chromadb`, or vendor SDKs (`openai`, `anthropic`).
- Use Python standard library (`asyncio`, `sqlite3` with FTS5, `shlex`, `inspect`, `dataclasses`, `typing`, `argparse`, `subprocess`) + ultra-lightweight essentials (`httpx`, `pyyaml`).

---

## 3. `v0` Architecture & Module Specifications

```text
tether/
├── __init__.py          # Public SDK exports: Harness, Pipeline, Session, Skill, SandboxPolicy, tool
├── cli.py               # Headless-capable CLI: `tether run|pipeline|status|read|query|send|list|wait|stop|stats|retro|diff|events|misses|mcp|export|doctor|replay` (`--json` + documented exit codes)
├── harness.py           # Control Plane: bounded agent loop, pipelines, SQLite inbox, worker spawn
├── pipeline.py          # Workflow Plane: declarative multi-stage YAML pipelines & model routing
├── api.py               # Agent-facing JSON session view, exit codes, events (`--json`)
├── mcp.py               # Optional (`tether-sdk[mcp]`) stdio MCP server (`tether mcp`): tether_run/status/wait/read/send/list/stats/query
├── schema.py            # JSON Schema subset validator for `--output-schema` (a `done` gate)
├── retro.py             # Offline post-mortem: friction trace -> ≤2 Learned Rules (`tether retro`)
├── store.py             # SQLite WAL + FTS5 RAG (.tether/tether.db): sessions, turns, inbox, obs, chunks_fts
├── sandbox.py           # Security Plane: workspace-write jail, env scrubbing, Linux bwrap/unshare or Landlock
├── landlock.py          # Landlock jail (stdlib + ctypes), the fallback when bwrap is blocked (AD-35)
├── multiplexer.py       # Action Plane: `act(cmd, stdin)` parser, command registry, JIT --help
├── decorator.py         # `@tool` introspection: converts Python type hints + docstrings to CLI specs
├── context.py           # State Plane: ContextAssembler, EphemeralFolder, token estimator
├── repair.py            # Repair loop around tests: test-output readers and the RepairLoop state (auto-test, regression, restore)
├── trace.py             # Runtime trace of the smallest failing test (calls, arguments, results)
├── gates.py             # Pre-check of `--verify` gates before the first model call (empty, unparsable or missing program -> `gate_error`)
├── monitor.py           # Opt-in monitor (#412): a second model judges one detector firing (continue, note, escalate)
├── diff.py              # `tether diff`: what a session changed, from the `file_snapshots` table
├── export.py            # `tether export`: a session as a Markdown transcript
├── doctor.py            # `tether doctor`: checks Ollama, model, bwrap, providers.yaml and the DB, and says what to fix
├── progress.py          # Live progress on stderr for a foreground `run` (dots, `--verbose`)
├── worktree.py          # Git worktrees for `tether run --worktree` (create, setup, commit; only harness code runs git)
├── skills.py            # Skill loader: Markdown + YAML frontmatter + optional sibling `tools.py` (its tools must be listed in `tools:`)
├── builtin_skills/      # Built-in skills (`swe`), searched last so a user's skill of the same name wins
├── providers/
│   ├── base.py          # Abstract async ModelProvider protocol (`generate(messages, tools)`)
│   ├── ollama.py        # Native Ollama `/api/chat` httpx adapter (`num_ctx`, `keep_alive`)
│   ├── openai.py        # OpenAI-compatible `/v1/chat/completions` httpx adapter (GPT, vLLM, Groq, OpenRouter)
│   └── anthropic.py     # Native Anthropic `/v1/messages` httpx adapter (Claude)
└── tools/
    ├── done.py          # Mandatory explicit completion command (`done`)
    ├── bash.py          # Kernel-sandboxed, env-scrubbed, workspace-bounded shell execution
    ├── web.py           # Zero-config DuckDuckGo Lite httpx search (+ Brave/Tavily/SearXNG env override) & reader
    ├── edit.py          # Workspace-jailed file viewing (`view`) & stdin patching (`write`, `append`, `insert`, `replace`)
    ├── mem.py           # Working scratchpad (`pin`/`unpin`), FTS5 search (`search`), & recall (`recall`)
    └── agent.py         # Async multi-agent orchestration (`spawn`, `status`, `wait`, `query`, `read`, `send`)
```

### Key Subsystem Contracts

#### A. SQLite WAL State + FTS5 RAG Store (`store.py`) & Headless Execution (`cli.py` / `harness.py`)
- Default DB path: `.tether/tether.db` (configurable via `TETHER_DB` or `Harness(db_path=...)`) with `PRAGMA journal_mode=WAL;`.
- Tables:
  - `sessions`: `id`, `parent_id`, `status` (`PENDING`, `RUNNING`, `WAITING_INPUT`, `COMPLETED`, `FAILED`), `model`, `skill`, `tools_json`, `sandbox_json`, `goal`, `result`, `step_count`, `max_steps`, `peak_tokens`, `total_prompt_tokens`, `total_completion_tokens`, `pid`, `created_at`, `updated_at`.
  - `turns`: `id`, `session_id`, `step`, `role`, `content`, `tool_cmd`, `tool_stdin`, `obs_id`, `prompt_tokens`, `completion_tokens`, `duration_ms`, `event_type` (`ok` | `nudge` | `loop_stall` | `cycle_stall` | `syntax_error` | `tool_error` | `gate_fail` | `gate_error` | `sandbox_violation` | `completed` | `restart`), `rule` (refused rule for `sandbox_violation`, else `''`), `created_at`.
  - `observations`: `id`, `session_id`, `step`, `cmd`, `raw_output`, `summary`, `char_len`.
  - `chunks_fts` *(SQLite FTS5 Virtual Table)*: `session_id`, `source_type` (`result` | `observation` | `pin`), `source_id`, `chunk_index`, `content` — automatically indexes ~150-token paragraph/heading chunks of all observations, pins, and final `done` deliverables for sub-millisecond BM25 RAG (including cross-session project search via `mem search --project <query>`).
  - `pins`: `session_id`, `key`, `value` (supports session-scoped working memory and workspace-wide semantic facts under `GLOBAL_SESSION_ID = "__project__"` via `mem pin --project <key> <val>`).
  - `inbox`: `id`, `session_id`, `message`, `consumed` (`0` or `1`), `created_at`.
- **Agent-to-Agent Interface (`api.py`, `mcp.py`):** `--json` outputs (schema `v: 1`), exit codes `0` completed / `1` usage / `2` waiting (also stuck or out of steps, handed back) / `3` gate / `5` worker error / `6` wait timed out, failure text on stderr, a foreground `run` writes `session ses_<id>` to stderr at creation (#90), `--result-file`, `--output-schema`, `tether events`. `tether mcp` serves the same JSON over stdio and requires the optional `tether-sdk[mcp]` extra (official `mcp` SDK, imported lazily so core stays dependency-light; Rule 7 allows it as an extra only); its sandbox is always rooted at `--workspace` and callers can only narrow it (exceptions: `allow_unsandboxed`, see #124; `allow`, the command-prefix allowlist that runs outside the jail, see #59; both only on a server started with `--permit-widen`, #306). Details: `docs/reference/agent-interface.md`.
- **Telemetry & Failure-Mode Inspector (`tether stats`):**
  - `tether stats [--model <m>] [--skill <s>] [--limit <n>]` aggregates per-model pass rates, cumulative token economy (`total_prompt_tokens + total_completion_tokens`), step latency, and self-healing ACI friction (`nudge`, `loop_stall`, `cycle_stall`, `syntax_error`, `tool_error`, `gate_fail`, `gate_error`), plus a top-offenders breakdown by tool command (a leading `cd <dir> &&` is skipped; no command is `(no command)`, #79). A `notices followed:` section shows, for each notice that asks the model to act (`tell:quiet`, `tell:explore`, `tell:green`, `tell:wrapup`), how often it fired and how often the next step did what it asked (a `done` counts by its recorded outcome, so one typed as text counts too); with `--json` it is the `notices` key (`{id, fired, followed}`).
- **Post-Mortem Distillation (`tether retro <session_id> [--apply] [--model <m>]`):** offline only (never mutates a live prompt). `store.extract_friction_trace` pulls `inbox` corrections and `loop_stall`/`cycle_stall`/`syntax_error`/`tool_error`/`gate_fail`/`gate_error` turns (+ the fixing command); one bounded LLM pass yields ≤2 rules (≤30 tokens each, deduped against existing rules). Prints a unified diff of `SKILL.md`; `--apply` appends under `## Learned Rules` (or pins to project memory when no skill was used).
- **Headless Worker & Live `send` Contract:**
  - `max_steps` is the absolute session ceiling. `send` on a session that used its steps extends it to `step_count + <Harness budget>` (a session paused earlier keeps its remaining budget), so `step_count` never exceeds `max_steps` (#75).
  - `max_tokens` (CLI `--max-tokens`, `Harness(max_tokens=)`, MCP `max_tokens`) is an optional budget of prompt + completion tokens, checked after each step: when reached the session ends `WAITING_INPUT` (exit 2) with `[TOKEN BUDGET] used N of M tokens`, and `send` grants the same amount again. No budget, no change.
  - `tether run --worktree [--worktree-from <ref>] [--setup <cmd>]` runs the session in a git worktree on branch `tether/<id>` and commits the result there when it stops (`worktree.py`; the model never gets git). The session JSON carries `worktree`, `branch` and `commit`; the MCP `tether_run` accepts `worktree` (no setup command) and `workspace` (an absolute directory inside the server's workspace, anything else is refused, #242).
  - `file_snapshots(session_id, path, content)` keeps the first bytes the session saw of each file that changed in the workspace (NULL for a file it created), found by comparing the files before and after each command (`tether/workspace.py`), 256 kB each. `tether diff` compares them with the current files, and names files whose mtime falls in the session window with no snapshot as changed by commands it could not track (#280), e.g. a background process.
  - `tether replay <id>` re-runs a session's goal in the current directory with its saved tools, skill, sandbox, output schema and params (not its gates) and prints both runs side by side; `tether export <id>` prints a session as Markdown; `tether doctor` checks the setup and exits 1 when a check fails.
  - `SQLiteStore.get_session`/`list_sessions` reap dead workers: a `RUNNING` session whose stored `pid` is gone becomes `FAILED` with `Worker died (pid N) before finishing` (#85).
  - `tether run --headless ...` creates the session row in SQLite and spawns `python -m tether.cli _worker <session_id>` via `subprocess.Popen(..., start_new_session=True)`, printing `<session_id>` immediately to stdout.
  - Before each step, the running worker queries `inbox WHERE session_id = ? AND consumed = 0` and injects any new user/parent messages into the conversation.
  - If `tether send <session_id> "msg"` (or `agent send`) is called when the session is `WAITING_INPUT`, `COMPLETED`, or `FAILED`, it inserts the message into `inbox`, sets status back to `RUNNING`/`PENDING`, and spawns/resumes the worker from the persisted SQLite state.

#### B. Always-Async Sub-Agent Tool (`tools/agent.py`) & Deterministic Pipelines (`pipeline.py`)
- Sub-agents share the same `.tether/tether.db` with `parent_id` set to the caller's `session_id`:
  - `agent spawn [--skill <name>] [--model <m>] [--tools <t1,t2>] <goal>` $\rightarrow$ spawns a detached headless session and immediately returns `ses_<id>`.
  - `agent status <id>` $\rightarrow$ returns 1-line status, step count, and last command.
  - `agent wait <id1> [id2 ...]` $\rightarrow$ asynchronously polls SQLite until the specified child session(s) finish and returns a **compact ~50-token digest** (status, total chars/chunks, 2-line preview) so the parent's context window is never flooded.
  - `agent query <id|--all> <query> [--top 3]` $\rightarrow$ queries `chunks_fts` (BM25 ranking) across the sub-agent's final deliverable and raw observations, returning only the top-K relevant chunks (~200–300 tokens).
  - `agent read <id> [--full]` $\rightarrow$ reads the child session's digest or full `result`. The CLI `tether read <id>` prints the full result by default (`--full` accepted for parity; `--digest` for the digest).
  - `agent send <id> <message>` $\rightarrow$ queues a message into the child session's inbox (or resumes it if completed).
- **Deterministic Multi-Stage Pipelines (`tether pipeline <pipeline.yaml> "<goal>"` & `Harness.run_pipeline`):**
  - Each stage runs in its own isolated `SessionRecord` (`parent_id = pipeline_session_id`) with heterogeneous model routing (`stage.model`), stage-level `verify` gates, and strict sandbox monotonicity (`root_sandbox.attenuate(stage.sandbox)`).
  - Resume (`tether pipeline --resume <id>`) re-runs from the first stage not `COMPLETED` and reuses earlier completed stages; the manifest path is stored under the `pipeline_source` sandbox_config key.
  - Downstream stages receive a compact ~50-token digest of upstream stages plus automatic `agent query` / `agent read` access to upstream `chunks_fts` deliverables.

#### C. Skills System (`skills.py`)
- Discovers skills in `./skills/` and `~/.tether/skills/`, then the built-in `tether/builtin_skills/` last (so a user's skill of the same name wins).
- Supports either `skills/<name>.md` or `skills/<name>/SKILL.md` with YAML frontmatter:
  ```yaml
  ---
  name: researcher
  description: Fast web research and synthesis
  model: ollama/qwen3.5:9b
  tools: [web, mem]
  verify:
    - pytest -q
  max_steps: 15         # optional; explicit caller value > skill > providers.yaml > default
  context_tokens: 32768 # optional; same precedence (#172)
  fold_after: 2         # optional; same precedence; omit for the automatic fold
  monitor: ollama/qwen3.5:9b # optional (#412); explicit > skill > off
  fold_rules: [{prefix: pytest, fold_first: true}] # optional (#385); explicit > skill > providers.yaml
  params: {temperature: 0.2} # optional; merged with the caller's params, caller keys win
  ---
  ```
- If `skills/<name>/tools.py` exists, any `@tool`-decorated functions inside it are loaded with the skill and registered into the session's multiplexer when their name is also listed in the skill's `tools:` (otherwise: `unknown command`). A skill's own custom tools are opt-in like any other, so they must be listed in `tools:`; loading a skill whose `tools.py` defines an unlisted `@tool` emits a `UserWarning` (0 prompt tokens).

#### D. 3 Thin `httpx` Model Providers & SDK Provider Routing (`providers/`)
- Model identifier format: `<provider>/<model_name>` (e.g., `ollama/qwen3.5:9b`, `openai/gpt-4o-mini`, `anthropic/claude-3-7-sonnet-latest`).
- If no provider prefix is given, defaults to `ollama/<model>`.
- Custom SDK transports (e.g., internal corporate gateways, custom local runners, or test harnesses) can be injected via `Harness(provider=...)` or registered under a custom `<prefix>/<model>` via `register_provider(prefix, factory)`.
- Declarative providers: `~/.tether/providers.yaml` (override with `TETHER_PROVIDERS`, never read from the workspace) maps a model-id prefix to a `kind` (`openai`, `ollama`, `anthropic` or `command`); `claude-cli/sonnet` uses the entry `claude-cli`. The `command` kind runs `argv` directly (never through a shell) with `{model}`, `{system}` and `{conversation}` placeholders, and reads the reply and usage from JSON paths. Built-in prefixes (`ollama`, `openai`, `anthropic`, `claude`) cannot be shadowed, keys are env var names (never values), and an invalid file raises `ValueError: providers.yaml: ...`. Implementation in `tether/providers/declarative.py`; docs in `docs/reference/providers.md`.
- `providers.yaml` entries may set `params` (request-body parameters for HTTP kinds, overridable per call via `--param`, `Harness(params=)`, MCP `params`, stored in `sandbox_json`, #112) and `rpm` (requests per minute cap for HTTP kinds, sliding window shared across processes via a lock file, #110).
- Environment variables:
  - `OLLAMA_HOST` (default `http://localhost:11434`); `TETHER_OLLAMA_FALLBACK=1` opts in to substituting an installed model (same family first, else the first installed) when the requested one 404s; any provider that substitutes shows it in `model_name` and the session records it (default: fail loudly with the installed list)
  - `OPENAI_API_KEY`, `OPENAI_BASE_URL` (default `https://api.openai.com/v1` — works with OpenRouter, vLLM, Groq, etc.)
  - `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` (default `https://api.anthropic.com`)

---
- **Timeout/retry (#70):** `providers.yaml` `timeout` applies to every kind; HTTP providers retry timeouts/network errors/429/5xx twice (`post_with_retry` in `providers/base.py`) then raise `ProviderError` naming provider, model and timeout; each attempt is also bounded by a total `asyncio.wait_for(timeout)` deadline (#88).
- **Context config (#54):** `max_context_tokens` / `fold_observations_after` resolve as explicit argument (`--context-tokens` / `--fold-after`, MCP `context_tokens` / `fold_after`) > `providers.yaml` entry keys `context_tokens` / `fold_after` > defaults 32768 / auto (K=2, #205); any explicit value = fixed rule (32k keeps `qwen3.5:9b` fully on an 8 GB GPU and passed 7 of 18 wall-capped Polyglot runs vs 2 at 8k, #173).
- **Ollama thinking (#183, #173, AD-29):** `think=false` when under 3072 tokens of `num_ctx` are free; a thinking turn is streamed and cut after 2,048 thinking tokens with no reply, every turn has `num_predict` 5,120; a cut turn (or a half tool call Ollama rejects, HTTP 500) is asked once more with `think=false`, the cut thought handed back as one user message (tokens summed; a second rejection is the resend hint). The turn after a cut is sent with `think=false` (AD-61). A caller's `think`/`num_predict` param wins.

## 4. Development Workflow & Commands

We use **`uv`** for fast, reproducible Python environment and package management.

```bash
# Install dependencies and sync environment
uv sync

# Run unit and token-budget tests
uv run pytest

# Run integration tests (scripted model, also in CI)
uv run pytest integration

# Run linter and formatter
uv run ruff check .
uv run ruff format --check .

# Run static type checking
uv run mypy tether/
```

---

## 5. Engineering & Testing Standards for Agents

1. **Token Budget Assertions in Tests:**
   - Every core feature test must assert that prompt framing and `--help` outputs stay within strict character/token budgets.
   - Base system prompt + `act` tool schema + `done` index line must consume **< 150 tokens total**.
2. **Async-First Design:**
   - All model calls and I/O-bound tool executions must be `async`/`await` native, while seamlessly wrapping synchronous user `@tool` functions.
3. **Graceful Degradation on 9B Hallucinations:**
   - Small models occasionally emit `cmd` with minor quirks (e.g., leading `$`, wrapping backticks, or calling a tool name directly instead of `act`). The multiplexer must normalize trivial syntax quirks deterministically before failing. This includes unescaping literal `\n`/`\t` in one-line `stdin` for `edit write`/`edit replace` and `done` (never `bash`), turning a trailing shell heredoc in `cmd` (`edit write f <<'EOF' ... EOF`) into `stdin` (never for `bash`), rewriting `edit --file p --content c` flags into `edit write p` + stdin (and `edit write p <text>` with no stdin into `edit write p` + `<text>` as typed) `edit write|create|append p --content c` (or `--text`) into `edit write p`/`edit append p` + stdin (#428), and `done --stdin 'x'` into `done` + stdin, unwrapping `bash -c/-lc '<cmd>'` and `sh -c` wrappers, treating a lone `echo done` as `done` (AD-58), keeping `bash` in front of a script (`bash x.sh`, `bash -x x.sh`) so it runs without an exec bit, unwrapping an `act("<cmd>", stdin="...")` call typed as text in `cmd` (also after `bash`) into the command and its `stdin` (#169), moving a `, stdin="..."` tail typed after `edit ...` or `done` (`done, stdin="13"`) into `stdin` (never for `bash`, #317), running an unknown first word through the enabled `bash` tool (never for disabled built-ins; shell keywords such as `for`/`while`/`if` included), running a bash `cd <missing dir> && <cmd>` as `<cmd>` in the workspace with a one-line note (#79), moving a path typed inside the quotes of `sed -n 'a,bp file'` out of them (#270), running `<tool>:<verb>` (`web:fetch u`) as `<tool> <verb>` for an enabled tool, running plain shell file writes/reads as `edit` when `edit` is on and `bash` is off (`echo t > p`, `echo -e`/`-n` flags read, `printf t > p`, `cat > p` + heredoc -> `edit write p`, with `>>` -> `edit append p`; `cat p` -> `edit view p`), registering extra quirk fixers with `register_normalizer`, mapping a native tool call named other than `act` (also written as plain-text JSON `{"name": ..., "arguments": {...}}`) to `<name> --k 'v'` so the JIT usage answers it, inferring the `edit` verb (`edit <path>` -> view/replace/write), running a quoted goal after `agent` with no verb as `agent spawn` and accepting `apply_patch` (`*** Begin Patch` or unified-diff patches, also when a diff arrives as `edit <path>` stdin) as an `edit` verb.
4. **Golden traces:** behaviour the model sees (framing, folding, nudges, tool output) is locked by `tests/golden/*.snap.json`. A PR that changes it runs `UPDATE_GOLDEN=1 pytest tests/test_golden.py` and the snapshot diff is part of the review; unrelated traces must not change. See `CONTRIBUTING.md`.
5. **Four test layers; read [`tests/README.md`](tests/README.md) at every checkpoint** (planning a card, before opening a PR, before merging, after cutting a release). In short:
   - **Unit** (`tests/`, CI): fakes only, 100% line coverage of `tether/`, token budgets and golden traces.
   - **Integration** (`integration/`, CI): the real CLI with the proxy playing the model (`chaos.script(...)`) and injected faults; every feature, flow and deterministic path has a scenario with strict asserts ([deterministic paths](docs/architecture/deterministic-paths.md)). A feature without one is not done.
   - **E2E** (`e2e/`, local, `TETHER_E2E=1 uv run pytest e2e`): a real model runs short tasks to check the deterministic harness stays malleable when the model is inconsistent; assert on outcomes and on what tether did, not on exact model text (`soft(...)` for model-dependent expectations). **Run before merging any PR, result in the PR body; every failure is fixed or explained (a too-strict path in the harness, or a scenario that asserts on the model), never retried until green.**
   - **Benchmarks** (`bench/`, after each release is cut, overnight, while the next version is developed): Polyglot-Python and the coding ladder on `ollama/qwen3.5:9b`, Claude Haiku and Nemotron, 3 runs each, the mean per version in the release table; qwen runs one at a time on the GPU while the hosted models run beside it.
6. **Documentation Integrity:**
   - Keep `README.md` and `AGENTS.md` synchronized whenever architectural interfaces or built-in tool signatures change.
   - **Always update documentation in the same PR** when introducing a new feature, changing an existing behavior, or altering a CLI/SDK interface. This covers `README.md`, `AGENTS.md`, the MkDocs pages under `docs/` (including `docs/reference/*` for new modules), and a `docs/release-notes.md` entry. A change without matching docs is incomplete.
   - **Two audiences, two jobs.** Every doc change is judged against the one it serves:
     - **Docs site (`docs/`, mkdocs on GitHub Pages)** is for people who *use* tether as a tool and for agents that integrate it. It explains how tether works and how to get a job done, in plain language, with a story and a real, re-runnable example per guide (command + real output). It does **not** carry our bug history ("fixed in vX"), half-finished work, internal experiments or stale benchmarks; a known problem is a link to its GitHub issue (label `known-issue`). The site has fixed sections, each with one job: **Start here** (install, first call, three short real examples), **Guides** (basic and advanced, one feature or cluster per page, with why when a feature differs from usual harness behaviour), **Concepts** (one page per problem with a paper or a measured result behind it: problem, research, what tether does, what we got), **Architecture** (overview, the decisions register, build and test habits, models tested with the ladder scores; for contributors), **Benchmarks** (one page per benchmark with the score per version, what we learned and comparisons), **Reference** (exact, generated or hand-written facts) and **Help** (troubleshooting with issue links, glossary, release notes). Releasing steps stay in `CONTRIBUTING.md`. Each page opens with who it is for and what you can do after reading it. One canonical page per topic (e.g. providers); everything else links to it, nothing is copied.
     - **`README.md`** is for people evaluating tether, building their own harness on it, or contributing: why tether is interesting (the **current** benchmark, regenerated each release by `bench/report.py`), the architecture and *why this and not the alternative*, a short install + first run, and how to contribute. It points to the docs site for everything else and stays short (target ~150 lines).
   - The step plan is tracked in epic #150; a docs PR names the step it completes.

## Dev team specifics
- Stack: Python 3.12+, package `tether/`, tests in `tests/`, docs in `docs/` (MkDocs); `uv`, ruff, mypy
- Checks: lint `uv run ruff check . && uv run ruff format --check .`; types `uv run mypy tether/`; unit `uv run pytest --cov=tether --cov-report=term-missing --cov-fail-under=100` and integration `uv run pytest integration` (both in CI); **e2e `TETHER_E2E=1 uv run pytest e2e` run locally before every merge, result in the PR, failures mitigated**; benchmarks after a release. Rules and checkpoints: `tests/README.md`
- Integration / E2E / QA: `integration/` scenarios (real CLI + scripted model via the fault-injecting proxy, CI) and `e2e/` scenarios (real model, local only); shared resource: the `tether-ollama` container (port 11435)
- Branches/commits/PRs: Conventional Commits (`feat(scope): ... (#N)`, `release: vX.Y.Z ...`); PR per task, squash-merged to `main`; docs updated in the same PR (see section 5.4)
- Delivery: PR per task
- Hard stops (ask first): force push / history rewrite; cutting a release needs the PO's explicit yes each time
- Design docs: `AGENTS.md` sections 1-3, `docs/architecture/decisions.md`, `docs/reference/*`
- Orchestration: **`/gru` runs this repo** (Team Leader + router). Strong model plans, writes the failing acceptance tests first, reviews and decides; tether does the typing as the minion at Tier 0 on the strongest free model (`nvidia/nvidia/nemotron-3-ultra-550b-a55b`, fallback `nvidia/z-ai/glm-5.3`), escalating one tier only on evidence. Tiers, context sizes and sensitive paths: `.claude/gru.json`. tether's own failures while doing a card are logged as friction and filed as issues (with the PO's OK).
- Improvement loop: **every PR leaves tether a little better**, measured, not asserted: a behaviour change ships with a bench or e2e delta (Polyglot-Python on `ollama/qwen3.5:9b`, `bench/`) in the PR body as a `north star:` line (see North Star: the accepted number is a floor), reported honestly even when it is flat. After a merge, gru re-reads the next planned milestone and the other open bug issues and picks the one that clearly improves tether most (evidence from bench failure breakdowns and `tether stats` friction beats guesses); features and docs wait behind bugs that cost steps or pass rate.
- gru store: `.claude/gru/` (local, git-ignored, never committed). Durable decisions and open questions from orchestration go to `docs/architecture/decisions.md`, not to logs.
