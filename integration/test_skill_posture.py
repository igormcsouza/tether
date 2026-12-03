"""A skill's frontmatter sets the step budget (#172). Scripted replies, no model.

The skill says `max_steps: 2` and the model never calls `done`: the session is handed back
(`WAITING_INPUT`, exit 2) after exactly 2 steps, with no `--max-steps` on the command line.
"""

from __future__ import annotations

from integration.kit import Tether


def test_skill_max_steps_bounds_a_session_without_done(tether: Tether, chaos) -> None:
    d = tether.ws / "skills" / "role"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: role\nmax_steps: 2\n---\nDo the role.\n")
    chaos.script(("echo one",), ("echo two",), ("echo three",))
    r = tether.run("go", "--skill", "role")
    assert r["rc"] == 2, r
    assert (r["status"], r["max_steps"], r["steps"]) == ("WAITING_INPUT", 2, 2), r
