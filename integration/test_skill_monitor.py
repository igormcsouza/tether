"""A skill's frontmatter sets the monitor (#172, #412): the workspace skill names the judge model,
so `tether run --skill` asks it on a stall without any `--monitor` flag.

Scripted replies (no model): the agent's two repeats come first, the monitor's reply is the third
request, and the agent's next turn is the fourth.
"""

from __future__ import annotations

from integration.kit import Tether
from integration.proxy import Chaos

SKILL = """---
name: watch
description: Watches a polling job
monitor: e2e/scripted
tools: [edit]
---
Check the job; do not poll in a loop.
"""


def test_a_skill_monitor_judges_the_stall(tether: Tether, chaos: Chaos) -> None:
    (tether.ws / "m.py").write_text("x = 1\n")
    (tether.ws / "skills" / "watch").mkdir(parents=True)
    (tether.ws / "skills" / "watch" / "SKILL.md").write_text(SKILL)
    chaos.script(
        ("edit view m.py",),
        ("edit view m.py",),
        {"text": '{"verdict": "note", "note": "poll less"}'},
        ("done", "ok"),
    )
    r = tether.run("read the file", "--skill", "watch")
    assert (r["rc"], r["status"]) == (0, "COMPLETED"), r
    stalls = [
        t
        for t in tether.turns(r["id"])
        if t["role"] == "tool" and t["content"].startswith("[LOOP]")
    ]
    assert [t["rule"] for t in stalls] == ["monitor:note"]
    assert stalls[0]["content"].endswith("poll less")
    assert len(chaos.requests) == 4
    assert not chaos.requests[2].get("tools")  # the monitor call carries no tools
