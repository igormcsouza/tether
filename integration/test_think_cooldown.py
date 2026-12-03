"""The turn after a runaway thought acts (AD-61): what tether sends (scripted, no model).

A thought cut at the thinking budget is re-asked with thinking off (AD-29); the next turn is
sent with thinking off too, and the one after that may think again.
"""

from __future__ import annotations

from integration.kit import Tether
from integration.proxy import Chaos


def test_the_turn_after_a_cut_thought_is_sent_without_thinking(
    tether: Tether, chaos: Chaos
) -> None:
    chaos.fault("think")
    chaos.script("true", "true", "ls", ("done", "ok"))
    r = tether.run("go", "--tools", "bash", "--max-steps", "6")
    assert r["status"] == "COMPLETED", r
    cut, retry, cool, after = chaos.requests[:4]
    assert cut["stream"] is True and retry["think"] is False
    assert cool["think"] is False, "the turn after the cut thinks again"
    assert "think" not in after and after["stream"] is True
