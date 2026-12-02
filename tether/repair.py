"""The repair loop around tests (AD-21, AD-24, AD-59, AD-60): reading test output and the
notes built from it. Pure functions; the session loop in `harness.py` calls them."""

from __future__ import annotations

import ast
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from tether.context import RESTART_AFTER_FAILS
from tether.trace import NEAR_PASS, failing_test_id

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


NO_COUNT = 1 << 30  # AD-59: the failing count of a red test run that reported none


@dataclass
class RepairLoop:
    """One session's state around its test runs, and the notes built from them (#173).

    The session loop calls `after_command` with what a command printed, `green_note` once it
    knows whether anything changed, and `strike` last; each returns the notes to append. It calls
    `on_change` when a command changed code and `start_over` after a restart.
    """

    last_test: str | None = None  # last test command, re-run after each edit (auto-test)
    test_size: int = 0  # most tests one run of a test command reported (AD-60)
    last_run: tuple[int, frozenset[str]] | None = None  # outcome of the last test run
    edited_since_run: bool = False  # a change since the last test run
    traced: set[frozenset[str]] = field(default_factory=set)  # failing sets shown with a trace
    # AD-21: a red check run counts only once the model changed a non-test file since the
    # session started or the last restart (a run on the untouched starting files does not)
    attempted: bool = False
    # AD-59: fewest failing tests since the start, the last restart or restore; a red run that
    # beats it is progress, not a strike toward a restart
    attempt_low: int | None = None
    attempt_size: int = 0  # tests in the largest run the low count was taken over
    # the run that failed fewest tests while passing most, and those files as they were then
    best: tuple[int, frozenset[str], dict[str, bytes]] | None = None
    fail_runs: dict[str, int] = field(default_factory=dict)  # red runs per check command
    stale: set[str] = field(default_factory=set)  # checks whose count waits for a new red run
    green_cmd: str | None = None  # last passing test run, cleared by any later change
    green_nudged: bool = False
    install_hinted: set[str] = field(default_factory=set)  # packages named once (AD-54)
    progressed: bool = False  # this step's test run failed fewer tests than any before

    def on_change(self) -> None:
        """A command changed the workspace: the last green run no longer stands."""
        self.green_cmd = None
        self.green_nudged = False
        self.stale.update(self.fail_runs)
        self.edited_since_run = True

    def start_over(self) -> None:
        """A restart or a restore: the counts toward the next restart begin again."""
        self.attempt_low, self.attempt_size = None, 0
        self.fail_runs.clear()
        self.stale.clear()

    def compare_with_best(self) -> None:
        """The files went back to the best version: the next [regression] note compares
        with that version's run (#398)."""
        if self.best and self.last_run:
            self.last_run = (self.last_run[0], self.best[1])
        else:
            self.last_run = None

    async def after_command(
        self,
        cmd: str,
        output: str,
        *,
        is_error: bool,
        quiet: bool,
        code_changed: bool,
        root: Path,
        originals: dict[str, bytes],
        bash: bool,
        run: Callable[[str], Awaitable[str]],
        trace: Callable[[str, frozenset[str]], Awaitable[str]],
    ) -> tuple[str, str, str]:
        """The notes after a command: the auto-test, failing test source, hints, regression and
        runtime trace. Returns (notes, test command, its output) for the later steps."""
        out = ""
        tcmd, tout = cmd, output  # the test run this step, if any
        self.progressed = False
        if is_test_cmd(cmd) and quiet:
            # AD-60: a run of fewer tests (one test picked out) is the model's probe, not
            # the suite: the auto-test keeps re-running the broadest command
            ran = run_outcome(output)
            if self.last_test is None or ran is None or ran[0] >= self.test_size:
                self.last_test = cmd.strip()
            self.test_size = max(self.test_size, ran[0] if ran else 0)
        elif self.last_test and code_changed and not is_error:
            # #173 (Aider's auto-test): run the tests after each edit, so a weak model
            # never types a second version blind (each rewrite costs it 30-100 s)
            tcmd, tout = self.last_test, await run(self.last_test)
            out += f"\n[auto-test] `{self.last_test}` after your edit:\n{tout}"
        if is_test_cmd(tcmd) and _TESTS_RED.search(tout) and not tests_green(tcmd, tout):
            out += failing_test_source(tout, root)
        out += import_hint(tout, root)  # AD-52
        if bash:
            out += install_hint(tout, root, self.install_hinted)
        if is_test_cmd(tcmd) and (outcome := run_outcome(tout)):
            if self.last_run:
                out += regression_note(self.last_run, outcome)
            # #173: after a change the same tests fail again, or only a few still fail:
            # show what the code did at runtime
            same = self.last_run is not None and outcome[1] and outcome[1] == self.last_run[1]
            n_failed = failing_count(tout, outcome[1])
            near = 0 < n_failed <= NEAR_PASS
            test_id = failing_test_id(tout)
            if (
                (same or near)
                and self.edited_since_run
                and outcome[1] not in self.traced
                and test_id
            ):
                self.traced.add(outcome[1])
                out += await trace(test_id, outcome[1])
            self.last_run = outcome
            self.edited_since_run = False
            if self.attempted and n_failed and outcome[0] >= self.attempt_size:
                # AD-59: only runs of the whole suite compare; a run of more tests than
                # before (an import error ran 1) makes the earlier low count no measure
                if outcome[0] > self.attempt_size and self.attempt_low is not None:
                    self.attempt_low = NO_COUNT
                self.attempt_size = outcome[0]
                self.progressed = self.attempt_low is not None and n_failed < self.attempt_low
                self.attempt_low = min(n_failed, self.attempt_low or n_failed)
            if outcome[0] > 2 * n_failed and (self.best is None or n_failed < self.best[0]):
                files = {
                    rel: (root / rel).read_bytes() for rel in originals if (root / rel).is_file()
                }
                self.best = (n_failed, outcome[1], files)
        return out, tcmd, tout

    def green_note(self, cmd: str, tcmd: str, tout: str, *, changed: bool, is_error: bool) -> str:
        """After a change, the first green run of the suite: the task may be done (#177)."""
        ran_now = run_outcome(tout) if is_test_cmd(tcmd) else None
        # AD-60: a green run of fewer tests than the suite (not the suite's own command
        # run again) is not the task done
        narrow = bool(ran_now and ran_now[0] < self.test_size and tcmd.strip() != self.last_test)
        if not (changed and not is_error and tests_green(tcmd, tout) and not narrow):
            return ""
        # only a run the model asked for is its own gate: an auto-test after a
        # later change must not re-arm the harness's "finished" verdict
        if tcmd == cmd:
            self.green_cmd = tcmd
        if self.green_nudged:
            return ""
        self.green_nudged = True
        return (
            "\n[NUDGE] Tests pass after your last change. If the task is complete "
            'call `act("done", stdin="...")` now.'
        )

    def strike(
        self, tcmd: str, tout: str, reset: Callable[[dict[str, bytes]], list[str]]
    ) -> tuple[str, bool, str]:
        """Count a red run of the same check after another edit (AD-21, AD-59); near a pass,
        put the best version back in place. Returns (note, red, check)."""
        check = tcmd.strip()
        red = bool(is_test_cmd(tcmd) and _TESTS_RED.search(tout) and not tests_green(tcmd, tout))
        if red and self.attempted and not run_outcome(tout) and self.attempt_low is None:
            # AD-59: a run that reports no count (a timeout, a crash on import) is the
            # worst result, so the first run that counts its failures after it is progress
            self.attempt_low = NO_COUNT
        if red and self.progressed:
            # AD-59: fewer tests fail than ever before in this attempt: not stuck, so the
            # count toward a restart starts over (book-store went 19 -> 15 -> restart)
            self.fail_runs[check] = 0
            self.stale.discard(check)
        if red and self.attempted and (check not in self.fail_runs or check in self.stale):
            self.fail_runs[check] = self.fail_runs.get(check, 0) + 1
            self.stale.discard(check)
        best = self.best
        if not (
            red
            and self.fail_runs.get(check, 0) >= RESTART_AFTER_FAILS
            and best
            and best[0] <= NEAR_PASS
        ):
            return "", red, check
        # #173: near a pass a restart wiped the history and paasio spent its last
        # ~100 s re-reading the tests; go back to the best version in place instead
        self.start_over()
        if not reset(best[2]):
            return "", red, check
        self.compare_with_best()
        return (
            (
                f"\n[RESTORED] Your last {RESTART_AFTER_FAILS} changes did not beat "
                "your best version, so its files are back. It failed only: "
                f"{', '.join(sorted(best[1])[:5])}. Fix those from there."
            ),
            red,
            check,
        )
