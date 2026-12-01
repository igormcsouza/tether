"""Restart after repeated failing check runs: a fresh history that describes, never replays."""

from __future__ import annotations

import os
import time
from collections import Counter
from pathlib import Path

from tests.conftest import FakeScriptedProvider
from tether import ActionCall, Harness, ModelResponse
from tether.context import (
    RESTART_MAX_CHARS,
    after_restart,
    describe_attempts,
    modified_files,
    restart_message,
)
from tether.harness import failing_count
from tether.sandbox import SandboxPolicy
from tether.store import TurnRecord


def _turn(i: int, event: str = "ok", role: str = "assistant") -> TurnRecord:
    return TurnRecord(i, "s", i, role, f"t{i}", None, None, None, 0.0, event_type=event)


def test_after_restart_keeps_only_the_latest_restart_and_what_follows() -> None:
    turns = [_turn(1), _turn(2, "restart", "user"), _turn(3), _turn(4, "restart", "user"), _turn(5)]
    assert [t.id for t in after_restart(turns)] == [4, 5]
    plain = [_turn(1), _turn(2)]
    assert after_restart(plain) is plain


def test_modified_files_returns_only_files_written_during_the_session(tmp_path: Path) -> None:
    old = tmp_path / "test_x.py"
    old.write_text("old", encoding="utf-8")
    past = time.time() - 100
    os.utime(old, (past, past))
    (tmp_path / "x.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00")  # not text: skipped
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "x.pyc").write_bytes(b"\x00")
    (tmp_path / ".tether").mkdir()
    (tmp_path / ".tether" / "db").write_text("secret", encoding="utf-8")
    assert modified_files(tmp_path, since=time.time() - 50) == {"x.py": "print(1)\n"}


def test_restart_message_describes_and_is_bounded() -> None:
    msg = restart_message(
        step=14,
        check_cmd="python3 -m unittest",
        failing_output="E" * 5000 + "\nFAILED (errors=3)\n[exit 1]",
        files={"bowling.py": "x = 1\n" * 3000},
        tried=["bowling.py changed 2 times", "bowling_test.py read 8 times"],
    )
    assert msg.startswith("[RESTART at step 14")
    assert "FAILED (errors=3)" in msg and "x = 1" in msg and "python3 -m unittest" in msg
    assert "bowling_test.py read 8 times" in msg
    assert len(msg) <= RESTART_MAX_CHARS


def test_describe_attempts_counts_without_quoting_commands() -> None:
    tried = describe_attempts(
        ["a.py", "b.py"],
        ["edit write a.py", "cat > a.py <<EOF"],
        Counter({"t.py": 8, "u.py": 1}),
        "pytest -q",
        3,
    )
    assert tried == [
        "a.py changed 2 times",
        "t.py read 8 times",
        "`pytest -q` run 3 times with a failing result each time",
    ]


