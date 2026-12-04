"""`tether stats` counts a `done` typed as text as following the notice that asked for it (H3):
`act("done", stdin=...)` is stored as typed and unwrapped when it runs. Scripted, no model."""

from __future__ import annotations

import json

from integration.kit import Tether
from integration.proxy import Chaos

TEST = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"


def test_done_typed_as_text_follows_the_green_nudge(tether: Tether, chaos: Chaos) -> None:
    (tether.ws / "test_ok.py").write_text(TEST)
    chaos.script(
        "bash touch fixed.txt",
        "bash python3 -m unittest test_ok",
        'act("done", stdin="fixed")',
    )
    r = tether.run("fix it", "--tools", "bash", "--max-steps", "4")
    assert r["status"] == "COMPLETED" and r["result"] == "fixed", r
    stats = json.loads(tether.cli("stats", "--json").stdout)
    assert {"id": "tell:green", "fired": 1, "followed": 1} in stats["notices"], stats
