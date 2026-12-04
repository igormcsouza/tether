"""Control Plane: Tether Harness, bounded agent loop, live SQLite inbox, and headless spawner."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import re
import subprocess
import sys
import time
import traceback
import uuid
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from tether.context import (
    ACT_TOOL_SCHEMA,
    DEFAULT_CONTEXT_TOKENS,
    MAX_RESTARTS,
    RESTART_AFTER_FAILS,
    WRONG_GATE_ASK,
    ContextAssembler,
    after_restart,
    describe_attempts,
    estimate_messages_tokens,
    live_read_obs,
    modified_files,
    parse_fold_rules,
    restart_message,
)
from tether.decorator import ToolSpec, build_tool_spec
from tether.gates import precheck as gates_precheck
from tether.monitor import (
    MONITOR_MAX_CALLS,
    MONITOR_MAX_TIMEOUTS,
    Verdict,
    build_digest,
    judge,
)
from tether.multiplexer import Multiplexer, normalize_cmd, split_cli
from tether.pipeline import Pipeline, load_pipeline, parse_pipeline_yaml, render_stage_goal
from tether.providers import ModelProvider, resolve_provider
from tether.providers.base import ModelResponse, ProviderError, answer_only_kwargs
from tether.providers.declarative import load_declared
from tether.repair import (
    RepairLoop,
    tests_green,
)
from tether.sandbox import (
    ApprovalNeeded,
    SandboxPolicy,
    SandboxUnavailableError,
    SandboxViolationError,
    add_to_allow_file,
    load_allow_file,
)
from tether.schema import validate_output
from tether.skills import Skill, SkillLoader, make_skill_tool
from tether.store import (
    TELL_EXPLORE,
    TELL_GREEN,
    TELL_WRAPUP,
    SessionRecord,
    SQLiteStore,
    is_done_call,
    sandbox_rule,
    worker_log_path,
)
from tether.tools import (
    ALL_BUILTIN_TOOLS,
    make_agent_tool,
    make_bash_tool,
    make_done_tool,
    make_edit_tool,
    make_mem_tool,
    make_web_tool,
)
from tether.trace import runtime_trace, smallest_failing
from tether.unchanged import (
    ASKS_DELETE_RE,
    broken_by_command,
    restored_note,
    revert_notes,
    unchanged_note,
)
from tether.workspace import Changes, Tracker
from tether.worktree import commit_all, create_worktree, repo_root, run_setup


def _gate_timeout(sandbox: SandboxPolicy) -> float:
    """Return the timeout (seconds) to use for verification gates.

    If env TETHER_GATE_TIMEOUT parses as a positive float, return it.
    Otherwise return max(sandbox.timeout_seconds, 300.0).
    """
    env_val = os.getenv("TETHER_GATE_TIMEOUT")
    if env_val is not None:
        try:
            val = float(env_val)
            if val > 0:
                return val
        except ValueError:
            pass
    return max(sandbox.timeout_seconds, 300.0)


NO_COUNT = 1 << 30  # AD-59: the failing count of a red test run that reported none


def detect_cycle(history: list[tuple[str, str | None]], window: int = 8) -> list[str] | None:
    """Repeated n-gram at the tail of the last `window` actions, else None.

    A 2-gram must repeat 3 times, a 3-gram or 4-gram 2 times, so a legitimate
    `test / view / test / view` pair is not flagged. Identical-command runs are
    `loop_stall`'s job, so they are not a cycle here.
    """
    recent = history[-window:]
    for n, reps in ((2, 3), (3, 2), (4, 2)):
        tail = recent[-n:]
        if len(recent) >= n * reps and recent[-n * reps :] == tail * reps and len(set(tail)) > 1:
            return [cmd for cmd, _ in tail]
    return None


# Stall guard: warn after N reads of one file with varying ranges, abort after M warnings
# A provider call that fails after its own retries is tried once more at turn level (0 prompt
# tokens) after TETHER_OUTAGE_BACKOFF (default 10) seconds; a second failure in a row ends the
# session (#147: a hung endpoint cost up to 12 timeouts before).
OUTAGE_RETRIES = 1
RANGE_STALL_READS = 7  # after the 6-step quiet [NUDGE], which gets the first word
STALL_ABORT = 4
# A plain-text reply this long may be the answer: it is kept and the model told it was not
# delivered (#173); a stuck hand-back carries the last one, bounded
PROSE_ANSWER_CHARS = 80
KEPT_REPLY_CHARS = 2000
# The model call left once the steps run out (H1): its `done` or plain-text reply is the answer.
# Plain imperative wording: qwen3.5:9b answered it at once, "Reply now ... Plain text is fine" got
# another command from both qwen3.5:9b and nemotron
FINAL_ANSWER_PROMPT = (
    "[FINAL ANSWER] Stop: no steps are left and no command will run. Write your final answer "
    "now as plain text, from what you already found or did, and say what is left."
)
FINAL_ANSWER_RETRY = "Not run: no steps are left. Write your final answer now as plain text."
FINAL_NOT_RUN = "Not run: no steps are left."


def _answer_of(resp: ModelResponse) -> str:
    """The answer in a final-answer reply (H1): `done` stdin or the text after `done`, else the
    plain text of a reply without a command. Any other command is not an answer."""
    action = resp.action
    if action is None:
        return (resp.content or "").strip()
    cmd = action.cmd.strip()
    if cmd == "done" or cmd.startswith("done "):
        return (action.stdin or cmd[4:]).strip().strip("'").strip()
    return ""


def _with_answer(answer: str, text: str) -> str:
    """The answer leads the stuck summary, then a blank line (H1)."""

    return f"{answer[:KEPT_REPLY_CHARS]}\n\n{text}"


_READERS = {"cat", "head", "tail", "grep", "rg", "sed", "wc", "awk", "gawk", "mawk"}


def read_target(cmd: str) -> str | None:
    """File a read-only command inspects (`edit view p`, `sed -n 1,9p p`, `cat p`), else None."""
    argv = cmd.split()
    argv = argv[1:] if argv[:1] == ["bash"] else argv
    if argv[:2] == ["edit", "view"] and len(argv) > 2:
        return argv[2]
    if argv[:1] and argv[0] in _READERS and is_quiet(cmd):
        paths = [a for a in argv[1:] if not a.startswith("-") and ("." in a or "/" in a)]
        return paths[-1] if paths else None
    return None


# Exploration nudge (#127): same hint when nothing was changed yet, first at 12 quiet steps,
# then every 8 more while the model keeps only reading.
EXPLORE_NUDGE_STEPS = 12
EXPLORE_NUDGE_EVERY = 8
_QUIET = {"cat", "head", "tail", "grep", "rg", "ls", "find", "wc", "pytest", "ruff", "mypy"}


_WRITES = re.compile(
    r"(?:^|[^<>&\d\s])\s*>{1,2}(?![=\d])\s*[^&\s]|\d>{1,2}\s*[^&\s]|\b(?:open|write|write_text|write_bytes|"
    r"unlink|remove|rmtree|rename|replace|system|Popen|touch|mkdir|sed\s+-i|tee)\b"
)
_AWK = ("awk", "gawk", "mawk")
# awk is read-only unless it prints to a file, pipes to a shell or edits in place; `NR>=5` is a test
_AWK_WRITES = re.compile(
    r"\bprintf?\b[^;}|]*>|\bsystem\s*\(|\|\s*[\"']?\s*(?:sh|bash|tee)\b|inplace"
)
_PY = ("python", "python3")
_PY_TESTS = (["-m", "unittest"], ["-m", "pytest"], ["-m", "doctest"])


_NOISE = re.compile(r"&>\s*/dev/null|\d?>>?\s*/dev/null|\d>&\d")
_STATEMENT = re.compile(r"""(?:"[^"]*"|'[^']*'|[^;&|\n"'])+""")
_BLOCK_OPEN = re.compile(r"^(?:(?:do|then|else|elif|if|while|until)\b\s*)+")
_BLOCK_END = ("done", "fi", "esac")
_QUIET_ONLY = _QUIET | {"echo", "pwd", "which", "cd", "true", "stat", "diff", "sort", "tree"}
# Built-in tool verbs that only look things up
_LOOKUPS = [
    ["web", "search"],
    ["web", "fetch"],
    ["mem", "search"],
    ["mem", "recall"],
    *(["agent", v] for v in ("status", "wait", "read", "query")),
]


def _is_test_file(rel: str) -> bool:
    """A test file: editing it is the model writing a check, not changing the code under test."""
    parts = rel.split(os.sep)
    name = parts[-1]
    return (
        name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
        or "tests" in parts[:-1]
    )


# AD-50: a bare `echo` (no redirect, pipe, substitution or second statement) only talks back
_ECHO_META = re.compile(r"[><|;&$`()<]")
ECHO_NUDGE = (
    "\n[NUDGE] `echo` only prints back to you; no one else reads it. If the task is done, call "
    '`act("done", stdin="<your answer>")`.'
)


def is_bare_echo(cmd: str) -> bool:
    s = cmd.strip()
    return s.split()[:1] == ["echo"] and "\n" not in s and not _ECHO_META.search(s)


def is_quiet(cmd: str) -> bool:
    """True if every statement of `cmd` is read-only or a verification (`for f in x; do cat`)."""
    stmts = []
    for stmt in _STATEMENT.findall(_NOISE.sub("", cmd)):
        stmt = _BLOCK_OPEN.sub("", stmt.strip().removeprefix("bash "))
        if stmt and stmt not in _BLOCK_END and not stmt.startswith("for "):
            stmts.append(stmt)
    return bool(stmts) and all(_quiet_statement(s) for s in stmts)


def _quiet_statement(cmd: str) -> bool:
    argv = cmd.split()
    if argv[0] in _AWK:
        return not _AWK_WRITES.search(cmd)
    if _WRITES.search(cmd):
        return False
    if argv[0] in _PY and (
        argv[1:2] == ["-c"]
        or argv[1:2] == ["-m"]
        and argv[2:3] in (["unittest"], ["pytest"], ["doctest"])
    ):
        return True
    if argv[0] in _QUIET_ONLY:
        return True
    if argv[:2] == ["edit", "view"] or argv[:2] in _LOOKUPS:
        return True
    if argv[0] == "git" and argv[1:2] in (["diff"], ["log"], ["status"], ["show"]):
        return True
    if argv[0] == "sed" and "-n" in argv:
        return True
    return False


