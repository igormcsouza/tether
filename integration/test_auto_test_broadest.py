"""The auto-test keeps the whole suite (AD-60): what tether sends (scripted, no model).

After the suite ran, the model runs one test of it. Its next edit is checked against the whole
suite, not that one test, and a green run of the one test does not ask for `done`.
"""

from __future__ import annotations

import json

from integration.kit import Tether
from integration.proxy import Chaos

SUITE = "python3 -m unittest -q m_checks"
ONE = "python3 -m unittest -q m_checks.T.test_f"
TESTS = (
    "import unittest\nfrom m import f, g\n\n\nclass T(unittest.TestCase):\n"
    "    def test_f(self):\n        self.assertEqual(f(), 3)\n\n"
    "    def test_g(self):\n        self.assertEqual(g(), 1)\n"
)


def test_one_test_picked_out_does_not_replace_the_suite(tether: Tether, chaos: Chaos) -> None:
    (tether.ws / "m_checks.py").write_text(TESTS)
    (tether.ws / "m.py").write_text("def f():\n    return 0\n\n\ndef g():\n    return 0\n")
    chaos.script(
        SUITE,
        ONE,
        ("edit write m.py", "def f():\n    return 3\n\n\ndef g():\n    return 0\n"),
        ONE,  # green, but only one of the two tests
        ("done", "ok"),
    )  # fmt: skip
    tether.run("make the tests pass", "--tools", "edit,bash", "--max-steps", "6")
    after_edit = json.dumps(chaos.requests[3]["messages"])
    assert f"[auto-test] `{SUITE}`" in after_edit and "test_g" in after_edit
    assert f"[auto-test] `{ONE}`" not in after_edit
    assert "Tests pass after your last change" not in json.dumps(chaos.requests[4]["messages"])
