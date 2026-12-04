"""Notes the harness appends to an observation after a command (Rule 5). Scripted, no model."""

from __future__ import annotations

from integration.kit import Tether

TEST_M = (
    "import unittest\nimport m\n\n\nclass T(unittest.TestCase):\n"
    "    def test_x(self):\n        self.assertEqual(m.X, 2)\n"
)
RUN = "bash python3 -m unittest test_m 2>&1"


def test_explore_nudge_after_twelve_reads_with_bash(tether: Tether, chaos) -> None:
    """Rule 5 / AD-20: 12 quiet steps, no change: `[NUDGE] No file changes` (tell:explore)."""
    for i in range(12):
        (tether.ws / f"f{i}.txt").write_text(f"file {i}\n")
    chaos.script(*[f"bash cat f{i}.txt" for i in range(12)], ("done", "ok"))
    d = tether.run("read twelve files", "--tools", "bash", "--max-steps", "20")
    outs = tether.tool_outputs(d["id"])
    assert "[NUDGE] No file changes in 12 steps" in outs[11], outs[11]
    turn = [t for t in tether.turns(d["id"]) if t["role"] == "tool"][11]
    assert "tell:explore" in turn["rule"], turn["rule"]


def test_explore_nudge_without_bash_or_edit_asks_for_the_answer(tether: Tether, chaos) -> None:
    """Rule 5 / #127: with only lookup tools, the 12th quiet step asks for the answer instead."""
    chaos.script(*[f"mem search x{i}" for i in range(12)], ("done", "ok"))
    d = tether.run("look things up", "--tools", "mem", "--max-steps", "20")
    assert "lookups and no answer yet" in tether.tool_outputs(d["id"])[11]


def test_green_run_after_a_change_asks_for_done(tether: Tether, chaos) -> None:
    """Rule 5 / #177: the first green run after a change adds `[NUDGE] Tests pass` (tell:green)."""
    (tether.ws / "test_m.py").write_text(TEST_M)
    # a different size from the fix: a same-size rewrite in one second leaves the .pyc stale
    (tether.ws / "m.py").write_text("X = 1000\n")
    chaos.script(RUN, ("edit write m.py", "X = 2\n"), RUN, ("done", "ok"))
    d = tether.run("make the test pass", "--tools", "edit,bash", "--max-steps", "10")
    green = [
        t for t in tether.turns(d["id"]) if "Tests pass after your last change" in t["content"]
    ]
    assert len(green) == 1, [t["content"][:80] for t in tether.turns(d["id"])]
    assert "tell:green" in green[0]["rule"] and 'act("done"' in green[0]["content"]


def test_failing_test_run_appends_the_failing_test_source(tether: Tether, chaos) -> None:
    """Rule 5 / #173: a failing test command gets `[failing test source]` with the test's body."""
    (tether.ws / "test_m.py").write_text(TEST_M)
    (tether.ws / "m.py").write_text("X = 1\n")
    chaos.script(RUN, ("done", "ok"))
    d = tether.run("run the tests", "--tools", "bash")
    out = tether.tool_outputs(d["id"])[0]
    assert "[failing test source]" in out and "def test_x(self):" in out
    assert "self.assertEqual(m.X, 2)" in out.split("[failing test source]", 1)[1]


def test_identical_rewrite_is_named_as_unchanged(tether: Tether, chaos) -> None:
    """Rule 5 / #173: a rewrite with the same bytes is named (the comment case is elsewhere)."""
    code = "def f(x):\n    return x + 1\n"
    (tether.ws / "m.py").write_text(code)
    chaos.script(("edit write m.py", code), ("done", "ok"))
    d = tether.run("rewrite", "--tools", "edit")
    assert "m.py unchanged: what you wrote is what was there." in tether.tool_outputs(d["id"])[0]


def test_bash_cd_to_a_missing_directory_runs_in_the_workspace(tether: Tether, chaos) -> None:
    """Quirks (#79): `cd <missing dir> && ls` runs `ls` in the workspace with a one-line note."""
    (tether.ws / "marker.txt").write_text("x")
    chaos.script("bash cd /testbed && ls", ("done", "ok"))
    d = tether.run("list", "--tools", "bash")
    out = tether.tool_outputs(d["id"])[0]
    assert out.startswith("[`cd /testbed` skipped: no such directory"), out
    assert "marker.txt" in out