def spawn_detached_worker(db_path: Path, session_id: str) -> int:
    """Spawn a detached OS background worker (`python -P -m tether.cli _worker <session_id>`).
    # -P: cwd must never shadow the installed tether (#273)
    """
    env = dict(os.environ)
    env["TETHER_DB"] = str(db_path)
    pp = env.get("PYTHONPATH", "")
    if pp:
        parts = pp.split(os.pathsep)
        kept = [p for p in parts if os.path.isabs(p)]
        if kept:
            env["PYTHONPATH"] = os.pathsep.join(kept)
        else:
            env.pop("PYTHONPATH", None)
    elif "PYTHONPATH" in env:
        env.pop("PYTHONPATH", None)
    log = worker_log_path(db_path, session_id)
    log.parent.mkdir(parents=True, exist_ok=True)
    # Keep the worker's output: a worker that dies before RUNNING leaves its cause here (#271)
    with log.open("ab") as out:
        proc = subprocess.Popen(
            [sys.executable, "-P", "-m", "tether.cli", "_worker", session_id, "--db", str(db_path)],
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=env,
        )
    return proc.pid


def quiet_nudge(changed: bool, quiet_run: int, can_edit: bool) -> tuple[str | None, str]:
    """(notice id, text) after quiet steps before any change: make the edit or answer (#127),
    repeated every few more quiet steps; else (None, ""). After a change there is none: the
    "call done" one was followed 2 of 23 times (AD-20)."""
    if (
        not changed
        and quiet_run >= EXPLORE_NUDGE_STEPS
        and (quiet_run - EXPLORE_NUDGE_STEPS) % EXPLORE_NUDGE_EVERY == 0
    ):
        if can_edit:
            return TELL_EXPLORE, (
                f"\n[NUDGE] No file changes in {quiet_run} steps. Make your edit now, "
                "or call `done` with what you found."
            )
        return TELL_EXPLORE, (
            f"\n[NUDGE] {quiet_run} lookups and no answer yet. Call `done` with "
            "what you found, or do one more lookup."
        )
    return None, ""


def undo_damage(
    cmd: str,
    delta: Changes,
    tracker: Tracker,
    root: Path,
    originals: dict[str, bytes],
    created_here: set[str],
    goal: str,
) -> tuple[str, bool]:
    """Put back what a command broke or lost; returns (notes, whether a file was reverted).

    F5: a `.py` file it left unparsable gets its old bytes, first, so the auto-test and the
    notes see the file as it was. AD-51 (#350): files that were here before the session and
    that it deleted come back, unless the goal asks to delete, move or clean things up. The
    write-backs are the harness's, not the model's: the tracker does not count them."""
    prior = {rel: old for rel in delta.modified if (old := tracker.old(rel)) is not None}
    broken = broken_by_command(cmd, prior, root)
    for rel, old, _ in broken:
        (root / rel).write_bytes(old)
    tracker.refresh([rel for rel, _, _ in broken])
    out = revert_notes(broken)
    lost = [r for r in delta.deleted if r in originals and r not in created_here]
    if lost and not ASKS_DELETE_RE.search(goal):
        for rel in lost:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(originals[rel])
        tracker.refresh(lost)
        out += restored_note(lost)
    return out, bool(broken)


STALL_QUOTE = 80  # chars of a command a stall note quotes


def _quote(cmd: str) -> str:
    """A command's first line, at most STALL_QUOTE chars, `…` when cut."""
    whole = cmd.strip()
    line = whole.split("\n", 1)[0]
    cut = len(line) > STALL_QUOTE or "\n" in whole
    return line[:STALL_QUOTE] + ("…" if cut else "")


@dataclass
class StallGuard:
    """Stalls (AD-21): an identical repeat, a 2- to 4-command cycle, `range_reads` reads of one
    file in a row, a bare `echo` (AD-50). `check` classifies a command; `message` is the note a
    stall gets instead of running it; `ran` records a command that ran."""

    range_reads: int
    last_sig: tuple[str, str | None] | None = None
    history: list[tuple[str, str | None]] = field(default_factory=list)
    read_file: str | None = None
    read_run: int = 0
    stalls: int = 0  # warnings since the last change
    read_counts: Counter[str] = field(default_factory=Counter)

    def forget_actions(self) -> None:
        """New input (an inbox message, a restart): earlier commands are not repeats."""
        self.last_sig = None
        self.history.clear()

    def start_over(self) -> None:
        self.forget_actions()
        self.read_counts.clear()
        self.read_file, self.read_run, self.stalls = None, 0, 0

    def check(self, cmd: str, stdin: str | None) -> tuple[str | None, list[str] | None, str | None]:
        """(kind, cycle, read target): kind is loop, cycle, range, echo or None."""
        sig = (cmd.strip(), stdin)
        loop = sig == self.last_sig and not is_done_call(cmd)
        cycle = None if loop or is_done_call(cmd) else detect_cycle([*self.history, sig])
        target = read_target(cmd) if not (loop or cycle) else None
        if target is None or target != self.read_file:
            self.read_file, self.read_run = target, 0
        self.read_run += 1 if target else 0
        self.read_counts.update([target] if target else [])
        if loop:
            return "loop", None, target
        if cycle:
            return "cycle", cycle, target
        if target and self.read_run >= self.range_reads:
            return "range", None, target
        return ("echo" if is_bare_echo(cmd) else None), None, target

    def parts(
        self,
        kind: str,
        cmd: str,
        cycle: list[str] | None,
        target: str | None,
        wrote: dict[str, None],
    ) -> tuple[str, str]:
        """(fact, advice) of the one-line note a skipped stall gets (loop, cycle, range): the note
        is `fact advice`, and the monitor (#412) may replace the advice only. A command is quoted
        by its first line, at most STALL_QUOTE chars (a repeated heredoc is the whole file)."""
        if kind == "range":
            self.read_run = max(0, self.range_reads - 2)  # repeat offenders: warn every 2nd
            return (
                f"[LOOP] {self.range_reads} reads of `{target}` in a row and no edit.",
                "Make the edit or call `done`.",
            )
        if kind == "cycle":
            self.history.clear()
            steps = " -> ".join(f"`{_quote(c)}`" for c in cycle or [])
            return (
                f"[LOOP] You keep repeating {steps} and nothing changes.",
                "Try another approach or call `done`.",
            )
        if wrote:
            # collect task: "write the file the task asked for" after it was written sent
            # qwen3.5:9b back to re-read it (0 of 6 replays called `done`, 3 of 6 with the
            # files named)
            written = ", ".join(list(wrote)[-3:])
            return (
                f"[LOOP] `{_quote(cmd)}` ran again with the same output; you already wrote "
                f"{written}.",
                "If that is the task, call `done`; else change the file.",
            )
        return (
            f"[LOOP] `{_quote(cmd)}` ran again with the same input; its output is above.",
            "Use it: make the edit or call `done`.",
        )

    def ran(self, cmd: str, stdin: str | None) -> None:
        self.last_sig = (cmd.strip(), stdin)
        self.history.append(self.last_sig)


class PipelineResumeError(ValueError):
    """A pipeline session cannot be resumed; the CLI reports it as a usage error."""


_STAGE_TURN_RE = re.compile(r"^stage (.+) \(([^()]+)\)$")


def _tokens_used(rec: SessionRecord) -> int:
    return rec.total_prompt_tokens + rec.total_completion_tokens


def _token_budget_text(used: int, budget: int, steps: int) -> str:
    return f"[TOKEN BUDGET] used {used} of {budget} tokens after {steps} steps"


