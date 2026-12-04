"""Stall guard, wrap-up, final answer, restart and hand-back (AD-21, #92, H1). Scripted, no model.

The guard skips a repeat without running it and says why in one `[LOOP]`/`[WRAP UP]` line; what
tether sends and records is what is asserted.
"""

from __future__ import annotations

from integration.kit import Tether

RUN = "bash python3 -m unittest test_t 2>&1"
TEST = (
    "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n"
    "    def test_x(self):\n        self.assertEqual(a.X, 2)\n"
)


def test_identical_repeat_is_skipped_and_named_as_a_loop(tether: Tether, chaos) -> None:
    """AD-21: the same command twice runs once; the repeat gets a `[LOOP]` line (loop_stall)."""
    chaos.script("bash echo run >> runs.txt", "bash echo run >> runs.txt", ("done", "ok"))
    r = tether.run("repeat", "--tools", "bash")
    assert (tether.ws / "runs.txt").read_text() == "run\n", "the repeat must not run"
    assert tether.tool_outputs(r["id"])[1].startswith("[LOOP]")
    assert tether.events(r["id"])[1] == "loop_stall"


def test_two_command_cycle_is_named_as_a_cycle(tether: Tether, chaos) -> None:
    """AD-21: an A B A B cycle with no change gets `[LOOP] You keep repeating` (cycle_stall)."""
    chaos.script(*["bash ls", "bash ls -a"] * 3, ("done", "ok"))
    r = tether.run("cycle", "--tools", "bash")
    outs = tether.tool_outputs(r["id"])
    assert any(o.startswith("[LOOP] You keep repeating") for o in outs), outs
    assert "cycle_stall" in tether.events(r["id"])


def test_seven_reads_of_one_file_in_a_row_are_named(tether: Tether, chaos) -> None:
    """AD-21: the 7th read of one file in a row with no edit gets `[LOOP] 7 reads of` (range)."""
    (tether.ws / "a.txt").write_text("".join(f"line {i}\n" for i in range(20)))
    chaos.script(*[f"bash sed -n {i},{i}p a.txt" for i in range(1, 8)], ("done", "ok"))
    r = tether.run("read", "--tools", "bash", "--max-steps", "20")
    assert tether.tool_outputs(r["id"])[6].startswith("[LOOP] 7 reads of `a.txt`"), r


def test_four_warnings_without_a_change_wrap_up_as_a_re_read(tether: Tether, chaos) -> None:
    """#92: 4 stall warnings, no change: one `[WRAP UP] You keep re-reading` (tell:wrapup)."""
    chaos.script(*["bash ls"] * 5, ("done", "my review"))
    r = tether.run("review", "--tools", "bash")
    wrap = [t for t in tether.turns(r["id"]) if "[WRAP UP]" in t["content"]]
    assert len(wrap) == 1 and wrap[0]["rule"] == "tell:wrapup", wrap
    assert wrap[0]["content"].startswith("[WRAP UP] You keep re-reading.")
    assert (r["status"], r["result"]) == ("COMPLETED", "my review")


def test_four_warnings_after_a_change_wrap_up_as_a_repeat(tether: Tether, chaos) -> None:
    """AD-56: the same 4 warnings after a change: `[WRAP UP] You keep repeating a command`."""
    chaos.script("bash echo review > review.md", *["bash cat review.md"] * 5, ("done", "reviewed"))
    r = tether.run("review", "--tools", "bash")
    wrap = [t for t in tether.turns(r["id"]) if "[WRAP UP]" in t["content"]]
    assert len(wrap) == 1 and wrap[0]["content"].startswith(
        "[WRAP UP] You keep repeating a command."
    )
    assert r["status"] == "COMPLETED"


def test_out_of_steps_asks_for_a_final_answer_without_tools(tether: Tether, chaos) -> None:
    """H1: out of steps gets one answer-only call (no tools for ollama); a command in its reply is
    not run, it is answered once, and the session is handed back WAITING_INPUT."""
    chaos.script(
        "bash ls -a", "bash ls -la", "bash ls -l", "bash touch should_not_run.txt",
        "bash touch should_not_run_2.txt",
    )  # fmt: skip
    r = tether.run("never finishes", "--tools", "bash", "--max-steps", "3")
    assert (r["rc"], r["status"]) == (2, "WAITING_INPUT")
    assert r["result"].startswith("[STUCK: out of steps (3)"), r["result"]
    prompts = [t for t in tether.turns(r["id"]) if t["role"] == "user"]
    assert any("[FINAL ANSWER]" in t["content"] for t in prompts)
    assert "tools" not in chaos.requests[3] and "tools" not in chaos.requests[-1]
    assert not (tether.ws / "should_not_run.txt").exists()
    assert not (tether.ws / "should_not_run_2.txt").exists()


def test_third_failing_check_restarts_and_the_third_restart_hands_back(
    tether: Tether, chaos
) -> None:
    """AD-21 / #92: the same check failing 3 times with edits between restarts the session; after
    2 restarts, being stuck again hands it back WAITING_INPUT with a `[STUCK` summary."""
    (tether.ws / "test_t.py").write_text(TEST)
    # each attempt: edit, then the same check again (it fails: X never equals 2)
    attempts = [
        item for k in range(1, 30) for item in (("edit write a.py", f"X = {k + 10}\n"), RUN)
    ]
    chaos.script(RUN, *attempts)
    r = tether.run("make the test pass", "--tools", "edit,bash", "--max-steps", "70")
    assert tether.restarts(r["id"]) == 2, tether.events(r["id"])
    assert (r["rc"], r["status"]) == (2, "WAITING_INPUT")
    assert r["result"].startswith("[STUCK"), r["result"]