def _script(cmds: list[tuple[str, str | None]]) -> list[ModelResponse]:
    steps = [ModelResponse(content="", action=ActionCall(cmd=c, stdin=s)) for c, s in cmds]
    return [*steps, ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok"))]


async def test_third_failing_check_after_edits_restarts_with_a_fresh_history(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_t.py").write_text(
        "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n"
        "    def test_x(self):\n        self.assertEqual(a.X, 2)\n",
        encoding="utf-8",
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [  # after the first run the harness re-runs the tests after each edit
        ("edit write a.py", "X = 1  # MARKER_FIRST\n"),
        run,
        ("edit write a.py", "X = 3\n"),
        ("edit write a.py", "X = 4  # LATEST\n"),
        ("edit write a.py", "X = 5\n"),
        ("edit write a.py", "X = 6\n"),
    ]
    provider = FakeScriptedProvider(_script(cmds))
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit", "bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=provider,
        max_steps=20,
    )
    session = await harness.run("make the test pass")
    turns = harness.store.get_turns(session.id)
    restarts = [t for t in turns if t.event_type == "restart"]
    assert len(restarts) == 1  # capped at one per session
    body = restarts[0].content
    assert "X = 4  # LATEST" in body and "AssertionError" in body
    assert "a.py changed 3 times" in body
    assert "MARKER_FIRST" not in body
    # the call after the restart sees the restart message and none of the earlier steps
    after = "\n".join(str(m.get("content")) for m in provider.recorded_calls[4])
    assert "[RESTART at step 4" in after and "MARKER_FIRST" not in after
    # before it, the full history was still replayed
    before = "\n".join(str(m.get("content")) for m in provider.recorded_calls[3])
    assert "MARKER_FIRST" in before


async def test_a_failing_check_restart_starts_fresh_from_the_original_files(
    tmp_path: Path,
) -> None:
    """Olausson et al. (ICLR 2024): for weak models a fresh attempt beats repairing a wrong one."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("X = 0  # STUB\n", encoding="utf-8")
    (ws / "test_t.py").write_text(
        "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n"
        "    def test_x(self):\n        self.assertEqual(a.X, 2)\n",
        encoding="utf-8",
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [c for i in range(3) for c in (("edit write a.py", f"X = {i + 3}  # TRY\n"), run)]
    provider = FakeScriptedProvider(_script(cmds))
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit", "bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=provider,
        max_steps=20,
    )
    session = await harness.run("make the test pass")
    assert (ws / "a.py").read_text(
        encoding="utf-8"
    ) == "X = 0  # STUB\n"  # the attempt is set aside
    body = next(t for t in harness.store.get_turns(session.id) if t.event_type == "restart").content
    assert body.startswith("[RESTART at step 5 with a fresh start.") and "a.py" in body
    assert "# STUB" in body and "test_x" in body and "different approach" in body
    assert "# TRY" not in body  # nothing of the failed attempt for the model to copy


async def test_a_near_pass_goes_back_to_that_version_in_place(tmp_path: Path) -> None:
    """paasio: the first write passed 24 of 25, 3 failed fixes later the restart reset the stub;
    a restart back to the best version then wiped the history and the model re-read the tests
    until the wall cap, so the files go back in place and the history stays."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("X = 0  # STUB\n", encoding="utf-8")
    past = time.time() - 100
    os.utime(ws / "a.py", (past, past))
    tests = "".join(
        f"    def test_{n}(self):\n        self.assertEqual(a.{n.upper()}, 1)\n" for n in "uvwx"
    )
    (ws / "test_t.py").write_text(
        f"import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n{tests}", encoding="utf-8"
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    best = "U = V = W = 1  # BEST\n"
    tries = [best, "U = V = W = 1\nX = 2  # WORSE\n", "U = V = 1  # WORST\n"]
    cmds = [c for body in tries for c in (("edit write a.py", body), run)]
    provider = FakeScriptedProvider(_script(cmds))
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit", "bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=provider,
        max_steps=20,
    )
    session = await harness.run("make the tests pass")
    assert session.status == "COMPLETED"  # the session goes on after the restore
    assert (ws / "a.py").read_text(encoding="utf-8") == best
    turns = harness.store.get_turns(session.id)
    assert not [t for t in turns if t.event_type == "restart"]
    note = next(t.content for t in turns if "[RESTORED]" in t.content)
    assert "best version" in note and "test_x" in note


async def test_after_a_restore_the_regression_note_compares_with_the_restored_version(
    tmp_path: Path,
) -> None:
    """6 of 12 first `[regression]` notes after a `[RESTORED]` (v0.3.13/14 runs) blamed the next
    change for a test the restored version already failed: the note compared with the run
    before the restore."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("X = 0  # STUB\n", encoding="utf-8")
    past = time.time() - 100
    os.utime(ws / "a.py", (past, past))
    tests = "".join(
        f"    def test_{n}(self):\n        self.assertEqual(a.{n.upper()}, 1)\n" for n in "uvwx"
    )
    (ws / "test_t.py").write_text(
        f"import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n{tests}", encoding="utf-8"
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    best = "U = V = W = 1  # BEST\n"  # fails test_x
    tries = [best, "V = W = X = 1  # A\n", "V = W = X = 1  # B\n"]  # fail test_u
    cmds = [c for body in tries for c in (("edit write a.py", body), run)]
    cmds += [("edit write a.py", "U = V = W = 1\nX = 0  # NEXT\n"), run]  # fails test_x again
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit", "bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=FakeScriptedProvider(_script(cmds)),
        max_steps=20,
    )
    session = await harness.run("make the tests pass")
    turns = harness.store.get_turns(session.id)
    restored = next(i for i, t in enumerate(turns) if "[RESTORED]" in (t.content or ""))
    after = "".join(t.content or "" for t in turns[restored + 1 :])
    assert "[regression]" not in after  # test_x failed in the restored version too


def test_failing_count_reads_the_summary_when_names_are_cut() -> None:
    """paasio run cut by `| head -50` named 3 of 12 errors; the best version was misjudged."""
    names = frozenset({"test_a", "test_b"})
    assert failing_count("EEEE.\n...\nRan 5 tests\n\nFAILED (failures=1, errors=3)\n", names) == 4
    assert failing_count("FAILED x.py::test_a\n= 2 failed, 1 error, 4 passed =", names) == 3
    assert failing_count("Ran 5 tests\nOK\n", names) == 2


async def test_a_check_that_keeps_failing_without_edits_does_not_restart(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_t.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_x(self):\n"
        "        self.fail('no')\n",
        encoding="utf-8",
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    provider = FakeScriptedProvider(_script([run, run, run, run]))
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=provider,
        max_steps=20,
    )
    session = await harness.run("go")
    assert not [t for t in harness.store.get_turns(session.id) if t.event_type == "restart"]


async def test_a_check_that_still_fails_after_every_restart_is_handed_back(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "test_t.py").write_text(
        "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n"
        "    def test_x(self):\n        self.assertEqual(a.X, 2)\n",
        encoding="utf-8",
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [c for i in range(9) for c in (("edit write a.py", f"X = {i + 10}\n"), run)]
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit", "bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=FakeScriptedProvider(_script(cmds)),
        max_steps=40,
    )
    session = await harness.run("make the test pass")
    assert session.status == "WAITING_INPUT"
    # The final-answer turn may put its answer first, so the stuck summary is contained, not leading
    # a run with no edit since the last restart does not count (AD-21): each cycle is 3 edits
    assert "[STUCK at step 17 after 2 restarts" in (session.result or "")
    assert "X = 18" in (session.result or "") and "AssertionError" in (session.result or "")
    turns = harness.store.get_turns(session.id)
    assert [t.event_type for t in turns].count("restart") == 2


# AD-21: a restart after the same tests keep failing goes back to the best version so far, and a
# red run before any change of a code file does not count as a failed attempt.
_FOURTEEN = "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n" + "".join(
    f"    def test_{n}(self):\n        self.assertEqual(a.v{n}, 1)\n" for n in range(14)
)


def _module(passing: set[int]) -> str:
    # the comment's length differs per version: same-size rewrites in one second would leave
    # Python's .pyc cache stale
    lines = [f"v{n} = {1 if n in passing else 0}\n" for n in range(14)]
    return "".join(lines) + f"# {'x' * (14 - len(passing))}\n"


def _run_scripted(tmp_path: Path, ws: Path, cmds: list[tuple[str, str | None]]) -> tuple:
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit", "bash"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=FakeScriptedProvider(_script(cmds)),
        max_steps=20,
    )
    return harness, harness.run("make the tests pass")


async def test_a_restart_goes_back_to_the_best_version_so_far(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text(_module(set()), encoding="utf-8")
    (ws / "test_t.py").write_text(_FOURTEEN, encoding="utf-8")
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    best = _module(set(range(10)))  # 4 of 14 fail: a best version (more than 3 fail)
    cmds = [
        run,
        ("edit write a.py", best),
        ("edit write a.py", _module(set(range(6)))),  # worse: 8 fail
        # 11 fail: the third failing check (a content the file had before is a quiet step, AD-50)
        ("edit write a.py", _module({0, 1, 2})),
        ("done", "ok"),
    ]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    assert session.status == "COMPLETED"
    assert (ws / "a.py").read_text(encoding="utf-8") == best
    body = next(t for t in harness.store.get_turns(session.id) if t.event_type == "restart").content
    assert body.startswith(
        "[RESTART at step 4 from your best version. Your last approach kept failing the same "
        "tests, so it was set aside: a.py are back to your best version so far "
        "(it failed 4 tests).]"
    )
    assert "test_10" in body and "test_13" in body  # the best version's failing tests
    assert "Last result of" not in body
    assert "Start from this version: read it, then fix only the tests it still fails." in body
    assert "different approach" not in body and "do not rebuild" not in body


async def test_a_restart_without_a_best_version_starts_fresh(tmp_path: Path) -> None:
    """No run passes more than it fails, so there is no best version: the fresh start is kept."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("X = 0  # STUB\n", encoding="utf-8")
    (ws / "test_t.py").write_text(
        "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n"
        "    def test_x(self):\n        self.assertEqual(a.X, 2)\n",
        encoding="utf-8",
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [run, ("edit write a.py", "X = 3\n"), ("edit write a.py", "X = 4\n")]
    cmds += [("edit write a.py", "X = 5\n"), ("done", "ok")]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    assert (ws / "a.py").read_text(encoding="utf-8") == "X = 0  # STUB\n"
    body = next(t for t in harness.store.get_turns(session.id) if t.event_type == "restart").content
    assert body.startswith("[RESTART at step 4 with a fresh start. Your last approach")
    assert "a.py are back to how they started." in body and "test_x" in body


async def test_a_red_run_before_any_change_does_not_count(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("X = 0  # STUB\n", encoding="utf-8")
    (ws / "test_t.py").write_text(
        "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n"
        "    def test_x(self):\n        self.assertEqual(a.X, 2)\n",
        encoding="utf-8",
    )
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    # the stub run is red but untouched: with the two failing edits after it there is no restart
    cmds = [run, ("edit write a.py", "X = 3\n"), ("edit write a.py", "X = 4\n")]
    cmds += [("edit write a.py", "X = 5\n"), ("done", "ok")]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    restarts = [t for t in harness.store.get_turns(session.id) if t.event_type == "restart"]
    assert len(restarts) == 1
    assert restarts[0].content.startswith("[RESTART at step 4 ")  # the third failing edit


async def test_a_best_version_recorded_before_any_edit_resets_to_the_start(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    starting = _module(set(range(10)))  # the starting files already pass 10 of 14
    (ws / "a.py").write_text(starting, encoding="utf-8")
    (ws / "test_t.py").write_text(_FOURTEEN, encoding="utf-8")
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [
        run,
        ("edit write a.py", _module({0})),
        ("edit write a.py", _module(set())),
        # new content each time (a revisit is a quiet step), never fewer failing than the
        # first (AD-59: that would be progress)
        ("edit write a.py", _module({1})),
        ("done", "ok"),
    ]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    assert (ws / "a.py").read_text(encoding="utf-8") == starting
    body = next(t for t in harness.store.get_turns(session.id) if t.event_type == "restart").content
    assert body.startswith("[RESTART at step 4 from your best version.")
    assert "(it failed 4 tests)" in body


async def test_red_runs_that_keep_failing_fewer_tests_do_not_restart(tmp_path: Path) -> None:
    """AD-59: book-store went 19 -> 19 -> 15 failing and was reset to the stub; progress is not
    being stuck, so a run that fails fewer tests than any before it starts the count over."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text(_module(set()), encoding="utf-8")
    (ws / "test_t.py").write_text(_FOURTEEN, encoding="utf-8")
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [
        ("edit write a.py", _module({0})),  # 13 fail
        run,
        ("edit write a.py", _module({0, 1})),  # 12 fail: progress
        ("edit write a.py", _module({0, 1, 2})),  # 11 fail: progress
        ("edit write a.py", _module({0, 1, 2, 3})),  # 10 fail: progress
        ("edit write a.py", _module({0, 1, 2, 3, 4})),  # 9 fail: progress
        ("done", "ok"),
    ]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    events = [t.event_type for t in harness.store.get_turns(session.id)]
    assert "restart" not in events
    assert (ws / "a.py").read_text(encoding="utf-8") == _module({0, 1, 2, 3, 4})


async def test_runs_that_stop_improving_still_restart(tmp_path: Path) -> None:
    """AD-59: after progress, three red runs that do not beat the fewest failing still restart."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text(_module(set()), encoding="utf-8")
    (ws / "test_t.py").write_text(_FOURTEEN, encoding="utf-8")
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [
        ("edit write a.py", _module({0})),  # 13 fail: strike 1
        run,
        ("edit write a.py", _module({0, 1})),  # 12 fail: progress, count starts over
        ("edit write a.py", _module({5})),  # 13 fail: strike 1
        ("edit write a.py", _module({6, 7})),  # 12 fail: not fewer than 12, strike 2
        ("edit write a.py", _module({8})),  # 13 fail: strike 3 -> restart
        ("done", "ok"),
    ]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    restarts = [t for t in harness.store.get_turns(session.id) if t.event_type == "restart"]
    assert len(restarts) == 1 and restarts[0].step == 6


async def test_the_first_run_that_counts_after_a_broken_suite_is_progress(tmp_path: Path) -> None:
    """AD-59: an import error runs 1 test (and a timeout reports none); the first run of the
    whole suite after it, 13 of 14 failing, is progress, not the third strike."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text(_module(set()), encoding="utf-8")
    (ws / "test_t.py").write_text(_FOURTEEN, encoding="utf-8")
    run = ("bash -c 'python3 -m unittest test_t 2>&1'", None)
    cmds = [
        ("edit write a.py", "raise RuntimeError('broken')\n"),
        run,  # Ran 1 test, 1 error: strike 1
        ("edit write a.py", "raise RuntimeError('still broken')\n"),  # strike 2
        ("edit write a.py", _module({0})),  # 13 of 14 fail: the suite runs again
        ("done", "ok"),
    ]
    harness, coro = _run_scripted(tmp_path, ws, cmds)
    session = await coro
    events = [t.event_type for t in harness.store.get_turns(session.id)]
    assert "restart" not in events
