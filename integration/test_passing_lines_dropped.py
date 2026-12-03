"""Passing-test lines are dropped from `-v` output (AD-62): what tether sends (scripted, no model).

The failing test, its traceback and the summary reach the model; the `... ok` lines do not.
"""

from __future__ import annotations

import json

from integration.kit import Tether
from integration.proxy import Chaos

SUITE = "python3 -m unittest -v m_checks"
TESTS = (
    "import unittest\nfrom m import f, g\n\n\nclass T(unittest.TestCase):\n"
    "    def test_f(self):\n        self.assertEqual(f(), 3)\n\n"
    "    def test_g(self):\n        self.assertEqual(g(), 1)\n"
)


def test_verbose_pass_lines_do_not_reach_the_model(tether: Tether, chaos: Chaos) -> None:
    (tether.ws / "m_checks.py").write_text(TESTS)
    (tether.ws / "m.py").write_text("def f():\n    return 3\n\n\ndef g():\n    return 0\n")
    chaos.script(SUITE, ("done", "ok"))
    tether.run("make the tests pass", "--tools", "edit,bash", "--max-steps", "3")
    sent = json.dumps(chaos.requests[1]["messages"])
    assert "test_g" in sent and "AssertionError" in sent and "Ran 2 tests" in sent
    assert "test_f (m_checks.T.test_f) ... ok" not in sent
