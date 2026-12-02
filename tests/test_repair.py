"""RepairLoop: the session's test-run state and the notes built from it (#173)."""

from __future__ import annotations

from tether.context import RESTART_AFTER_FAILS
from tether.repair import RepairLoop

GREEN = "Ran 3 tests in 0.01s\n\nOK\n[exit 0]"
RED = "FAIL: test_a (t.T)\nRan 3 tests in 0.01s\n\nFAILED (failures=1)\n[exit 1]"
TESTS = "python3 -m unittest"


def test_the_green_note_is_given_once_per_change() -> None:
    repair = RepairLoop()
    first = repair.green_note(TESTS, TESTS, GREEN, changed=True, is_error=False)
    assert "Tests pass after your last change" in first and repair.green_cmd == TESTS
    assert repair.green_note(TESTS, TESTS, GREEN, changed=True, is_error=False) == ""
    repair.on_change()
    assert repair.green_cmd is None
    assert repair.green_note(TESTS, TESTS, GREEN, changed=True, is_error=False)


def test_a_near_pass_whose_files_are_already_in_place_gets_no_restored_note() -> None:
    repair = RepairLoop(attempted=True, best=(1, frozenset({"test_a"}), {"a.py": b"x"}))
    repair.fail_runs[TESTS] = RESTART_AFTER_FAILS - 1
    repair.on_change()  # an edit since the last red run: this one counts
    note, red, check = repair.strike(TESTS, RED, lambda files: [])
    assert (note, red, check) == ("", True, TESTS)
    assert repair.fail_runs == {} and repair.attempt_low is None  # the count starts over


def test_a_near_pass_put_back_names_the_tests_it_still_fails() -> None:
    repair = RepairLoop(
        attempted=True,
        best=(1, frozenset({"test_a"}), {"a.py": b"x"}),
        last_run=(3, frozenset({"test_a", "test_b"})),
    )
    repair.fail_runs[TESTS] = RESTART_AFTER_FAILS - 1
    repair.on_change()  # an edit since the last red run: this one counts
    note, _, _ = repair.strike(TESTS, RED, lambda files: list(files))
    assert note.startswith("\n[RESTORED]") and "test_a" in note
    assert repair.last_run == (3, frozenset({"test_a"}))  # compares with the restored version