class Harness:
    """General-purpose LLM-Native Micro-Harness.

    `output_schema` (JSON Schema subset) is a deterministic pre-`done` gate: the deliverable
    must be JSON matching it. `tether.api.failure_info` classifies FAILED results by the
    prefixes "Verification gate", "Stopped" and "Worker error".
    """

    def __init__(
        self,
        *,
        model: str | None = None,
        tools: list[str | ToolSpec | Callable[..., Any]] | str | None = None,
        skill: str | Skill | None = None,
        verify: list[str] | str | None = None,
        max_verify_failures: int = 3,
        sandbox: SandboxPolicy | None = None,
        db_path: str | Path | None = None,
        max_steps: int | None = None,
        max_tokens: int | None = None,
        max_context_tokens: int | None = None,
        fold_observations_after: int | None = None,
        fold_rules: list[dict[str, Any]] | None = None,
        provider: ModelProvider | None = None,
        skill_search_dirs: list[str | Path] | None = None,
        worker_spawner: Callable[[str], int | None] | None = None,
        output_schema: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        worktree: bool = False,
        worktree_from: str | None = None,
        setup: str | None = None,
        allow_unsandboxed: bool = False,
        monitor: str | None = None,
        monitor_provider: ModelProvider | None = None,
    ) -> None:
        if max_steps is not None and max_steps < 1:
            raise ValueError(f"--max-steps must be a positive integer (got {max_steps}).")
        if max_tokens is not None and max_tokens <= 0:
            raise ValueError(f"--max-tokens must be a positive integer (got {max_tokens}).")
        if fold_observations_after is not None and fold_observations_after < 1:
            raise ValueError(
                f"--fold-after must be a positive integer (got {fold_observations_after})."
            )
        self.model = model or os.environ.get("TETHER_MODEL") or "ollama/qwen3.5:9b"
        self.store = SQLiteStore(db_path=db_path)
        self.sandbox = sandbox or SandboxPolicy()
        # .tether/allow.json entries join the caller's list once, before any model call.
        self.sandbox = self.sandbox.with_allow_file()
        if allow_unsandboxed:  # never mutate the caller's policy object
            self.sandbox = dataclasses.replace(self.sandbox, allow_unsandboxed=True)
        self.worktree = worktree
        self.worktree_from = worktree_from
        self.setup = setup
        self.max_tokens = max_tokens
        self.max_verify_failures = max_verify_failures
        self._provider = provider
        self._monitor_provider = monitor_provider  # test seam, like `provider`
        self.skill_loader = SkillLoader(search_dirs=skill_search_dirs)
        self._worker_spawner = worker_spawner
        self.output_schema = output_schema

        self._custom_tools: dict[str, ToolSpec] = {}
        self._enabled_tool_names: list[str] = []
        self._verify_commands: list[str] = []

        if isinstance(skill, Skill):
            self._skill: Skill | None = skill
            self.skill_name: str | None = skill.name
        elif isinstance(skill, str) and skill.strip():
            self.skill_name = skill.strip()
            self._skill = self.skill_loader.load(self.skill_name)
        else:
            self._skill = None
            self.skill_name = None

        if self._skill:
            if model is None and self._skill.model:
                self.model = self._skill.model
            for ct in self._skill.custom_tools:
                self._custom_tools[ct.name] = ct
            for vcmd in self._skill.verify:
                if vcmd not in self._verify_commands:
                    self._verify_commands.append(vcmd)

        # Precedence for the run's posture (#172): explicit argument > skill > providers.yaml >
        # default. The skill and providers.yaml entry are resolved after self.model is final.
        skill_obj = self._skill
        declared: dict[str, Any] = {}
        try:
            declared = load_declared().get(self.model.split("/")[0], {})
        except ValueError:
            declared = {}
        skill_steps = skill_obj.max_steps if skill_obj else None
        skill_ctx = skill_obj.context_tokens if skill_obj else None
        skill_fold = skill_obj.fold_after if skill_obj else None
        # #412: opt-in model judging detector firings; None = off
        self.monitor = (
            monitor if monitor is not None else (skill_obj.monitor if skill_obj else None)
        )
        self.max_steps = max_steps if max_steps is not None else (skill_steps or 15)
        ctx = max_context_tokens or skill_ctx or declared.get("context_tokens")
        self.max_context_tokens: int = int(ctx or DEFAULT_CONTEXT_TOKENS)
        # No explicit K (flag, skill, providers.yaml or MCP): fold only as far as the window
        # needs (#205).
        explicit_fold = fold_observations_after
        if explicit_fold is None:
            explicit_fold = skill_fold
        if explicit_fold is None:
            explicit_fold = declared.get("fold_after")
        self.auto_fold = explicit_fold is None
        self.fold_observations_after: int = int(explicit_fold) if explicit_fold is not None else 2
        if self.fold_observations_after < 1:
            raise ValueError(
                f"--fold-after must be a positive integer (got {self.fold_observations_after})."
            )
        self.params: dict[str, Any] = {
            **(skill_obj.params if skill_obj else {}),
            **(params or {}),
        }
        # Explicit > skill > providers.yaml `fold_rules` > none (#385); stored per session when set.
        skill_rules = skill_obj.fold_rules if skill_obj else []
        rules_raw = (
            fold_rules if fold_rules is not None else (skill_rules or declared.get("fold_rules"))
        )
        parse_fold_rules(rules_raw)  # ValueError names the bad key or value
        self.fold_rules: list[dict[str, Any]] = [dict(r) for r in rules_raw or []]

        if verify is not None:
            raw_verify = [verify] if isinstance(verify, str) else list(verify)
            for v in raw_verify:
                v_clean = v.strip()
                if v_clean and v_clean not in self._verify_commands:
                    self._verify_commands.append(v_clean)

        for sv in self.sandbox.verify_commands:
            if sv not in self._verify_commands:
                self._verify_commands.append(sv)
        self.sandbox.verify_commands = list(self._verify_commands)

        self._configure_initial_tools(tools)

    def _configure_initial_tools(
        self, tools: list[str | ToolSpec | Callable[..., Any]] | str | None
    ) -> None:
        raw_items: list[str | ToolSpec | Callable[..., Any]] = []
        if tools is None:
            if self._skill and self._skill.tools:
                raw_items.extend(self._skill.tools)
        elif isinstance(tools, str):
            for part in tools.split(","):
                if part.strip():
                    raw_items.append(part.strip())
        else:
            raw_items.extend(tools)

        for item in raw_items:
            if isinstance(item, str):
                name = item.strip()
                if name == "all":
                    for b in ALL_BUILTIN_TOOLS:
                        if b not in self._enabled_tool_names:
                            self._enabled_tool_names.append(b)
                elif name and name != "done" and name not in self._enabled_tool_names:
                    self._enabled_tool_names.append(name)
            else:
                self.register(item)

        unknown = [
            n
            for n in self._enabled_tool_names
            if n not in ALL_BUILTIN_TOOLS and n not in self._custom_tools
        ]
        if unknown:
            self.store.close()
            raise ValueError(
                f"Unknown tool(s): {', '.join(unknown)}. "
                f"Valid: {', '.join(ALL_BUILTIN_TOOLS)}, or a registered custom/skill tool."
            )

    def register(self, fn_or_spec: ToolSpec | Callable[..., Any]) -> ToolSpec:
        """Register a custom Python function or ToolSpec with this Harness."""
        if isinstance(fn_or_spec, ToolSpec):
            spec = fn_or_spec
        elif hasattr(fn_or_spec, "__tether_tool__"):
            spec = fn_or_spec.__tether_tool__
        else:
            spec = build_tool_spec(fn_or_spec)
        self._custom_tools[spec.name] = spec
        if spec.name not in self._enabled_tool_names:
            self._enabled_tool_names.append(spec.name)
        return spec

    def _spawner_for_store(self) -> Callable[[str], int | None]:
        if self._worker_spawner is not None:
            return self._worker_spawner

        def _default_spawn(session_id: str) -> int | None:
            pid = spawn_detached_worker(self.store.db_path, session_id)
            self.store.update_session(session_id, pid=pid)
            return pid

        return _default_spawn

    def build_multiplexer(
        self,
        session_id: str,
        enabled_tools: list[str],
        sandbox: SandboxPolicy,
        model: str,
        on_approval: Callable[[ApprovalNeeded], None] | None = None,
    ) -> Multiplexer:
        """Construct the session Multiplexer with `done` + strictly opted-in tools."""
        mux = Multiplexer()
        # `done` is always registered first
        mux.register(make_done_tool())

        names_to_load: list[str] = []
        for t in enabled_tools:
            if t == "all":
                for b in ALL_BUILTIN_TOOLS:
                    if b not in names_to_load:
                        names_to_load.append(b)
            elif t != "done" and t not in names_to_load:
                names_to_load.append(t)

        for name in names_to_load:
            if name in self._custom_tools:
                mux.register(self._custom_tools[name])
            elif name == "bash":
                mux.register(make_bash_tool(sandbox, on_approval))
            elif name == "edit":
                mux.register(make_edit_tool(sandbox))
            elif name == "web":
                mux.register(make_web_tool(web_allow=sandbox.web_allow))
            elif name == "mem":
                mux.register(make_mem_tool(self.store, session_id))
            elif name == "skill":
                mux.register(make_skill_tool(self.skill_loader, mux))
            elif name == "agent":
                mux.register(
                    make_agent_tool(
                        store=self.store,
                        parent_session_id=session_id,
                        default_model=model,
                        parent_sandbox=sandbox,
                        skill_loader=self.skill_loader,
                        worker_spawner=self._spawner_for_store(),
                        parent_tools=names_to_load,
                    )
                )
        return mux

    @staticmethod
    def _resolve_pipeline(
        pipeline: Pipeline | str | Path | dict[str, Any],
    ) -> Pipeline:
        if isinstance(pipeline, Pipeline):
            return pipeline
        if isinstance(pipeline, dict):
            return Pipeline.from_dict(pipeline)
        if isinstance(pipeline, Path):
            return load_pipeline(pipeline)
        raw_str = str(pipeline).strip()
        if "\n" in raw_str or raw_str.startswith("stages:"):
            return parse_pipeline_yaml(raw_str)
        return load_pipeline(Path(raw_str))

    def create_pipeline_session(
        self,
        pipeline: Pipeline | str | Path | dict[str, Any],
        goal: str,
        *,
        parent_id: str | None = None,
    ) -> SessionRecord:
        """Create a persisted root pipeline session row in SQLite without executing it yet."""
        resolved = self._resolve_pipeline(pipeline)
        root_sandbox = self.sandbox.attenuate(resolved.sandbox)
        for stage in resolved.stages:  # only stages that still write need bwrap
            root_sandbox.attenuate(stage.sandbox).require_isolation()
        sbox_dict = root_sandbox.to_dict()
        sbox_dict["sandbox_mode"] = root_sandbox.mode()
        sbox_dict["pipeline"] = resolved.to_dict()
        if isinstance(pipeline, Path):
            sbox_dict["pipeline_source"] = str(pipeline.resolve())
        # The row's model may list several; keep the default for model-less stages.
        sbox_dict["pipeline_model"] = self.model
        models: list[str] = []
        for stage in resolved.stages:
            skill_obj = self.skill_loader.load(stage.skill) if stage.skill else None
            stage_model = stage.model or (skill_obj and skill_obj.model) or self.model
            if stage_model not in models:
                models.append(stage_model)
        return self.store.create_session(
            goal=goal,
            model=",".join(models),
            skill=resolved.name,
            tools=self._enabled_tool_names,
            sandbox_config=sbox_dict,
            parent_id=parent_id,
            max_steps=len(resolved.stages),
        )

    def spawn_pipeline(
        self,
        pipeline: Pipeline | str | Path | dict[str, Any],
        goal: str,
        *,
        parent_id: str | None = None,
    ) -> str:
        """Create a pipeline session and launch it as a detached headless worker."""
        rec = self.create_pipeline_session(pipeline, goal, parent_id=parent_id)
        spawner = self._spawner_for_store()
        spawner(rec.id)
        return rec.id

    async def run_pipeline(
        self,
        pipeline: Pipeline | str | Path | dict[str, Any],
        goal: str,
        *,
        parent_id: str | None = None,
    ) -> SessionRecord:
        """Execute a deterministic multi-stage pipeline with isolated stage sessions."""
        rec = self.create_pipeline_session(pipeline, goal, parent_id=parent_id)
        return await self.execute_session(rec.id)

    async def resume_pipeline(self, session_id: str) -> SessionRecord:
        """Re-run a failed or waiting pipeline from its first stage that is not COMPLETED."""
        rec = self.store.get_session(session_id)
        if rec is None:
            raise PipelineResumeError(
                f"pipeline session `{session_id}` not found. "
                "Use the id printed by `tether pipeline --headless`."
            )
        raw_pipe = rec.sandbox_config.get("pipeline")
        if not isinstance(raw_pipe, dict):
            raise PipelineResumeError(f"session `{session_id}` is not a pipeline.")
        if rec.status == "RUNNING":
            raise PipelineResumeError(
                f"pipeline `{session_id}` is RUNNING (pid {rec.pid}). "
                "Wait for it to finish, then resume."
            )
        if rec.status == "COMPLETED":
            return rec
        try:
            pipeline = Pipeline.from_dict(raw_pipe)
        except (KeyError, TypeError, ValueError) as exc:
            raise PipelineResumeError(
                f"cannot resume pipeline `{session_id}`: stored pipeline is invalid: {exc}"
            ) from exc
        source = rec.sandbox_config.get("pipeline_source")
        reason = ""
        if not source:
            reason = "no stored manifest path (the run predates --resume)"
        else:
            try:
                Pipeline.load(str(source))
            except FileNotFoundError:
                reason = f"manifest `{source}` not found"
            except (OSError, ValueError, yaml.YAMLError) as exc:
                reason = f"manifest `{source}` is invalid: {exc}"
        if reason:
            raise PipelineResumeError(
                f"cannot resume pipeline `{session_id}`: {reason}. "
                "Re-run with `tether pipeline <file> <goal>`."
            )
        prefix = self._completed_prefix(rec, pipeline)
        return await self._execute_pipeline_session(rec, prior=prefix)

    def create_session(self, goal: str, *, parent_id: str | None = None) -> SessionRecord:
        """Create a persisted session row in SQLite without executing it yet."""
        self.sandbox.require_isolation()  # before the worktree, the row and any model call
        sbox_dict = self.sandbox.to_dict()
        sbox_dict["sandbox_mode"] = self.sandbox.mode()
        if self.output_schema:
            sbox_dict["output_schema"] = self.output_schema
        if self.params:
            sbox_dict["params"] = self.params
        # Stored so a headless worker, which is built with defaults, runs the same window (#172).
        sbox_dict["context_tokens"] = self.max_context_tokens
        if not self.auto_fold:
            sbox_dict["fold_after"] = self.fold_observations_after
        if self.fold_rules:
            sbox_dict["fold_rules"] = self.fold_rules
        if self.monitor:
            sbox_dict["monitor"] = self.monitor
        session_id: str | None = None
        if self.worktree:
            session_id = f"ses_{uuid.uuid4().hex[:8]}"
            repo = repo_root(Path.cwd())
            path, branch = create_worktree(repo, session_id, self.worktree_from)
            # `repo` is where an approved prefix is remembered (#59), not the throwaway worktree.
            sbox_dict.update(
                worktree=str(path),
                branch=branch,
                commit=None,
                workspace_root=str(path),
                repo=str(repo),
            )
        rec = self.store.create_session(
            goal=goal,
            model=self.model,
            skill=self.skill_name,
            tools=self._enabled_tool_names,
            sandbox_config=sbox_dict,
            parent_id=parent_id,
            max_steps=self.max_steps,
            session_id=session_id,
            max_tokens=self.max_tokens,
            token_grant=self.max_tokens,
        )
        if self.worktree and self.setup:
            error = run_setup(path, self.setup)
            if error:
                sbox_dict["setup_failed"] = True
                self.store.set_sandbox_config(rec.id, sbox_dict)
                self.store.update_session(rec.id, status="FAILED", result=error)
                return self.store.get_session(rec.id) or rec
        return rec

    @classmethod
    def from_session(
        cls,
        rec: SessionRecord,
        *,
        db_path: str | Path | None = None,
        model: str | None = None,
        max_steps: int | None = None,
        worktree: bool = False,
        worktree_from: str | None = None,
        setup: str | None = None,
    ) -> Harness:
        """Rebuild a harness from a stored session (used by `tether replay`).

        Runs in the current directory (the stored workspace_root is not reused).
        Verify gates are not stored, so they are not restored.
        With worktree=True the replay runs in its own git worktree (worktree_from sets
        the base ref). setup is a shell command run in that worktree before the model starts.
        """
        cfg = dict(rec.sandbox_config)
        output_schema = cfg.pop("output_schema", None)
        params = cfg.pop("params", None)
        context_tokens = cfg.pop("context_tokens", None)
        fold_after = cfg.pop("fold_after", None)
        fold_rules = cfg.pop("fold_rules", None)
        monitor = cfg.pop("monitor", None)
        cfg.pop("workspace_root", None)
        return cls(
            model=model or rec.model,
            tools=list(rec.tools),
            skill=rec.skill,
            sandbox=SandboxPolicy.from_dict(cfg),
            db_path=db_path,
            max_steps=rec.max_steps if max_steps is None else max_steps,
            output_schema=output_schema,
            params=params,
            max_context_tokens=context_tokens,
            fold_observations_after=fold_after,
            fold_rules=fold_rules,
            monitor=monitor,
            worktree=worktree,
            worktree_from=worktree_from,
            setup=setup,
        )

    def spawn(self, goal: str, *, parent_id: str | None = None) -> str:
        """Create a session and launch it as a detached headless worker, returning session_id."""
        rec = self.create_session(goal, parent_id=parent_id)
        spawner = self._spawner_for_store()
        spawner(rec.id)
        return rec.id

    async def run(self, goal: str, *, parent_id: str | None = None) -> SessionRecord:
        """Create and run a session inline until completion (`done`) or `max_steps`."""
        rec = self.create_session(goal, parent_id=parent_id)
        return await self.execute_session(rec.id)

    async def send(
        self,
        session_id: str,
        message: str,
        *,
        headless: bool = False,
    ) -> SessionRecord:
        """Send a message to SQLite inbox; auto-resumes if WAITING_INPUT/COMPLETED/FAILED."""
        rec = self.store.get_session(session_id)
        if not rec:
            raise ValueError(f"Session `{session_id}` not found.")

        self.store.enqueue_inbox(session_id, message)
        if rec.status == "RUNNING":
            return rec
        approval = rec.sandbox_config.get("approval")
        if rec.status == "WAITING_INPUT" and approval and message.strip().lower() == "approve":
            # Only the caller reaches here; the model's `agent send` writes the inbox directly,
            # so a parent model can never grant its child a command outside the jail.
            cfg = dict(rec.sandbox_config)
            cfg["approval"] = {**approval, "approved": True}
            self.store.set_sandbox_config(session_id, cfg)

        # Session was WAITING_INPUT/IDLE/COMPLETED/FAILED -> resume it
        # Extend max_steps if the session exhausted its budget (step_count == max_steps).
        # For a paused session (e.g. WAITING_INPUT at 5/40), keep remaining budget.
        new_max = max(rec.max_steps, rec.step_count + self.max_steps)
        self.store.update_session(session_id, max_steps=new_max)
        if rec.token_grant:
            cap = max(rec.max_tokens or 0, _tokens_used(rec)) + rec.token_grant
            self.store.update_session(session_id, max_tokens=cap)

        if headless:
            self.store.update_session(session_id, status="PENDING")
            spawner = self._spawner_for_store()
            spawner(session_id)
            updated = self.store.get_session(session_id)
            assert updated is not None
            return updated

        return await self.execute_session(session_id)

    async def _settle_approval(self, session_id: str, sandbox: SandboxPolicy) -> None:
        """Act on the caller's reply to a pending [APPROVAL NEEDED] before the loop resumes."""
        rec = self.store.get_session(session_id)
        assert rec is not None
        cfg = dict(rec.sandbox_config)
        pending = cfg.pop("approval")
        command, prefix = str(pending["command"]), str(pending["prefix"])
        stdin = pending.get("stdin")
        msgs = self.store.consume_inbox(session_id)
        reply, rest = (msgs[0], msgs[1:]) if msgs else ("", [])
        if pending.get("approved"):
            # A worktree is thrown away; the prefix is remembered in the project it came from.
            root = Path(str(cfg.get("repo") or sandbox.workspace_root))
            # A bad allow file (ValueError) or a sandbox refusal of the command both mean nothing
            # ran; either way the model is told why instead of the worker crashing.
            prior = sandbox.allow_outside
            try:
                load_allow_file(root)  # a malformed file is refused before anything runs
                sandbox.allow_outside = (*prior, prefix)  # the run needs the prefix live
                out = await sandbox.execute_bash(command, stdin=stdin)
            except (ValueError, SandboxViolationError) as exc:
                sandbox.allow_outside = prior  # a refused command leaves no trace
                note = f"approval failed, nothing ran: {exc}"
            else:
                # Saved only after the run: a refused command must not persist its prefix.
                cfg["allow_outside"] = list(sandbox.allow_outside)
                note = f"`{command}` ran outside the jail:\n{out}"
                try:
                    add_to_allow_file(root, prefix)
                except OSError as exc:  # the run happened; say so rather than crash
                    note += f"\nran, but the prefix could not be saved: {exc}"
                else:
                    note = f"approved; `{prefix}` added to .tether/allow.json. " + note
        else:
            note = (
                f"the caller did not allow `{command}`; nothing ran. Do it another way or call "
                f"done. Caller said: {reply}"
            )
        for text in [note, *rest]:
            self.store.add_turn(
                session_id=session_id,
                step=rec.step_count,
                role="user",
                content=f"[Follow-up instruction]: {text}",
            )
        self.store.set_sandbox_config(session_id, cfg)

    async def _finished_by_harness(
        self,
        sandbox: SandboxPolicy,
        verify_commands: list[str],
        green_cmd: str | None,
        changed: bool,
    ) -> str | None:
        """Why an unfinished session counts as done, or None (#163, #177).

        The caller's `verify` gates decide when there are any. Otherwise the model's own last
        passing test run is the gate, if nothing changed since and it still passes now.
        """
        if not changed:
            return None
        if verify_commands:
            if await self._run_verification_gates(sandbox, verify_commands) is not None:
                return None
            return (
                "Finished by the harness: the model stopped calling tools after "
                "its change and every verification gate passes."
            )
        if green_cmd is None:
            return None
        argv = green_cmd.split()
        cmd = " ".join(argv[1:]) if argv[:1] == ["bash"] else green_cmd
        try:
            code, out = await sandbox.execute_bash_with_code(cmd)
        except Exception:
            return None
        if code != 0 or not tests_green(cmd, out):
            return None
        return (
            f"Finished by the harness: the model stopped calling tools after `{cmd[:60]}` "
            "passed on its last change."
        )

    async def _unfinished_result(
        self,
        head: str,
        sandbox: SandboxPolicy,
        verify_commands: list[str],
        changes: list[str],
    ) -> str:
        """A session ending without `done` still reports what it did and where it stands (#171)."""
        if not changes:
            return f"{head} No change was made."
        shown = "; ".join(f"`{c.splitlines()[0][:60]}`" for c in changes[-5:])
        text = f"{head} Changed: {shown} ({len(changes)} change commands)."
        if verify_commands:
            failure = await self._run_verification_gates(sandbox, verify_commands, 400)
            if failure is not None:
                text += f" Gate `{failure[0]}` fails (exit {failure[1]}):\n{failure[2]}"
        return text

    async def _run_verification_gates(
        self,
        sandbox: SandboxPolicy,
        verify_commands: list[str],
        max_gate_output_chars: int = 2000,
    ) -> tuple[str, int, str, bool] | None:
        """Run gates in order; return (cmd, code, output, is_error) on the first problem.

        `is_error` means the gate itself is broken (sandbox violation, command not found,
        timeout), not that the agent's work was rejected.
        """
        timeout = _gate_timeout(sandbox)
        gate_sandbox = dataclasses.replace(sandbox, timeout_seconds=timeout)
        for vcmd in verify_commands:
            is_error = False
            try:
                code, out = await gate_sandbox.execute_bash_with_code(vcmd)
                is_error = code in (124, 126, 127)
            except Exception as exc:
                code, out, is_error = 1, str(exc), True

            if code == 124 and out.startswith("Error: command timed out"):
                out = (
                    f"gate timed out after {timeout:g}s; "
                    "raise it with TETHER_GATE_TIMEOUT=<seconds>"
                )
            if code != 0:
                compact_out = out.strip()
                if len(compact_out) > max_gate_output_chars:
                    half = max_gate_output_chars // 2
                    omitted = len(compact_out) - max_gate_output_chars
                    compact_out = (
                        f"{compact_out[:half]}\n"
                        f"... [truncated {omitted:,} chars] ...\n"
                        f"{compact_out[-half:]}"
                    )
                return vcmd, code, compact_out, is_error
        return None

    def _completed_prefix(
        self, rec: SessionRecord, pipeline: Pipeline
    ) -> list[tuple[str, SessionRecord]]:
        """Return the leading stages whose latest tool turn recorded a COMPLETED child session."""
        done: dict[str, SessionRecord] = {}
        for turn in self.store.get_turns(rec.id):
            match = _STAGE_TURN_RE.match(turn.tool_cmd or "")
            if match is None or turn.event_type != "completed":
                continue
            child = self.store.get_session(match.group(2))
            if child is not None:
                done[match.group(1)] = child
        prefix: list[tuple[str, SessionRecord]] = []
        for stage in pipeline.stages:
            child = done.get(stage.id)
            if child is None:
                break
            prefix.append((stage.id, child))
        return prefix

    async def _execute_pipeline_session(
        self, rec: SessionRecord, prior: list[tuple[str, SessionRecord]] | None = None
    ) -> SessionRecord:
        """Execute a deterministic multi-stage pipeline with isolated child sessions."""
        raw_pipe = rec.sandbox_config.get("pipeline")
        assert isinstance(raw_pipe, dict)
        pipeline = Pipeline.from_dict(raw_pipe)
        root_sandbox = SandboxPolicy.from_dict(rec.sandbox_config)

        self.store.update_session(rec.id, status="RUNNING", pid=os.getpid())
        completed_stages = list(prior or [])
        skipped = len(completed_stages)

        for idx, stage in enumerate(pipeline.stages[skipped:], start=skipped + 1):
            stage_sandbox = root_sandbox.attenuate(stage.sandbox)
            skill_obj: Skill | None = None
            if stage.skill:
                skill_obj = self.skill_loader.load(stage.skill)
                if skill_obj is None:
                    err_msg = f"Stage `{stage.id}` failed: skill `{stage.skill}` not found."
                    self.store.update_session(
                        rec.id, status="FAILED", result=err_msg, step_count=idx
                    )
                    failed_root = self.store.get_session(rec.id)
                    assert failed_root is not None
                    return failed_root
                for ct in skill_obj.custom_tools:
                    self._custom_tools.setdefault(ct.name, ct)

            stage_model = (
                stage.model
                or (skill_obj.model if skill_obj and skill_obj.model else None)
                or str(rec.sandbox_config.get("pipeline_model") or rec.model)
            )
            stage_tools = (
                list(stage.tools)
                if stage.tools
                else (list(skill_obj.tools) if skill_obj and skill_obj.tools else list(rec.tools))
            )
            if completed_stages and "agent" not in stage_tools and "all" not in stage_tools:
                stage_tools.append("agent")

            stage_verify: list[str] = []
            for sv in [
                *(skill_obj.verify if skill_obj else []),
                *stage.verify,
                *root_sandbox.verify_commands,
            ]:
                if sv not in stage_verify:
                    stage_verify.append(sv)
            stage_sandbox.verify_commands = stage_verify

            stage_max_steps = stage.max_steps or pipeline.max_steps or self.max_steps
            stage_goal = render_stage_goal(stage, rec.goal, completed_stages, self.store)

            stage_rec = self.store.create_session(
                goal=stage_goal,
                model=stage_model,
                skill=stage.skill,
                tools=stage_tools,
                sandbox_config=stage_sandbox.to_dict(),
                parent_id=rec.id,
                max_steps=stage_max_steps,
            )
            stage_done = await self.execute_session(stage_rec.id)

            digest = self.store.get_session_digest(stage_done.id)
            self.store.add_turn(
                session_id=rec.id,
                step=idx,
                role="tool",
                content=digest,
                tool_cmd=f"stage {stage.id} ({stage_done.id})",
                prompt_tokens=stage_done.total_prompt_tokens,
                completion_tokens=stage_done.total_completion_tokens,
                event_type="completed" if stage_done.status == "COMPLETED" else "tool_error",
            )
            self.store.update_session(
                rec.id,
                step_count=idx,
                peak_tokens=stage_done.peak_tokens,
                add_prompt_tokens=stage_done.total_prompt_tokens,
                add_completion_tokens=stage_done.total_completion_tokens,
            )

            if stage_done.status == "WAITING_INPUT":
                wait_msg = (
                    f"Stage `{stage.id}` ({stage_done.id}) is waiting for input: "
                    f"{stage_done.result or ''}"
                )
                self.store.update_session(
                    rec.id, status="WAITING_INPUT", result=wait_msg, step_count=idx
                )
                waiting_root = self.store.get_session(rec.id)
                assert waiting_root is not None
                return waiting_root

            if stage_done.status != "COMPLETED":
                fail_msg = f"Stage `{stage.id}` ({stage_done.id}) failed: {stage_done.result or ''}"
                self.store.update_session(rec.id, status="FAILED", result=fail_msg, step_count=idx)
                aborted_root = self.store.get_session(rec.id)
                assert aborted_root is not None
                return aborted_root

            completed_stages.append((stage.id, stage_done))

        final_result = completed_stages[-1][1].result or ""
        self.store.update_session(
            rec.id,
            status="COMPLETED",
            result=final_result,
            step_count=len(completed_stages),
        )
        done_root = self.store.get_session(rec.id)
        assert done_root is not None
        return done_root

    async def execute_session(self, session_id: str) -> SessionRecord:
        """Run a session. Worktree sessions are committed whenever they stop."""
        rec = self.store.get_session(session_id)
        if rec is not None and rec.sandbox_config.get("setup_failed"):
            return rec
        try:
            out = await self._execute_session_body(session_id)
        except asyncio.CancelledError:
            cur = self.store.get_session(session_id)
            step = getattr(cur, "step_count", 0) if cur is not None else 0
            self.store.update_session(
                session_id,
                status="WAITING_INPUT",
                result=(
                    f"[INTERRUPTED] Stopped by Ctrl+C at step {step}. "
                    f'Resume with: tether send {session_id} "<message>"'
                ),
            )
            raise
        if "worktree" not in out.sandbox_config or out.status not in (
            "COMPLETED",
            "FAILED",
            "WAITING_INPUT",
        ):
            return out
        cfg = dict(out.sandbox_config)
        try:
            cfg["commit"] = commit_all(Path(str(cfg["worktree"])), session_id, out.goal)
        except Exception as exc:
            cfg["commit"] = None
            self.store.set_sandbox_config(session_id, cfg)
            note = f"Commit failed: {exc}"
            self.store.update_session(session_id, result=f"{out.result or ''}\n\n{note}".strip())
            return self.store.get_session(session_id) or out
        self.store.set_sandbox_config(session_id, cfg)
        return self.store.get_session(session_id) or out

    async def _execute_session_body(self, session_id: str) -> SessionRecord:
        """Execute the bounded agent loop for a persisted session in SQLite."""
        rec = self.store.get_session(session_id)
        if not rec:
            raise ValueError(f"Session `{session_id}` not found.")

        if isinstance(rec.sandbox_config.get("pipeline"), dict):
            return await self._execute_pipeline_session(rec)

        sandbox = SandboxPolicy.from_dict(rec.sandbox_config)
        sandbox.protect_store(self.store.db_path)  # AD-55
        skill_obj = self._skill if rec.skill == self.skill_name else None
        if skill_obj is None and rec.skill:
            skill_obj = self.skill_loader.load(rec.skill)
            if skill_obj:
                for ct in skill_obj.custom_tools:
                    self._custom_tools.setdefault(ct.name, ct)

        enabled_tools = list(rec.tools)
        if skill_obj and skill_obj.tools:
            for st in skill_obj.tools:
                if st not in enabled_tools:
                    enabled_tools.append(st)

        verify_commands: list[str] = []
        for sv in [
            *(skill_obj.verify if skill_obj else []),
            *sandbox.verify_commands,
            *(self._verify_commands if rec.parent_id is None else []),
        ]:
            if sv not in verify_commands:
                verify_commands.append(sv)

        try:
            isolation = sandbox.isolation_error()
        except SandboxUnavailableError as exc:
            isolation = str(exc)
        if isolation is not None:
            self.store.add_turn(
                session_id=session_id,
                step=rec.step_count,
                role="tool",
                content=isolation,
                event_type="gate_error",
            )
            self.store.update_session(session_id, status="FAILED", result=isolation)
            refused = self.store.get_session(session_id)
            assert refused is not None
            return refused

        precheck_result = gates_precheck(verify_commands, sandbox)
        if precheck_result is not None:
            self.store.add_turn(
                session_id=session_id,
                step=rec.step_count,
                role="tool",
                content=precheck_result,
                event_type="gate_error",
            )
            self.store.update_session(
                session_id,
                status="FAILED",
                result=f"Verification gate misconfigured: {precheck_result}",
            )
            failed = self.store.get_session(session_id)
            assert failed is not None
            return failed

        output_schema = rec.sandbox_config.get("output_schema") or None
        # The window the session was created with (#172) wins over this harness's own settings.
        context_tokens = int(rec.sandbox_config.get("context_tokens") or self.max_context_tokens)
        stored_fold = rec.sandbox_config.get("fold_after")
        fold_after = int(stored_fold) if stored_fold is not None else self.fold_observations_after
        auto_fold = stored_fold is None and self.auto_fold

        # The bash tool reports an [APPROVAL NEEDED] request here; the loop pauses on it (#59).
        approvals: list[ApprovalNeeded] = []
        mux = self.build_multiplexer(
            session_id=session_id,
            enabled_tools=enabled_tools,
            sandbox=sandbox,
            model=rec.model,
            on_approval=approvals.append,
        )

        try:
            provider = self._provider or resolve_provider(
                rec.model,
                num_ctx=context_tokens,
                params=rec.sandbox_config.get("params") or None,
            )
            asked_model = getattr(provider, "model_name", None)
        except Exception as exc:  # e.g. empty api_key_env or bad providers.yaml: fail early
            self.store.add_turn(
                session_id=session_id,
                step=rec.step_count,
                role="tool",
                content=traceback.format_exc()[-4000:],
                event_type="tool_error",
            )
            self.store.update_session(
                session_id, status="FAILED", result=f"Worker error: {type(exc).__name__}: {exc}"
            )
            failed = self.store.get_session(session_id)
            assert failed is not None
            return failed
        # A headless worker is a bare Harness: the rules the session was created with win (#385).
        stored_rules = rec.sandbox_config.get("fold_rules") or self.fold_rules
        assembler = ContextAssembler(
            fold_after_turns=fold_after,
            auto_fold=auto_fold,
            fold_rules=parse_fold_rules(stored_rules),
            max_context_tokens=context_tokens,
            structured=bool(getattr(provider, "structured_history", False)),
            mem_enabled="mem" in mux.tool_names,
            workspace_root=str(sandbox.workspace_root),
        )
        system_prompt = assembler.build_system_prompt(
            toolbox_index=mux.toolbox_index(),
            skill_instructions=skill_obj.instructions if skill_obj else None,
        )

        self.store.update_session(session_id, status="RUNNING", pid=os.getpid())
        if rec.sandbox_config.get("approval"):
            await self._settle_approval(session_id, sandbox)

        step_start = rec.step_count
        step_limit = rec.max_steps
        consecutive_verify_failures = 0
        warned_overflow = False

        guard = StallGuard(range_reads=RANGE_STALL_READS)  # AD-21
        pointed: set[str] = set()

        # Quiet nudge state
        changed = False
        changes: list[str] = []
        wrote: dict[str, None] = {}  # files the session created or changed, in order
        empty_streak = 0  # consecutive empty model replies (#135)
        repair = RepairLoop()  # test runs and the notes built from them (#173)
        wrapped_up = False  # one last "finish now" turn before a stall ends the session
        # AD-56: the turn after a wrap-up that follows a change is answer-only. qwen3.5:9b, its
        # file written, thought "the task is complete" and still repeated its read (0-2 of 6
        # replays called `done` for 4 message variants); with no tools it wrote `done` 4 of 4
        answer_turn = False
        restarts = 0
        originals: dict[str, bytes] = {}  # existing files as they were before the model wrote them
        created_here: set[str] = set()  # files this session made: they have no original
        # H2: the files before and after each command say what it changed, not its text
        tracker = Tracker(sandbox.workspace_root, ignore=str(self.store.db_path))
        tracker.scan()
        quiet_run = 0
        # A session with neither bash nor edit can only look things up: its nudges say so
        can_edit = "bash" in mux.tool_names or "edit" in mux.tool_names
        last_reply = ""  # the model's last plain-text answer, never confirmed with `done`

        def reply_note() -> str:
            if not last_reply:
                return ""
            return (
                "\n\nThe model's last reply, never confirmed with `done`:\n"
                + last_reply[:KEPT_REPLY_CHARS]
            )

        # #412: an opt-in second model judges a detector firing; without a monitor, None
        monitor_model = rec.sandbox_config.get("monitor") or self.monitor
        monitor_prov: ModelProvider | None = self._monitor_provider
        monitor_calls = 0
        monitor_timeouts = 0

        async def ask_monitor(fact: str) -> Verdict | None:
            """The verdict on one detector firing, or None when there is no monitor or its
            MONITOR_MAX_CALLS are spent. A monitor that cannot be built says `continue`; after
            MONITOR_MAX_TIMEOUTS missed deadlines it is not asked again this session."""
            nonlocal monitor_calls, monitor_prov, monitor_timeouts
            if not monitor_model or monitor_calls >= MONITOR_MAX_CALLS:
                return None
            monitor_calls += 1
            if monitor_prov is None:
                try:
                    monitor_prov = resolve_provider(monitor_model, num_ctx=context_tokens)
                except Exception as exc:  # fail open, but say so once (gate line 3)
                    print(
                        f"tether: warning: monitor {monitor_model} unavailable ({exc}); "
                        "detector notes stay as they are",
                        file=sys.stderr,
                    )
                    monitor_calls = MONITOR_MAX_CALLS
                    return None
            turns = self.store.get_turns(session_id)
            digest = build_digest(
                rec.goal or "",
                fact,
                [t.tool_cmd for t in turns if t.role == "assistant" and t.tool_cmd],
                next((t.content for t in reversed(turns) if t.role == "tool"), ""),
                list(wrote),
            )
            verdict = await judge(monitor_prov, digest)
            self.store.update_session(
                session_id,
                add_prompt_tokens=verdict.prompt_tokens,
                add_completion_tokens=verdict.completion_tokens,
            )
            if verdict.timed_out:
                monitor_timeouts += 1
                if monitor_timeouts == MONITOR_MAX_TIMEOUTS:
                    monitor_calls = MONITOR_MAX_CALLS
                    print(
                        f"tether: warning: monitor {monitor_model} timed out twice; "
                        "detector notes stay as they are",
                        file=sys.stderr,
                    )
            return verdict

        def monitor_handback(step: int, note: str) -> SessionRecord:
            """`escalate` (#412): the session waits for its caller, as a stuck session does."""
            self.store.add_turn(
                session_id=session_id,
                step=step,
                role="tool",
                content=f"[WAITING_INPUT] [MONITOR] {note}",
                rule="monitor:escalate",
            )
            self.store.update_session(
                session_id,
                status="WAITING_INPUT",
                result=f"[MONITOR] {note}{reply_note()}",
                step_count=step,
            )
            handed = self.store.get_session(session_id)
            assert handed is not None
            return handed

        async def final_answer(step: int) -> str | None:
            """The model calls left once no step is left (H1): a `done` or plain-text reply is the
            answer. A command is not run; it is answered once with FINAL_ANSWER_RETRY."""
            self.store.add_turn(
                session_id=session_id, step=step, role="user", content=FINAL_ANSWER_PROMPT
            )
            answer = ""
            for attempt in (0, 1):
                messages = assembler.assemble(
                    system_prompt=system_prompt,
                    goal=rec.goal,
                    turns=after_restart(self.store.get_turns(session_id)),
                    observations=self.store.list_observations(session_id),
                    pins=self.store.get_pins(session_id),
                    current_step=step,
                )
                try:
                    resp = await provider.generate(
                        messages, [ACT_TOOL_SCHEMA], **answer_only_kwargs(provider)
                    )
                except Exception:
                    # The answer is a bonus: a failing provider ends the session as it would have
                    return None
                self.store.update_session(
                    session_id,
                    add_prompt_tokens=resp.prompt_tokens,
                    add_completion_tokens=resp.completion_tokens,
                )
                answer = _answer_of(resp)
                act = resp.action
                self.store.add_turn(
                    session_id=session_id,
                    step=step,
                    role="assistant",
                    content=resp.content or "",
                    tool_cmd=act.cmd if act else None,
                    tool_stdin=act.stdin if act else None,
                )
                again = act is not None and not answer and not attempt
                if act is not None:  # every replayed call keeps its result
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=FINAL_ANSWER_RETRY if again else FINAL_NOT_RUN,
                    )
                if not again:
                    break
            return answer or None

        def reset_originals(files: dict[str, bytes]) -> list[str]:
            """Put the files the model changed back as in `files`; the names of those reset."""
            reset = []
            for rel, data in files.items():
                path = Path(sandbox.workspace_root) / rel
                with suppress(OSError):
                    if path.read_bytes() != data:
                        path.write_bytes(data)
                        reset.append(rel)
            tracker.refresh(reset)  # the harness's own write is not the model's next change
            return reset

        async def get_unstuck(
            step: int, check: str | None, out: str | None
        ) -> SessionRecord | None:
            """Stuck, however it showed (the same check failing after edits, or stalls the
            wrap-up did not end): restart from a described state, and once restarts are used
            up hand the task back to the caller (WAITING_INPUT) instead of burning steps."""
            nonlocal restarts
            handback = restarts if restarts >= MAX_RESTARTS else 0
            tried = describe_attempts(
                list(modified_files(sandbox.workspace_root, rec.created_at)),
                changes,
                guard.read_counts,
                check,
                repair.fail_runs.get(check or "", 0),
            )
            # #173: the same check kept failing: set the attempt aside and go back to the best
            # version so far (AD-21), or to the files as they were when there is none. A fresh
            # start (Olausson et al., ICLR 2024) beats repairing a wrong one on weak models; a
            # best version beats a fresh start more often. Files the model created stay as they
            # are. (A near pass never gets here: it goes back to its best version in place.)
            best = repair.best
            target = {**originals, **best[2]} if best else originals
            fresh = sorted(reset_originals(target)) if check and not handback else []
            text = restart_message(
                step=step,
                check_cmd=check,
                failing_output=out,
                files=modified_files(sandbox.workspace_root, rec.created_at),
                tried=tried,
                handback=handback,
                fresh=fresh,
                failing=(
                    sorted(best[1])[:5]
                    if best
                    else sorted(repair.last_run[1])[:5]
                    if repair.last_run
                    else None
                ),
                best_failed=best[0] if best and fresh else None,
            )
            if fresh:  # the next [regression] note compares with the files now in place
                repair.compare_with_best()
            if handback:
                answer = await final_answer(step)
                text = _with_answer(answer, text) if answer else text + reply_note()
                self.store.add_turn(
                    session_id=session_id, step=step, role="tool", content=f"[WAITING_INPUT] {text}"
                )
                self.store.update_session(
                    session_id, status="WAITING_INPUT", result=text, step_count=step
                )
                return self.store.get_session(session_id)
            self.store.add_turn(
                session_id=session_id, step=step, role="user", content=text, event_type="restart"
            )
            restarts += 1
            repair.attempted = False
            repair.start_over()
            guard.start_over()
            return None

        try:
            for step in range(step_start + 1, step_limit + 1):
                # 1. Poll SQLite inbox before each reasoning step
                inbox_msgs = self.store.consume_inbox(session_id)
                if inbox_msgs:
                    guard.forget_actions()
                for imsg in inbox_msgs:
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="user",
                        content=f"[Follow-up instruction]: {imsg}",
                    )

                # 1b. Token budget: pause before the next model call once the budget is spent.
                # The call that crossed the budget has already run and been recorded.
                fresh = self.store.get_session(session_id)
                assert fresh is not None
                used = _tokens_used(fresh)
                if fresh.max_tokens and used >= fresh.max_tokens:
                    text = _token_budget_text(used, fresh.max_tokens, step - 1) + reply_note()
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=f"[WAITING_INPUT] {text}",
                    )
                    self.store.update_session(
                        session_id, status="WAITING_INPUT", result=text, step_count=step - 1
                    )
                    paused = self.store.get_session(session_id)
                    assert paused is not None
                    return paused

                # 2. Assemble context with ephemeral observation folding
                turns = after_restart(self.store.get_turns(session_id))
                observations = self.store.list_observations(session_id)
                pins = self.store.get_pins(session_id)
                messages = assembler.assemble(
                    system_prompt=system_prompt,
                    goal=rec.goal,
                    turns=turns,
                    observations=observations,
                    pins=pins,
                    current_step=step,
                )

                est_tokens = estimate_messages_tokens(messages, [ACT_TOOL_SCHEMA])
                if assembler.overflow and not warned_overflow:
                    warned_overflow = True
                    print(
                        f"tether: warning: context is ~{assembler.overflow} tokens over "
                        f"--context-tokens {context_tokens} (goal, system prompt and "
                        "the latest step alone do not fit); raise the budget.",
                        file=sys.stderr,
                    )
                t_llm_start = time.perf_counter()
                for outage in range(OUTAGE_RETRIES + 1):
                    try:
                        resp = await provider.generate(
                            messages,
                            [ACT_TOOL_SCHEMA],
                            **(answer_only_kwargs(provider) if answer_turn else {}),
                        )
                        break
                    except ProviderError as exc:
                        if outage == OUTAGE_RETRIES or not exc.retryable:
                            raise
                        await asyncio.sleep(
                            float(os.environ.get("TETHER_OUTAGE_BACKOFF", "10")) * 2**outage
                        )
                llm_duration_ms = int((time.perf_counter() - t_llm_start) * 1000)
                answer_turn = False

                assembler.calibrate(est_tokens, resp.prompt_tokens)
                prompt_tokens = resp.prompt_tokens if resp.prompt_tokens > 0 else est_tokens
                completion_tokens = resp.completion_tokens
                actual_tokens = max(est_tokens, prompt_tokens + completion_tokens)
                # a provider that substituted another model (TETHER_OLLAMA_FALLBACK) says so by
                # its model_name; the session records the model that actually answered
                answered_by = getattr(provider, "model_name", None)
                resolved_model = (
                    rec.model.removesuffix(asked_model) + answered_by
                    if asked_model and answered_by and answered_by != asked_model
                    else None
                )
                self.store.update_session(
                    session_id,
                    model=resolved_model,
                    step_count=step,
                    peak_tokens=actual_tokens,
                    add_prompt_tokens=prompt_tokens,
                    add_completion_tokens=completion_tokens,
                )
                # 3. If the model emitted plain text without calling `act`, nudge it (Rule 3)
                if resp.action is None:
                    prose = (resp.content or "").strip()
                    if len(prose) >= PROSE_ANSWER_CHARS:
                        last_reply = prose
                    empty_streak = empty_streak + 1 if resp.empty else 0
                    if empty_streak >= 3:
                        self.store.add_turn(
                            session_id=session_id,
                            step=step,
                            role="assistant",
                            content=resp.content,
                            prompt_tokens=prompt_tokens,
                            completion_tokens=completion_tokens,
                            duration_ms=llm_duration_ms,
                        )
                        stop_text = (
                            f"stopped: 3 empty replies in a row from {provider.model_name}. "
                            "Try --param think=false or another model."
                        )
                        self.store.update_session(
                            session_id, status="WAITING_INPUT", result=stop_text, step_count=step
                        )
                        done_rec = self.store.get_session(session_id)
                        assert done_rec is not None
                        return done_rec
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="assistant",
                        content=resp.content or "(no output)",
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        duration_ms=llm_duration_ms,
                        event_type="nudge",
                    )
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="user",
                        content=resp.hint
                        or (
                            "System reminder: your reply above was not delivered; only `done` "
                            'delivers. If it is your answer, call `act("done", stdin="<your '
                            'answer>")`; otherwise run your next command with `act(cmd, stdin)`.'
                            if len(prose) >= PROSE_ANSWER_CHARS
                            else "System reminder: Use `act(cmd, stdin)` to execute a tool "
                            'command, or call `act("done", stdin="<final deliverable>")` to finish.'
                        ),
                    )
                    continue

                empty_streak = 0
                cmd = normalize_cmd(resp.action.cmd)
                stdin = resp.action.stdin
                stall, cycle, target = guard.check(cmd, stdin)
                echo_only = stall == "echo"  # AD-50: a bare echo runs, but counts as a stall

                assistant_turn_id = self.store.add_turn(
                    session_id=session_id,
                    step=step,
                    role="assistant",
                    content=resp.content,
                    thinking=resp.thinking,
                    tool_cmd=cmd,
                    tool_stdin=stdin,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    duration_ms=llm_duration_ms,
                    event_type=(
                        "loop_stall"
                        if stall in ("loop", "echo")
                        else "cycle_stall"
                        if stall
                        else "ok"
                    ),
                )

                if stall:
                    guard.stalls += 1
                    if guard.stalls >= STALL_ABORT:
                        # A model that fixed the task and then only repeats its check has
                        # finished: if every verify gate passes after a change, say so (#163)
                        finished = await self._finished_by_harness(
                            sandbox, verify_commands, repair.green_cmd, changed
                        )
                        if not finished and not wrapped_up:
                            # Work that keeps re-reading (a review, a plan, a file it already
                            # wrote) gets one more turn to deliver instead of ending empty
                            wrapped_up, guard.stalls = True, STALL_ABORT - 1
                            answer_turn = bool(changed)
                            self.store.add_turn(
                                session_id=session_id,
                                step=step,
                                role="tool",
                                rule=TELL_WRAPUP,
                                content=(
                                    "[WRAP UP] You keep repeating a command. If the task is "
                                    'complete, call `act("done", stdin="<what is done and what '
                                    'is left>")`.'
                                    if changed
                                    else "[WRAP UP] You keep re-reading. Stop and answer now from "
                                    "what you have read: write the file the task asked for, if "
                                    'any, then call `act("done", stdin="<your final answer>")`.'
                                ),
                            )
                            continue
                        if finished:
                            self.store.update_session(
                                session_id, status="COMPLETED", result=finished
                            )
                            done_rec = self.store.get_session(session_id)
                            assert done_rec is not None
                            return done_rec
                        if (handed := await get_unstuck(step, None, None)) is not None:
                            return handed
                        continue
                if stall and stall != "echo":
                    fact, advice = guard.parts(stall, cmd, cycle, target, wrote)
                    verdict = await ask_monitor(fact)
                    rule = ""
                    content = f"{fact} {advice}"
                    if verdict is not None:
                        rule = f"monitor:{verdict.verdict}"
                        if verdict.verdict == "escalate":
                            return monitor_handback(step, verdict.note)
                        if verdict.verdict == "continue":
                            content = fact  # the repeat is expected: no advice
                        elif verdict.verdict == "note":
                            content = f"{fact} {verdict.note}"
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=content,
                        rule=rule,
                    )
                    continue
                guard.ran(cmd, stdin)

                # #199: a repeated read of an unchanged live file is answered with a pointer, once
                live_obs = live_read_obs(cmd, turns, observations, str(sandbox.workspace_root))
                if live_obs and live_obs not in pointed:
                    pointed.add(live_obs)
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=(
                            f"[{live_obs} unchanged] `{cmd.strip()}` was already read and the "
                            "file has not changed since; its output is above. Use it."
                        ),
                    )
                    continue

                # what changed since the last command (a restore, an auto-test) is not this one's
                tracker.step()
                t_tool_start = time.perf_counter()
                dispatch = await mux.execute(cmd, stdin=stdin)
                tool_duration_ms = int((time.perf_counter() - t_tool_start) * 1000)

                if approvals:
                    asked = approvals.pop()
                    approvals.clear()
                    text = (
                        f"{dispatch.output}\nApproving adds `{asked.prefix}` to .tether/allow.json "
                        "and runs the command outside the jail. Caller: "
                        f"`tether send {session_id} approve` or `deny`."
                    )
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=f"[WAITING_INPUT] {text}",
                        duration_ms=tool_duration_ms,
                    )
                    current = self.store.get_session(session_id)
                    assert current is not None
                    cfg = dict(current.sandbox_config)
                    record = {"command": asked.command, "prefix": asked.prefix}
                    if asked.stdin is not None:
                        record["stdin"] = asked.stdin  # approve must run it with the same stdin
                    cfg["approval"] = record
                    self.store.set_sandbox_config(session_id, cfg)
                    self.store.update_session(
                        session_id, status="WAITING_INPUT", result=text, step_count=step
                    )
                    asking = self.store.get_session(session_id)
                    assert asking is not None
                    return asking

                if dispatch.is_waiting_input:
                    late_inbox = self.store.consume_inbox(session_id)
                    if late_inbox:
                        for lmsg in late_inbox:
                            self.store.add_turn(
                                session_id=session_id,
                                step=step,
                                role="user",
                                content=f"[Follow-up instruction]: {lmsg}",
                            )
                        continue

                    question_text = dispatch.final_result or ""
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=f"[WAITING_INPUT] {question_text}",
                        duration_ms=tool_duration_ms,
                    )
                    self.store.update_session(
                        session_id,
                        status="WAITING_INPUT",
                        result=question_text,
                        step_count=step,
                    )
                    waiting_rec = self.store.get_session(session_id)
                    assert waiting_rec is not None
                    return waiting_rec

                if dispatch.is_done:
                    # Check if any new message arrived in inbox while executing this step
                    late_inbox = self.store.consume_inbox(session_id)
                    if late_inbox:
                        for lmsg in late_inbox:
                            self.store.add_turn(
                                session_id=session_id,
                                step=step,
                                role="user",
                                content=f"[Follow-up instruction]: {lmsg}",
                            )
                        continue

                    # 4. Run deterministic pre-`done` verification gates if configured
                    schema_err = (
                        validate_output(dispatch.final_result or "", output_schema)
                        if output_schema
                        else None
                    )
                    if schema_err or verify_commands:
                        t_gate_start = time.perf_counter()
                        gate_failure = (
                            ("output-schema", 1, schema_err, False)
                            if schema_err
                            else await self._run_verification_gates(sandbox, verify_commands)
                        )
                        gate_duration_ms = int((time.perf_counter() - t_gate_start) * 1000)
                        if gate_failure is not None:
                            failed_cmd, exit_code, gate_out, gate_broken = gate_failure
                            if gate_broken:
                                # Environment problem the model cannot fix: fail fast, no retries.
                                self.store.update_turn_telemetry(
                                    assistant_turn_id, event_type="gate_error"
                                )
                                self.store.add_turn(
                                    session_id=session_id,
                                    step=step,
                                    role="tool",
                                    content=(
                                        f"[VERIFICATION GATE BROKEN: `{failed_cmd}` "
                                        f"(exit {exit_code})] {gate_out}\n"
                                        "The gate itself is misconfigured, not your work."
                                    ),
                                    duration_ms=tool_duration_ms + gate_duration_ms,
                                )
                                self.store.update_session(
                                    session_id,
                                    status="FAILED",
                                    result=(
                                        f"Verification gate `{failed_cmd}` misconfigured: "
                                        f"{gate_out}"
                                    ),
                                    step_count=step,
                                )
                                broken_rec = self.store.get_session(session_id)
                                assert broken_rec is not None
                                return broken_rec
                            consecutive_verify_failures += 1
                            self.store.update_turn_telemetry(
                                assistant_turn_id, event_type="gate_fail"
                            )
                            gate_msg = (
                                f"[VERIFICATION GATE FAILED: `{failed_cmd}` (exit {exit_code})]\n"
                                f"{gate_out}\n"
                                "Fix the reported issues before calling `done` again.\n"
                                f"{WRONG_GATE_ASK}"
                            )
                            obs = self.store.add_observation(
                                session_id=session_id,
                                step=step,
                                cmd=f"verify: {failed_cmd}",
                                raw_output=gate_msg,
                            )
                            self.store.add_turn(
                                session_id=session_id,
                                step=step,
                                role="tool",
                                content=gate_msg,
                                obs_id=obs.id,
                                duration_ms=tool_duration_ms + gate_duration_ms,
                            )
                            if (
                                self.max_verify_failures > 0
                                and consecutive_verify_failures >= self.max_verify_failures
                            ):
                                self.store.update_session(
                                    session_id,
                                    status="FAILED",
                                    result=(
                                        f"Verification gate `{failed_cmd}` failed "
                                        f"{consecutive_verify_failures} consecutive times."
                                    ),
                                    step_count=step,
                                )
                                failed_rec = self.store.get_session(session_id)
                                assert failed_rec is not None
                                return failed_rec
                            continue

                    self.store.update_turn_telemetry(assistant_turn_id, event_type="completed")
                    final_text = dispatch.final_result or ""
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=f"[COMPLETED] {final_text}",
                        duration_ms=tool_duration_ms,
                    )
                    self.store.update_session(
                        session_id,
                        status="COMPLETED",
                        result=final_text,
                        step_count=step,
                    )
                    done_rec = self.store.get_session(session_id)
                    assert done_rec is not None
                    return done_rec

                if dispatch.error_kind in ("syntax_error", "unknown_cmd"):
                    self.store.update_turn_telemetry(assistant_turn_id, event_type="syntax_error")
                elif dispatch.error_kind == "sandbox_violation":
                    self.store.update_turn_telemetry(
                        assistant_turn_id,
                        event_type="sandbox_violation",
                        rule=sandbox_rule(dispatch.output),
                    )
                elif dispatch.is_error:
                    self.store.update_turn_telemetry(assistant_turn_id, event_type="tool_error")

                # Quiet nudge: track consecutive read-only/verification steps after a change
                delta = tracker.step()
                was_refused = dispatch.error_kind in (
                    "syntax_error",
                    "unknown_cmd",
                    "sandbox_violation",
                )
                head = (split_cli(cmd) or [""])[0]
                # only bash/edit are known to act on the workspace alone; any other tool may
                # have effects the tracker cannot see, so it keeps the command-text rule
                workspace_only = head in ("bash", "edit", "apply_patch") or (
                    head not in mux.tool_names
                )
                if tracker.disabled or not workspace_only:
                    made = not is_quiet(cmd) and not was_refused
                else:
                    # AD-50: a rewrite back to a version the file already had is not progress
                    made = bool(delta.deleted) or any(
                        p not in delta.revisited for p in (*delta.created, *delta.modified)
                    )
                if any(not _is_test_file(rel) for rel in (*delta.created, *delta.modified)):
                    repair.attempted = (
                        True  # AD-21: code changed, so a red run after it is an attempt
                    )
                if was_refused and not is_quiet(cmd):
                    pass  # refused: nothing ran, so neither a quiet step nor a change (#318)
                elif not made:
                    quiet_run += 1
                else:
                    changed = True
                    changes.append(cmd)
                    wrote.update(dict.fromkeys((*delta.created, *delta.modified)))
                    quiet_run = 0
                    guard.stalls = 0
                    repair.on_change()

                # the first change to a file that was there before the session keeps its bytes;
                # a file this session creates has none (NULL)
                for rel in delta.created:
                    created_here.add(rel)
                    self.store.record_snapshot(session_id, rel, None)
                for rel in (*delta.modified, *delta.deleted):
                    if (
                        (old := tracker.old(rel)) is not None
                        and rel not in originals
                        and rel not in created_here
                    ):
                        originals[rel] = old
                        self.store.record_snapshot(session_id, rel, old)

                out = dispatch.output
                tells: list[str] = []  # ids of the notices this turn carries (H3)
                root = Path(sandbox.workspace_root)
                undone, broken = undo_damage(
                    cmd, delta, tracker, root, originals, created_here, rec.goal or ""
                )
                out += undone
                code_changed = any(
                    not _is_test_file(rel) for rel in (*delta.created, *delta.modified)
                )

                async def run_tests(command: str) -> str:
                    return (await mux.execute(command)).output

                async def trace_smallest(test_id: str, failing: frozenset[str]) -> str:
                    root_dir = Path(sandbox.workspace_root)
                    smallest = smallest_failing(test_id, failing, root_dir)
                    return await runtime_trace(sandbox, smallest)

                notes, tcmd, tout = await repair.after_command(
                    cmd,
                    dispatch.output,
                    is_error=dispatch.is_error,
                    quiet=is_quiet(cmd),
                    code_changed=code_changed,
                    root=root,
                    originals=originals,
                    bash="bash" in mux.tool_names,
                    run=run_tests,
                    trace=trace_smallest,
                )
                out += notes
                # a reverted file is the old code again: no "unchanged" note about it
                if not (broken or delta.created or delta.deleted or dispatch.is_error):
                    kept = {
                        rel: data
                        for rel in (*delta.touched, *delta.modified)
                        if (data := tracker.old(rel)) is not None
                    }
                    if len(kept) == len(delta.touched) + len(delta.modified):
                        out += unchanged_note(kept, root)
                if echo_only:
                    out += ECHO_NUDGE
                if green := repair.green_note(
                    cmd, tcmd, tout, changed=changed, is_error=dispatch.is_error
                ):
                    tells.append(TELL_GREEN)
                    out += green
                tell, nudge = quiet_nudge(changed, quiet_run, can_edit)
                escalated: Verdict | None = None
                if tell:
                    verdict = await ask_monitor(f"{quiet_run} steps in a row and no file changed.")
                    if verdict is None:
                        tells.append(tell)
                        out += nudge
                    elif verdict.verdict == "continue":
                        tells.append("monitor:continue")  # the lookups are expected: no nudge
                    elif verdict.verdict == "note":
                        tells.append("monitor:note")
                        out += f"\n[CHECK] {verdict.note}"
                    else:
                        tells.append("monitor:escalate")
                        escalated = verdict

                # The same check failed again after another edit (counted once per edit between)
                restored, red, check = repair.strike(tcmd, tout, reset_originals)
                out += restored

                # Record tool observation in SQLite (auto-chunks into FTS5)
                obs = self.store.add_observation(
                    session_id=session_id,
                    step=step,
                    cmd=cmd,
                    raw_output=out,
                )
                self.store.add_turn(
                    session_id=session_id,
                    step=step,
                    role="tool",
                    content=out,
                    obs_id=obs.id,
                    duration_ms=tool_duration_ms,
                    rule=",".join(tells),
                )
                if escalated is not None:
                    return monitor_handback(step, escalated.note)

                # Restart: continue from a fresh history that describes the state instead of
                # replaying the failed attempts.
                if red and repair.fail_runs.get(check, 0) >= RESTART_AFTER_FAILS:
                    if (handed := await get_unstuck(step, check, tout)) is not None:
                        return handed

            # Max steps reached without explicit `done`
            finished = await self._finished_by_harness(
                sandbox, verify_commands, repair.green_cmd, changed
            )
            if finished:
                self.store.update_session(session_id, status="COMPLETED", result=finished)
            else:
                # Out of steps without `done` is stuck too: hand back what is known (`send`
                # extends the budget) instead of failing
                answer = await final_answer(step_limit)
                text = await self._unfinished_result(
                    f"[STUCK: out of steps ({rec.max_steps}) without calling `done`.]",
                    sandbox,
                    verify_commands,
                    changes,
                )
                text = _with_answer(answer, text) if answer else text + reply_note()
                self.store.add_turn(
                    session_id=session_id,
                    step=step_limit,
                    role="tool",
                    content=f"[WAITING_INPUT] {text}",
                )
                self.store.update_session(
                    session_id,
                    status="WAITING_INPUT",
                    result=f"{text}\nRefine the request or give guidance, then send it again.",
                )
        except Exception as exc:
            cur = self.store.get_session(session_id)
            self.store.add_turn(
                session_id=session_id,
                step=cur.step_count if cur else 0,
                role="tool",
                content=traceback.format_exc()[-4000:],
                event_type="tool_error",
            )
            detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            self.store.update_session(
                session_id,
                status="FAILED",
                result=f"Worker error: {detail}",
            )

        final_rec = self.store.get_session(session_id)
        assert final_rec is not None
        return final_rec
