# Context and SQLite Store

*For: people who need the exact rules for what the model sees and how a session is stored. After this page you know the folding thresholds, the restart rules and every table in `.tether/tether.db`.*

This is the reference for the state plane: what `ContextAssembler` shows the model at each step, and what `SQLiteStore` keeps. For the reasoning, and the results that led to these thresholds, read [Context and folding](../concepts/context-and-folding.md) and [The repair loop](../concepts/repair-loop.md); for a gentler tour of the database see [Find your way around](../guides/basic/find-your-way-around.md).

## `tether.context`

::: tether.context
    options:
      show_root_heading: false
      members_order: source

## `tether.store`

::: tether.store
    options:
      show_root_heading: false
      members_order: source

## Structured history replay

When the provider sets `structured_history = True` (Ollama, OpenAI-compatible, Anthropic), `ContextAssembler(structured=True)` replays each past action as an assistant `tool_calls` message (`act` with `cmd` and a bounded `stdin`) followed by a `tool` message holding the (folded) observation, instead of `act('...')` text and `Observation:` user text that small models imitated into real arguments ([#38](https://github.com/igormcsouza/tether/issues/38)). `stdin` is replayed as a real prefix (400 chars, then `…`), never a `<N chars>` placeholder that could be copied literally. A bash heredoc that writes a file whole (`cat > p << 'EOF'`, `cat <<EOF > p`, `tee p <<EOF`; not `>>`) keeps its full body only while it is the latest whole write of `p` (`edit write p` counts); an earlier one is replayed with the first 400 chars of its body, `…` and its terminator (AD-63). `max_context_tokens` is a hard target: the assembler first folds live observations oldest-first (the newest stays), then drops the oldest call+result groups, then shrinks the newest observation, and scales the target by the `real/estimated` prompt-token ratio the provider reports (1.0 to 1.5). If goal, system prompt and the latest step alone do not fit, it prints one stderr warning (#81). A call and its result are one unit when trimming; an action with no result yet, and tool turns with no preceding action (pipeline digests), fall back to the textual form. The system prompt and tools array are unchanged (Rule 1).

## Observation folding and small models

Raw tool outputs stay in the prompt while there is room. While the history fits in half of `max_context_tokens` (the target) nothing is folded by age. Above it, by default (auto mode, [#205](https://github.com/igormcsouza/tether/issues/205)) outputs older than $K=2$ turns fold into a one-line tombstone (see [Built-in Tools](../guides/basic/built-in-tools.md#mem-pinned-scratchpad-bm25-observation-recall)) oldest-first, only until the history is back under the target, so crossing it by a little folds a little. Each unedited re-read of the same path and range lengthens $K$ by one for the session, up to 8 (`AUTO_FOLD_MAX_K`). An explicit `--fold-after N` (or `fold_after` in providers.yaml or MCP) keeps the fixed rule: above the target every output older than $N$ turns folds. The rule is deterministic: no model call and no static prompt tokens. For small models this has consequences ([#27](https://github.com/igormcsouza/tether/issues/27)), seen in the [course-builder example](https://github.com/igormcsouza/tether/tree/main/examples/course):

- **Fix (#69).** Folding exception: the latest read of each of the last 8 files (`edit view <p>`, `bash cat/head/tail/sed -n <p>`; paths normalized against the workspace) is not folded until `<p>` is edited (`edit write|replace`, or any other bash command naming it: `sed -i`, `tee`, redirects, `python -c`) or re-read. The head+tail elision still applies (an observation may use up to a third of `max_context_tokens`, at least 2,400 chars), and the hard context budget remains #81. The `mem recall` hint is shown only when `mem` is enabled (else "re-run the command"). (`ContextAssembler(mem_enabled=..., workspace_root=...)`, `MAX_LIVE_READS`).
- **Re-viewing files loops, then invents data.** The model runs `edit view`, the output folds (two turns later once the context is more than half full), it views again, and eventually writes from memory.
- **What worked: one compact joined view, used right before the write, that ends with the exact next call.** The `course-source <module>` tool returns a module's plan and chosen videos in one output and finishes with `NOW WRITE THIS MODULE: act("edit write part-N.md", ...)`, so the data is still in the prompt when the write happens.
- **Write long outputs in small pieces.** One big write dropped a whole section. The writer skill writes one `part-N.md` per module with `edit write`, then a `course-build` tool concatenates them into `course.md`.

## Restart after repeated failures, then hand back

For a model that is stuck, the history itself is the problem: the failed commands and their output pull it toward the same step again. Stuck means either of two things: the same check command has failed 3 times with an edit between each run, or the stall guard ended its warnings (repeated command, a cycle of commands, or one file re-read over shifting ranges) and the one `[WRAP UP]` turn did not help. Either way the harness adds one `restart` turn and continues from that turn alone. The message holds the files as they are now (up to 3, capped), the last failing output (trimmed) and short counts of what was tried. Failed commands are not replayed, so the model sees a state to fix rather than a transcript to copy. A session restarts at most twice. If it is stuck again after the second restart, the harness stops spending steps and hands the task back: the session ends `WAITING_INPUT` (exit code `2`) with the same summary, headed `[STUCK ...]`, as its result. The caller, a person or a parent agent, can refine the request and `send` it back. Everything before the restart turn stays in SQLite, and the restart costs no static prompt tokens and no extra model call.

Sources: Gumaan, *Feedback That Backfires* ([arXiv:2608.23651](https://arxiv.org/abs/2608.23651)), Kim et al., *Scaling Test-Time Compute for Agentic Coding* ([arXiv:2604.16529](https://arxiv.org/abs/2604.16529)) and Yang, *Why Retrying Fails* ([arXiv:2605.08563](https://arxiv.org/abs/2605.08563)).

Example of the message (trimmed):

```text
[RESTART at step 14. Earlier steps are not shown; the files are as you left them.]

Your files now:
calc.py:
def add(a, b):
    return a - b

Last result of `pytest -q`:
FAILED test_calc.py::test_add - assert -1 == 5

What was tried so far:
- calc.py changed 3 times
- `pytest -q` run 3 times with a failing result each time
Re-read the failing output above before you change anything.
```

The hand-back has the same body under the header `[STUCK at step 31 after 2 restarts. Handing back to you.]`, and ends with "The work is not progressing. Refine the request or give guidance, then send it again."

When the restart comes from a failing check, the files the model changed go back to the best version so far (the run that failed fewest tests while passing most), or to how they were when the session started when there is none (files it created stay). The message lists the tests that kept failing instead of the failed output, and asks for a different approach. A run that passes all but at most 3 tests (and more tests pass than fail) is a near pass and is kept: when 3 later runs do not beat it, its files are put back in place with one line, and there is no restart, so the history stays:

```text
[RESTORED] Your last 3 changes did not beat your best version, so its files are back. It failed only: test_meteredfile_iteration. Fix those from there.
```

After the first test run, edits are followed by an automatic test run (`[auto-test]`), and those runs count toward the 3 like the model's own. See "The Repair Loop Around Tests" in [Architecture](../architecture/decisions.md).
