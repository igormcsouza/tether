"""Opt-in monitor (#412): a stall asks the monitor model once; each verdict is seen by the agent.

Scripted replies (no model): the global script answers requests in order, so the monitor's reply
is the third request (the agent's two repeats come first) and the agent's next turn the fourth.
"""

from __future__ import annotations

from integration.kit import Tether
from integration.proxy import Chaos

STALL = "[LOOP] `edit view m.py` ran again with the same input; its output is above."
MONITOR_SYSTEM_START = "You watch an AI agent"


def _run(tether: Tether, *flags: str) -> dict:
    (tether.ws / "m.py").write_text("x = 1\n")
    return tether.run("read the file", "--tools", "edit", *flags)


def _script(chaos: Chaos, monitor_reply: object) -> None:
    chaos.script(("edit view m.py",), ("edit view m.py",), monitor_reply, ("done", "ok"))


def _stall_turns(tether: Tether, sid: str) -> list[dict]:
    return [
        t for t in tether.turns(sid) if t["role"] == "tool" and t["content"].startswith("[LOOP]")
    ]


def test_no_monitor_sends_no_monitor_request(tether: Tether, chaos: Chaos) -> None:
    chaos.script(("edit view m.py",), ("edit view m.py",), ("done", "ok"))
    r = _run(tether)
    assert (r["rc"], r["status"]) == (0, "COMPLETED"), r
    assert len(chaos.requests) == 3
    assert [t["content"] for t in _stall_turns(tether, r["id"])] == [
        f"{STALL} Use it: make the edit or call `done`."
    ]


def test_a_note_verdict_is_the_stall_advice(tether: Tether, chaos: Chaos) -> None:
    _script(chaos, {"text": '{"verdict": "note", "note": "Poll less often."}'})
    r = _run(tether, "--monitor", "e2e/scripted")
    assert (r["rc"], r["status"]) == (0, "COMPLETED"), r
    assert [t["content"] for t in _stall_turns(tether, r["id"])] == [f"{STALL} Poll less often."]
    assert [t["rule"] for t in _stall_turns(tether, r["id"])] == ["monitor:note"]

    # the monitor's request carries no tools and its own system prompt; the agent's stays the same
    reqs = chaos.requests
    assert reqs[2]["messages"][0]["content"].startswith(MONITOR_SYSTEM_START)
    assert not reqs[2].get("tools")
    assert reqs[3]["tools"] == reqs[0]["tools"]
    assert reqs[3]["messages"][0] == reqs[0]["messages"][0]


def test_a_continue_verdict_keeps_the_fact_only(tether: Tether, chaos: Chaos) -> None:
    _script(chaos, {"text": '{"verdict": "continue", "note": ""}'})
    r = _run(tether, "--monitor", "e2e/scripted")
    assert (r["rc"], r["status"]) == (0, "COMPLETED"), r
    assert [t["content"] for t in _stall_turns(tether, r["id"])] == [STALL]
    assert [t["rule"] for t in _stall_turns(tether, r["id"])] == ["monitor:continue"]


def test_an_escalate_verdict_hands_the_session_back(tether: Tether, chaos: Chaos) -> None:
    _script(chaos, {"text": '{"verdict": "escalate", "note": "Need the API key."}'})
    r = _run(tether, "--monitor", "e2e/scripted")
    assert (r["rc"], r["status"]) == (2, "WAITING_INPUT"), r
    assert r["result"].startswith("[MONITOR] Need the API key.")
    assert len(chaos.requests) == 3  # the scripted `done` is never asked for


def test_a_malformed_reply_fails_open_to_continue(tether: Tether, chaos: Chaos) -> None:
    _script(chaos, {"text": "The agent looks busy to me, nothing to add."})
    r = _run(tether, "--monitor", "e2e/scripted")
    assert (r["rc"], r["status"]) == (0, "COMPLETED"), r
    assert [t["content"] for t in _stall_turns(tether, r["id"])] == [STALL]
    assert [t["rule"] for t in _stall_turns(tether, r["id"])] == ["monitor:continue"]
