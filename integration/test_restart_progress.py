"""Progress is not being stuck (AD-59): what tether records (scripted, no model).

Each rewrite fails fewer tests than any before it, so the three failing checks after edits that
would restart a stuck session (AD-21) never add up; once the count stops falling, three red runs
restart it as before.
"""

from __future__ import annotations

from integration.kit import Tether
from integration.proxy import Chaos

RUN = "bash -c 'python3 -m unittest test_t 2>&1'"
TESTS = "import unittest\nimport a\n\n\nclass T(unittest.TestCase):\n" + "".join(
    f"    def test_{n}(self):\n        self.assertEqual(a.v{n}, 1)\n" for n in range(14)
)


def _module(passing: set[int]) -> str:
    lines = [f"v{n} = {1 if n in passing else 0}\n" for n in range(14)]
    return "".join(lines) + f"# {'x' * (14 - len(passing))}\n"


def test_falling_failing_counts_do_not_restart(tether: Tether, chaos: Chaos) -> None:
    (tether.ws / "test_t.py").write_text(TESTS)
    (tether.ws / "a.py").write_text(_module(set()))
    chaos.script(
        ("edit write a.py", "raise RuntimeError('broken')\n"),
        RUN,  # an import error: 1 test, 1 error
        ("edit write a.py", _module({0})),  # 13 of 14 fail: the suite runs, progress
        ("edit write a.py", _module({0, 1})),  # 12: progress
        ("edit write a.py", _module({0, 1, 2})),  # 11: progress
        ("edit write a.py", _module({5})),  # 13: strike 1
        ("edit write a.py", _module({6, 7})),  # 12: strike 2
        ("edit write a.py", _module({8})),  # 13: strike 3 -> restart
        ("done", "ok"),
    )  # fmt: skip
    d = tether.run("make the tests pass", "--tools", "edit,bash", "--max-steps", "20")
    restarts = [t for t in tether.turns(d["id"]) if t["event_type"] == "restart"]
    assert len(restarts) == 1, [t["step"] for t in restarts]
    assert restarts[0]["step"] == 8, "only after three runs that did not beat 11 failing"
