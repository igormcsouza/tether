"""Control Plane: Tether Harness, bounded agent loop, live SQLite inbox, and headless spawner."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import inspect
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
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
    restart_message,
)
from tether.decorator import ToolSpec, build_tool_spec
from tether.gates import precheck as gates_precheck
from tether.multiplexer import Multiplexer, normalize_cmd, split_cli
from tether.pipeline import Pipeline, load_pipeline, parse_pipeline_yaml, render_stage_goal
from tether.providers import ModelProvider, resolve_provider
from tether.providers.base import ModelResponse, ProviderError
from tether.providers.declarative import load_declared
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
    TELL_QUIET,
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
from tether.trace import NEAR_PASS, failing_test_id, runtime_trace, smallest_failing
from tether.unchanged import (
    ASKS_DELETE_RE,
    broken_by_command,
    restored_note,
    revert_notes,
    unchanged_note,
)
from tether.workspace import Tracker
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


def _text_only(provider: ModelProvider) -> dict[str, bool]:
    """`answer_only=True` for providers that take it (H1c); custom providers get the plain call."""
    params = inspect.signature(provider.generate).parameters
    return {"answer_only": True} if "answer_only" in params else {}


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


# Quiet nudge: completion hint after N consecutive read-only/verification steps following a
# change, repeated every QUIET_NUDGE_EVERY quiet steps (#132)
QUIET_NUDGE_STEPS = 6
QUIET_NUDGE_EVERY = 8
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


_TEST_CMD = re.compile(
    r"\b(pytest|unittest|go test|cargo test|npm (?:run )?test|make test|jest|mocha)\b"
)
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")


def is_test_cmd(cmd: str) -> bool:
    """A test-runner call. Words inside quotes or a heredoc body (a `python -c` probe that imports
    `unittest.mock`) are not the runner."""
    return bool(_TEST_CMD.search(_QUOTED.sub("''", cmd).split("\n", 1)[0]))


_TESTS_RED = re.compile(r"\[exit [1-9]\d*\]|\b(FAILED|FAIL|Error|Traceback)\b|\bfailed\b")
_TESTS_GREEN = re.compile(r"^OK\b|\b\d+ passed\b|^ok\s", re.M)


def tests_green(cmd: str, out: str) -> bool:
    """True when `cmd` is a test runner whose output reports success (#177)."""
    return bool(is_test_cmd(cmd) and _TESTS_GREEN.search(out) and not _TESTS_RED.search(out))


_TRACE_FRAME = re.compile(r'File "([^"]+)", line (\d+), in (\w+)')


def failing_test_source(out: str, root: Path) -> str:
    """Source of the failing test functions named in a traceback, inside `root` (#173)."""
    base = root.resolve()
    seen: set[tuple[str, str]] = set()
    parts: list[str] = []
    for raw, line_s, name in _TRACE_FRAME.findall(out):
        if not name.startswith("test") or not raw.endswith(".py"):
            continue
        path = Path(raw) if Path(raw).is_absolute() else root / raw
        resolved = path.resolve()
        if not resolved.is_relative_to(base) or (str(resolved), name) in seen:
            continue
        seen.add((str(resolved), name))
        try:
            text = resolved.read_text(encoding="utf-8")
            tree = ast.parse(text)
        except (OSError, SyntaxError, ValueError):
            continue
        lines = text.splitlines()
        line = int(line_s)
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            end = node.end_lineno or node.lineno
            if node.name != name or not node.lineno <= line <= end:
                continue
            if lines[node.lineno - 1].strip() in out:
                break
            body = "\n".join(lines[node.lineno - 1 : end])[:600]
            part = f"# {resolved.relative_to(base).as_posix()}:{node.lineno}\n{body}"
            if len(parts) < 3 and len("\n".join([*parts, part])) <= 1475:
                parts.append(part)
            break
    if not parts:
        return ""
    return "\n[failing test source]\n" + "\n".join(parts)


_MISSING_NAME = re.compile(
    r"cannot import name '(?P<n1>\w+)' from '(?P<m1>[\w.]+)'"
    r"|module '(?P<m2>[\w.]+)' has no attribute '(?P<n2>\w+)'"
)


def import_hint(out: str, root: Path) -> str:
    """Where a name an import cannot find is really defined in a workspace module (AD-52).

    qwen put constants inside a class, the tests imported them from the module, and it spent
    25 steps unable to see why (go-counting, full run b3f7d9d).
    """
    hit = _MISSING_NAME.search(out)
    if not hit:
        return ""
    name = hit["n1"] or hit["n2"]
    module = hit["m1"] or hit["m2"]
    path = (root / (module.replace(".", "/") + ".py")).resolve()
    if not path.is_relative_to(root.resolve()):
        return ""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return ""
    rel = path.relative_to(root.resolve()).as_posix()
    if any(_defines(node, name) for node in tree.body):
        return ""  # defined at the top: a stale cache or a circular import, not this note's job
    for scope in ast.walk(tree):
        if isinstance(scope, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            if any(_defines(node, name) for node in scope.body):
                kind = "class" if isinstance(scope, ast.ClassDef) else "def"
                return (
                    f"\n[hint] `{name}` is defined inside `{kind} {scope.name}` in {rel}, not at "
                    f"module level, so importing it from `{module}` fails. Define it at the top "
                    "level of the file."
                )
    return f"\n[hint] {rel} defines no top-level `{name}`; the importing code needs one."


_NO_MODULE = re.compile(r"No module named '(?P<m>[\w.]+)'")
_NO_PIP = re.compile(
    r"pip3?: command not found|No module named pip\b|externally-managed-environment"
    r"|ensurepip is disabled"
)
# import name -> package name, for the common cases where they differ
_PACKAGE_OF = {
    "yaml": "pyyaml", "cv2": "opencv-python", "PIL": "pillow", "bs4": "beautifulsoup4",
    "sklearn": "scikit-learn", "dateutil": "python-dateutil", "dotenv": "python-dotenv",
}  # fmt: skip


def install_hint(out: str, root: Path, shown: set[str]) -> str:
    """How to install a missing package without root: a workspace venv (once per package).

    pip task: the system Python had no pip and refused `ensurepip`, and qwen3.5:9b spent 13 steps
    on `pip`, `python3 -m pip`, `apt-get` and `ensurepip` before it found `uv venv`.
    """
    hit = _NO_MODULE.search(out)
    module = hit["m"].split(".")[0] if hit else ""
    if module and ((root / module).is_dir() or (root / f"{module}.py").is_file()):
        return ""  # a workspace module: an import path problem, not a missing package
    if not module and not _NO_PIP.search(out):
        return ""
    key = module or "<pip>"
    if key in shown:
        return ""
    shown.add(key)
    pkg = _PACKAGE_OF.get(module, module) or "<package>"
    venv = (
        f"`uv venv && uv pip install {pkg}`"
        if shutil.which("uv")
        else f"`python3 -m venv .venv && .venv/bin/pip install {pkg}`"
    )
    what = f"`{module}` is not installed" if module else "pip is not available here"
    return (
        f"\n[hint] {what}. Install it in a workspace venv, no root needed: {venv}, "
        "then run `.venv/bin/python`."
    )


def _defines(node: ast.stmt, name: str) -> bool:
    if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name == name
    if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return any(isinstance(n, ast.Name) and n.id == name for t in targets for n in ast.walk(t))
    if isinstance(node, ast.Import | ast.ImportFrom):
        return any((a.asname or a.name.split(".")[0]) == name for a in node.names)
    return False


_UNITTEST_RAN = re.compile(r"Ran (\d+) tests?")
_UNITTEST_FAIL = re.compile(r"^(?:FAIL|ERROR): (\w+) \(", re.M)
_PYTEST_COUNT = re.compile(r"(\d+) (?:passed|failed|errors?)\b")
_UNITTEST_SUMMARY = re.compile(r"^FAILED \(([^)]*)\)", re.M)
_PYTEST_FAIL = re.compile(r"^(?:FAILED|ERROR) \S*::(\w+)", re.M)


def run_outcome(out: str) -> tuple[int, frozenset[str]] | None:
    """Tests run and failing test names from a unittest or pytest summary, else None (#173)."""
    if ran := _UNITTEST_RAN.search(out):
        return int(ran.group(1)), frozenset(_UNITTEST_FAIL.findall(out))
    counts = _PYTEST_COUNT.findall(out)
    if not counts:
        return None
    return sum(map(int, counts)), frozenset(_PYTEST_FAIL.findall(out))


def failing_count(out: str, names: frozenset[str]) -> int:
    """Failing tests by the summary line (`FAILED (failures=1, errors=2)`, `3 failed`), so a run cut
    by `head` that names only a few still counts them all; at least `len(names)`."""
    if summary := _UNITTEST_SUMMARY.search(out):
        counts = re.findall(r"(?:failures|errors)=(\d+)", summary.group(1))
    else:
        counts = re.findall(r"(\d+) (?:failed|errors?)\b", out)
    return max(len(names), sum(map(int, counts)))


def regression_note(before: tuple[int, frozenset[str]], after: tuple[int, frozenset[str]]) -> str:
    """Note naming the tests the last change broke, when both runs are comparable (#173)."""
    if before[0] != after[0] or not (broke := sorted(after[1] - before[1])):
        return ""
    fixed = sorted(before[1] - after[1])

    def listed(names: list[str]) -> str:
        more = f" (+{len(names) - 5} more)" if len(names) > 5 else ""
        return ", ".join(names[:5]) + more

    note = (
        f"\n[regression] Your last change broke {len(broke)} test(s) that passed before: "
        f"{listed(broke)}"
    )
    if fixed:
        note += f"; now passing: {listed(fixed)}"
    return (note + ". Keep what worked.")[:400]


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
        max_steps: int = 15,
        max_tokens: int | None = None,
        max_context_tokens: int | None = None,
        fold_observations_after: int | None = None,
        provider: ModelProvider | None = None,
        skill_search_dirs: list[str | Path] | None = None,
        worker_spawner: Callable[[str], int | None] | None = None,
        output_schema: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        worktree: bool = False,
        worktree_from: str | None = None,
        setup: str | None = None,
        allow_unsandboxed: bool = False,
    ) -> None:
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
        self.max_steps = max_steps
        self.worktree = worktree
        self.worktree_from = worktree_from
        self.setup = setup
        self.max_tokens = max_tokens
        self.max_verify_failures = max_verify_failures
        declared: dict[str, Any] = {}
        try:
            declared = load_declared().get(self.model.split("/")[0], {})
        except ValueError:
            declared = {}
        self.max_context_tokens: int = int(
            max_context_tokens or declared.get("context_tokens") or DEFAULT_CONTEXT_TOKENS
        )
        # No explicit K (flag, providers.yaml or MCP): fold only as far as the window needs (#205).
        explicit_fold = (
            fold_observations_after
            if fold_observations_after is not None
            else declared.get("fold_after")
        )
        self.auto_fold = explicit_fold is None
        self.fold_observations_after: int = int(explicit_fold) if explicit_fold is not None else 2
        if self.fold_observations_after < 1:
            raise ValueError(
                f"--fold-after must be a positive integer (got {self.fold_observations_after})."
            )
        self._provider = provider
        self.skill_loader = SkillLoader(search_dirs=skill_search_dirs)
        self._worker_spawner = worker_spawner
        self.output_schema = output_schema
        self.params = dict(params or {})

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
                num_ctx=self.max_context_tokens,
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
        assembler = ContextAssembler(
            fold_after_turns=self.fold_observations_after,
            auto_fold=self.auto_fold,
            max_context_tokens=self.max_context_tokens,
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
        last_action_sig: tuple[str, str | None] | None = None
        action_history: list[tuple[str, str | None]] = []
        consecutive_verify_failures = 0
        warned_overflow = False

        # Stall guard state: warnings since the last change, reads of one file in a row
        stalls = 0
        pointed: set[str] = set()
        read_file: str | None = None
        read_run = 0
        loop_run = 0

        # Quiet nudge state
        changed = False
        changes: list[str] = []
        wrote: dict[str, None] = {}  # files the session created or changed, in order
        green_cmd: str | None = None  # last passing test run, cleared by any later change
        green_nudged = False
        empty_streak = 0  # consecutive empty model replies (#135)
        last_run: tuple[int, frozenset[str]] | None = None  # outcome of the last test run
        edited_since_run = False  # a change since the last test run
        traced: set[frozenset[str]] = set()  # failing sets already shown with a runtime trace
        last_test: str | None = None  # last test command, re-run by the harness after each edit
        test_size = 0  # most tests one run of a test command reported (AD-60)
        wrapped_up = False  # one last "finish now" turn before a stall ends the session
        # AD-56: the turn after a wrap-up that follows a change is answer-only. qwen3.5:9b, its
        # file written, thought "the task is complete" and still repeated its read (0-2 of 6
        # replays called `done` for 4 message variants); with no tools it wrote `done` 4 of 4
        answer_turn = False
        # Restart state: failing check runs per command (counted once per edit in between)
        fail_runs: dict[str, int] = {}
        stale: set[str] = set()
        read_counts: Counter[str] = Counter()
        restarts = 0
        originals: dict[str, bytes] = {}  # existing files as they were before the model wrote them
        created_here: set[str] = set()  # files this session made: they have no original
        # H2: the files before and after each command say what it changed, not its text
        tracker = Tracker(sandbox.workspace_root, ignore=str(self.store.db_path))
        tracker.scan()
        # the run that failed fewest tests while passing most, and those files as they were then
        best: tuple[int, frozenset[str], dict[str, bytes]] | None = None
        # AD-59: fewest failing tests since the session start or the last restart or restore; a
        # red run that beats it is progress, not a strike toward a restart
        attempt_low: int | None = None
        attempt_size = 0  # tests in the largest run the low count was taken over
        # AD-21: a red check run counts only once the model has changed a non-test file since
        # the session started or the last restart (a run on the untouched starting files does not)
        attempted = False
        quiet_run = 0
        # A session with neither bash nor edit can only look things up: its nudges say so
        can_edit = "bash" in mux.tool_names or "edit" in mux.tool_names
        install_hinted: set[str] = set()  # packages the install hint named (once each)
        last_reply = ""  # the model's last plain-text answer, never confirmed with `done`

        def reply_note() -> str:
            if not last_reply:
                return ""
            return (
                "\n\nThe model's last reply, never confirmed with `done`:\n"
                + last_reply[:KEPT_REPLY_CHARS]
            )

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
                        messages, [ACT_TOOL_SCHEMA], **_text_only(provider)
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
            nonlocal restarts, last_action_sig, read_file, read_run, loop_run, stalls, attempted
            nonlocal attempt_low, attempt_size, last_run
            handback = restarts if restarts >= MAX_RESTARTS else 0
            tried = describe_attempts(
                list(modified_files(sandbox.workspace_root, rec.created_at)),
                changes,
                read_counts,
                check,
                fail_runs.get(check or "", 0),
            )
            # #173: the same check kept failing: set the attempt aside and go back to the best
            # version so far (AD-21), or to the files as they were when there is none. A fresh
            # start (Olausson et al., ICLR 2024) beats repairing a wrong one on weak models; a
            # best version beats a fresh start more often. Files the model created stay as they
            # are. (A near pass never gets here: it goes back to its best version in place.)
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
                    sorted(best[1])[:5] if best else sorted(last_run[1])[:5] if last_run else None
                ),
                best_failed=best[0] if best and fresh else None,
            )
            if fresh:  # the next [regression] note compares with the files now in place
                last_run = (last_run[0], best[1]) if best and last_run else None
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
            attempted = False
            attempt_low, attempt_size = None, 0
            fail_runs.clear()
            stale.clear()
            read_counts.clear()
            action_history.clear()
            last_action_sig = None
            read_file, read_run, loop_run, stalls = None, 0, 0, 0
            return None

        try:
            for step in range(step_start + 1, step_limit + 1):
                # 1. Poll SQLite inbox before each reasoning step
                inbox_msgs = self.store.consume_inbox(session_id)
                if inbox_msgs:
                    last_action_sig = None
                    action_history.clear()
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
                        f"--context-tokens {self.max_context_tokens} (goal, system prompt and "
                        "the latest step alone do not fit); raise the budget.",
                        file=sys.stderr,
                    )
                t_llm_start = time.perf_counter()
                for outage in range(OUTAGE_RETRIES + 1):
                    try:
                        resp = await provider.generate(
                            messages,
                            [ACT_TOOL_SCHEMA],
                            **(_text_only(provider) if answer_turn else {}),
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
                action_sig = (cmd.strip(), stdin)
                is_loop_stall = action_sig == last_action_sig and not is_done_call(cmd)
                cycle = (
                    None
                    if is_loop_stall or is_done_call(cmd)
                    else detect_cycle([*action_history, action_sig])
                )

                target = read_target(cmd) if not (is_loop_stall or cycle) else None
                if target is None or target != read_file:
                    read_file, read_run = target, 0
                read_run += 1 if target else 0
                read_counts.update([target] if target else [])
                range_stall = bool(target) and read_run >= RANGE_STALL_READS
                # AD-50: a bare echo runs, but counts as a stall like a repeat
                echo_only = is_bare_echo(cmd) and not (is_loop_stall or cycle or range_stall)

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
                        if is_loop_stall or echo_only
                        else "cycle_stall"
                        if cycle or range_stall
                        else "ok"
                    ),
                )

                if is_loop_stall or cycle or range_stall or echo_only:
                    stalls += 1
                    if stalls >= STALL_ABORT:
                        # A model that fixed the task and then only repeats its check has
                        # finished: if every verify gate passes after a change, say so (#163)
                        finished = await self._finished_by_harness(
                            sandbox, verify_commands, green_cmd, changed
                        )
                        if not finished and not wrapped_up:
                            # Work that keeps re-reading (a review, a plan, a file it already
                            # wrote) gets one more turn to deliver instead of ending empty
                            wrapped_up, stalls = True, STALL_ABORT - 1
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
                if range_stall:
                    read_run = max(0, RANGE_STALL_READS - 2)  # repeat offenders: warn every 2nd
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=(
                            f"[CYCLE DETECTED] {RANGE_STALL_READS} reads of `{target}` in a row "
                            "without editing. Stop exploring: make your edit now (a whole-file "
                            '`edit write` is fine), or call `act("done", stdin="...")`.'
                        ),
                    )
                    continue
                if is_loop_stall:
                    loop_run += 1
                    if wrote:
                        # collect task: "write the file the task asked for" after it was written
                        # sent qwen3.5:9b back to re-read it (0 of 6 replays called `done`, 3 of 6
                        # with the files named)
                        written = ", ".join(list(wrote)[-3:])
                        stall_msg = (
                            f"[LOOP DETECTED] You just ran `{cmd.strip()}` again and its output is "
                            f"the same. You already wrote {written}. If that is what the task "
                            'asked for, finish now: act("done", stdin="<one-line summary>"). If '
                            "something is missing, change the file; reading it again changes "
                            "nothing."
                        )
                    elif loop_run == 1:
                        stall_msg = (
                            f"[LOOP DETECTED] You just ran `{cmd.strip()}` with identical input "
                            "in the previous step. Do not repeat it: use the output above, then "
                            "do what the task asked (write or edit the file) or call "
                            '`act("done", stdin="...")` to finish.'
                        )
                    else:
                        stall_msg = (
                            "[LOOP DETECTED] You already have this output above. Use it now: "
                            "write the file the task asked for or make the next edit, then call "
                            f'`act("done", stdin="...")`. Repeating `{cmd.strip()}` changes '
                            "nothing."
                        )
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=stall_msg,
                    )
                    continue
                if cycle:
                    action_history.clear()
                    cycle_msg = (
                        f"[CYCLE DETECTED] You are repeating the commands "
                        f"{' -> '.join(f'`{c}`' for c in cycle)} "
                        "and the output/file may not have changed. Stop: re-read the last output, "
                        "change your approach (for example a different pattern or a whole-file "
                        'edit), or call `act("done", stdin="...")`.'
                    )
                    self.store.add_turn(
                        session_id=session_id,
                        step=step,
                        role="tool",
                        content=cycle_msg,
                    )
                    continue
                last_action_sig = action_sig
                loop_run = 0
                action_history.append(action_sig)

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
                    attempted = True  # AD-21: code changed, so a red run after it is an attempt
                if was_refused and not is_quiet(cmd):
                    pass  # refused: nothing ran, so neither a quiet step nor a change (#318)
                elif not made:
                    quiet_run += 1
                else:
                    changed = True
                    changes.append(cmd)
                    wrote.update(dict.fromkeys((*delta.created, *delta.modified)))
                    quiet_run = 0
                    stalls = 0
                    green_cmd = None
                    green_nudged = False
                    stale.update(fail_runs)
                    edited_since_run = True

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
                # F5: a command that left a Python file unparsable is undone first, so the
                # auto-test and the notes below see the file as it was before the command
                root = Path(sandbox.workspace_root)
                prior = {
                    rel: old for rel in delta.modified if (old := tracker.old(rel)) is not None
                }
                broken = broken_by_command(cmd, prior, root)
                for rel, old, _ in broken:
                    (root / rel).write_bytes(old)
                # the write-back is the harness's, not the model's: the next step must not count it
                tracker.refresh([rel for rel, _, _ in broken])
                out += revert_notes(broken)
                # #350: files that were here before the session and that this command deleted
                # come back, unless the goal asks to delete, move or clean things up
                lost = [r for r in delta.deleted if r in originals and r not in created_here]
                if lost and not ASKS_DELETE_RE.search(rec.goal or ""):
                    for rel in lost:
                        (root / rel).parent.mkdir(parents=True, exist_ok=True)
                        (root / rel).write_bytes(originals[rel])
                    tracker.refresh(lost)
                    out += restored_note(lost)
                tcmd, tout = cmd, dispatch.output  # the test run this step, if any
                progressed = False  # this step's test run failed fewer tests than any before
                if is_test_cmd(cmd) and is_quiet(cmd):
                    # AD-60: a run of fewer tests (one test picked out) is the model's probe, not
                    # the suite: the auto-test keeps re-running the broadest command
                    ran = run_outcome(dispatch.output)
                    if last_test is None or ran is None or ran[0] >= test_size:
                        last_test = cmd.strip()
                    test_size = max(test_size, ran[0] if ran else 0)
                elif (
                    last_test
                    and any(not _is_test_file(rel) for rel in (*delta.created, *delta.modified))
                    and not dispatch.is_error
                ):
                    # #173 (Aider's auto-test): run the tests after each edit, so a weak model
                    # never types a second version blind (each rewrite costs it 30-100 s)
                    tcmd, tout = last_test, (await mux.execute(last_test)).output
                    out += f"\n[auto-test] `{last_test}` after your edit:\n{tout}"
                if is_test_cmd(tcmd) and _TESTS_RED.search(tout) and not tests_green(tcmd, tout):
                    out += failing_test_source(tout, Path(sandbox.workspace_root))
                out += import_hint(tout, Path(sandbox.workspace_root))  # AD-52
                if "bash" in mux.tool_names:
                    out += install_hint(tout, Path(sandbox.workspace_root), install_hinted)
                if is_test_cmd(tcmd) and (outcome := run_outcome(tout)):
                    if last_run:
                        out += regression_note(last_run, outcome)
                    # #173: after a change the same tests fail again, or only a few still fail:
                    # show what the code did at runtime
                    same = last_run is not None and outcome[1] and outcome[1] == last_run[1]
                    n_failed = failing_count(tout, outcome[1])
                    near = 0 < n_failed <= NEAR_PASS
                    test_id = failing_test_id(tout)
                    if (same or near) and edited_since_run and outcome[1] not in traced and test_id:
                        traced.add(outcome[1])
                        root = Path(sandbox.workspace_root)
                        smallest = smallest_failing(test_id, outcome[1], root)
                        out += await runtime_trace(sandbox, smallest)
                    last_run = outcome
                    edited_since_run = False
                    if attempted and n_failed and outcome[0] >= attempt_size:
                        # AD-59: only runs of the whole suite compare; a run of more tests than
                        # before (an import error ran 1) makes the earlier low count no measure
                        if outcome[0] > attempt_size and attempt_low is not None:
                            attempt_low = NO_COUNT
                        attempt_size = outcome[0]
                        progressed = attempt_low is not None and n_failed < attempt_low
                        attempt_low = min(n_failed, attempt_low or n_failed)
                    if outcome[0] > 2 * n_failed and (best is None or n_failed < best[0]):
                        root = Path(sandbox.workspace_root)
                        files = {
                            rel: (root / rel).read_bytes()
                            for rel in originals
                            if (root / rel).is_file()
                        }
                        best = (n_failed, outcome[1], files)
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
                ran_now = run_outcome(tout) if is_test_cmd(tcmd) else None
                # AD-60: a green run of fewer tests than the suite (not the suite's own command
                # run again) is not the task done
                narrow = bool(ran_now and ran_now[0] < test_size and tcmd.strip() != last_test)
                if changed and not dispatch.is_error and tests_green(tcmd, tout) and not narrow:
                    # only a run the model asked for is its own gate: an auto-test after a
                    # later change must not re-arm the harness's "finished" verdict
                    if tcmd == cmd:
                        green_cmd = tcmd
                    if not green_nudged:
                        tells.append(TELL_GREEN)
                        out += (
                            "\n[NUDGE] Tests pass after your last change. If the task is complete "
                            'call `act("done", stdin="...")` now.'
                        )
                        green_nudged = True
                # Nudge after QUIET_NUDGE_STEPS quiet steps following a change, then every
                # QUIET_NUDGE_EVERY more while the model keeps only reading or verifying
                if (
                    changed
                    and quiet_run >= QUIET_NUDGE_STEPS
                    and (quiet_run - QUIET_NUDGE_STEPS) % QUIET_NUDGE_EVERY == 0
                ):
                    tells.append(TELL_QUIET)
                    out += (
                        f"\n[NUDGE] No file changes for {quiet_run} steps. If the task is "
                        "complete call `done`; otherwise make your next edit."
                    )
                elif (
                    not changed
                    and quiet_run >= EXPLORE_NUDGE_STEPS
                    and (quiet_run - EXPLORE_NUDGE_STEPS) % EXPLORE_NUDGE_EVERY == 0
                ):
                    tells.append(TELL_EXPLORE)
                    if can_edit:
                        out += (
                            f"\n[NUDGE] No file changes in {quiet_run} steps. Make your edit now, "
                            "or call `done` with what you found."
                        )
                    else:
                        out += (
                            f"\n[NUDGE] {quiet_run} lookups and no answer yet. Call `done` with "
                            "what you found, or do one more lookup."
                        )

                # The same check failed again after another edit (counted once per edit between)
                check = tcmd.strip()
                red = bool(
                    is_test_cmd(tcmd) and _TESTS_RED.search(tout) and not tests_green(tcmd, tout)
                )
                if red and attempted and not run_outcome(tout) and attempt_low is None:
                    # AD-59: a run that reports no count (a timeout, a crash on import) is the
                    # worst result, so the first run that counts its failures after it is progress
                    attempt_low = NO_COUNT
                if red and progressed:
                    # AD-59: fewer tests fail than ever before in this attempt: not stuck, so the
                    # count toward a restart starts over (book-store went 19 -> 15 -> restart)
                    fail_runs[check] = 0
                    stale.discard(check)
                if red and attempted and (check not in fail_runs or check in stale):
                    fail_runs[check] = fail_runs.get(check, 0) + 1
                    stale.discard(check)
                if (
                    red
                    and fail_runs.get(check, 0) >= RESTART_AFTER_FAILS
                    and best
                    and best[0] <= NEAR_PASS
                ):
                    # #173: near a pass a restart wiped the history and paasio spent its last
                    # ~100 s re-reading the tests; go back to the best version in place instead
                    fail_runs.clear()
                    stale.clear()
                    attempt_low, attempt_size = None, 0
                    if reset_originals(best[2]):
                        # the next [regression] note compares with the version now in place
                        last_run = (last_run[0], best[1]) if last_run else None
                        out += (
                            f"\n[RESTORED] Your last {RESTART_AFTER_FAILS} changes did not beat "
                            "your best version, so its files are back. It failed only: "
                            f"{', '.join(sorted(best[1])[:5])}. Fix those from there."
                        )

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

                # Restart: continue from a fresh history that describes the state instead of
                # replaying the failed attempts.
                if red and fail_runs.get(check, 0) >= RESTART_AFTER_FAILS:
                    if (handed := await get_unstuck(step, check, tout)) is not None:
                        return handed

            # Max steps reached without explicit `done`
            finished = await self._finished_by_harness(sandbox, verify_commands, green_cmd, changed)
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
