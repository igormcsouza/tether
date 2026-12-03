"""The built-in `swe` role (#172): `tether run --skill swe` works with no setup (scripted)."""

from __future__ import annotations

from integration.kit import Tether


def test_swe_role_sends_its_instructions_and_step_budget(tether: Tether, chaos) -> None:
    chaos.script(("done", "ok"))
    r = tether.run("fix it", "--skill", "swe")
    assert r["rc"] == 0, r
    assert r["max_steps"] == 30, r
    assert "Work test-first" in chaos.requests[0]["messages"][0]["content"]
