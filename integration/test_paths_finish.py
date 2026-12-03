"""How a session ends (Rule 3): done, verify gates, the harness finishing, nudges and `done --ask`.

Scripted replies, no model: what tether sends and records is what is asserted.
"""

from __future__ import annotations

from integration.kit import Tether

LONG = "The module is fixed: X now holds the value the tests expect, and nothing else changed."
FAILING_GATE = "python3 -c 'import sys; sys.exit(1)'"


def test_done_with_stdin_completes_with_that_text(tether: Tether, chaos) -> None:
    """Rule 3: `done` with stdin completes with the stdin text as the result."""
    chaos.script(("done", "line one\nline two"))
    r = tether.run("report")
    assert (r["rc"], r["status"], r["result"]) == (0, "COMPLETED", "line one\nline two")


def test_bare_done_completes_with_done(tether: Tether, chaos) -> None:
    """Rule 3 / #169: a bare `done` with no answer and no stdin completes with `Done.`."""
    chaos.script("done")
    r = tether.run("nothing to say")
    assert (r["status"], r["result"]) == ("COMPLETED", "Done.")


def test_failing_gate_is_named_in_the_next_turn_and_sent_back(tether: Tether, chaos) -> None:
    """Rule 3 / Rule 5: a failing `--verify` gate adds `[VERIFICATION GATE FAILED]` and is recorded
    as gate_fail; the next request carries that note."""
    chaos.script(("done", "first try"), ("done", "second try"), ("done", "third try"))
    r = tether.run("gate", "--verify", FAILING_GATE, "--max-steps", "2")
    gate_turn = next(t for t in tether.turns(r["id"]) if "VERIFICATION GATE FAILED" in t["content"])
    assert f"`{FAILING_GATE}` (exit 1)" in gate_turn["content"]
    assert "Fix the reported issues before calling `done` again." in gate_turn["content"]
    assert "gate_fail" in tether.events(r["id"])
    assert "VERIFICATION GATE FAILED" in str(chaos.requests[1]["messages"])


def test_three_consecutive_gate_failures_fail_the_session(tether: Tether, chaos) -> None:
    """Rule 3: `max_verify_failures` (3) gate failures in a row end the session FAILED."""
    chaos.script(*[("done", "x")] * 5)
    r = tether.run("gate", "--verify", FAILING_GATE)
    assert (r["rc"], r["status"]) == (3, "FAILED")
    assert (
        r["failure"]["kind"] == "gate" and "failed 3 consecutive times" in r["failure"]["message"]
    )
    assert tether.events(r["id"]).count("gate_fail") == 3


def test_stall_after_a_change_with_passing_gate_is_finished_by_the_harness(
    tether: Tether, chaos
) -> None:
    """Rule 3 / #163: a change, every gate passes, then only repeats: the harness completes it."""
    chaos.script(*(["bash touch fixed.txt"] * 6), ("done", "ok"))
    r = tether.run("loop", "--tools", "bash", "--verify", "test -f fixed.txt")
    assert r["status"] == "COMPLETED" and "Finished by the harness" in r["result"]


def test_stall_after_a_green_test_run_is_finished_by_the_implicit_gate(
    tether: Tether, chaos
) -> None:
    """Rule 3 / #177: with no `--verify`, the model's own passing test run after a change is the
    gate: stalling after it completes the session."""
    (tether.ws / "test_ok.py").write_text(
        "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
    )
    cmds = ("bash touch fixed.txt", "bash python3 -m unittest test_ok", "bash ls", "bash ls -a")
    chaos.script(*cmds)
    r = tether.run("never done", "--tools", "bash", "--max-steps", "4")
    assert r["status"] == "COMPLETED" and "Finished by the harness" in r["result"]


def test_plain_reply_of_80_chars_gets_a_nudge_not_a_completion(tether: Tether, chaos) -> None:
    """Rule 3 / #173: a plain-text reply is not `done`; the nudge says it was not delivered."""
    chaos.script({"text": LONG}, ("done", "ok"))
    r = tether.run("answer in prose")
    assert tether.events(r["id"]) == ["nudge", "completed"] and r["status"] == "COMPLETED"


def test_out_of_steps_keeps_the_last_prose_reply_marked_unconfirmed(tether: Tether, chaos) -> None:
    """Rule 3 / #173: out of steps with a long prose reply and no `done`: the hand-back carries it,
    marked "never confirmed with `done`"."""
    # the final-answer call and its retry both give a command: neither is run, no answer is kept
    chaos.script({"text": LONG}, "bash ls -a", "bash touch ran.txt", "bash touch ran2.txt")
    r = tether.run("never finishes", "--tools", "bash", "--max-steps", "2")
    assert (r["rc"], r["status"]) == (2, "WAITING_INPUT")
    assert "never confirmed with `done`:\n" + LONG in r["result"]
    assert not (tether.ws / "ran.txt").exists() and not (tether.ws / "ran2.txt").exists()


def test_done_ask_pauses_with_the_question_and_send_resumes(tether: Tether, chaos) -> None:
    """Rule 3: `done --ask` hands the question back (exit 2); `send` resumes the same session."""
    chaos.script(("done --ask", "Which name: alpha or beta?"))
    r = tether.run("pick a name")
    assert (r["rc"], r["status"], r["result"]) == (2, "WAITING_INPUT", "Which name: alpha or beta?")
    chaos.requests.clear()
    chaos.script(("done", "named it beta"))
    r2 = tether.send(r["id"], "beta")
    assert (r2["rc"], r2["status"], r2["result"]) == (0, "COMPLETED", "named it beta")
    assert "beta" in str(chaos.requests[0]["messages"])
