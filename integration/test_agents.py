"""Sub-agents and pipelines (Plane: orchestration). Each child/stage gets its own scripted route."""

from __future__ import annotations

import re
import sqlite3

from integration.kit import Tether
from integration.proxy import session_id_in


def _sessions(t: Tether) -> list[sqlite3.Row]:
    c = sqlite3.connect(f"file:{t.ws / '.tether' / 'tether.db'}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return list(c.execute("select * from sessions order by created_at"))


def test_agent_spawn_wait_read_and_query(tether: Tether, chaos) -> None:
    chaos.route("CHILD-TASK", ("done", "child says pineapple"))
    chaos.route(
        "PARENT-TASK",
        "agent spawn CHILD-TASK compute it",
        lambda body: f"agent wait {session_id_in(body)}",
        lambda body: f"agent read {session_id_in(body)} --full",
        lambda body: f"agent query {session_id_in(body)} pineapple",
        ("done", "parent finished"),
    )
    r = tether.run("PARENT-TASK", "--tools", "agent", "--max-steps", "8")
    assert (r["rc"], r["status"]) == (0, "COMPLETED"), r
    child = next(s for s in _sessions(tether) if s["parent_id"] == r["id"])
    assert child["status"] == "COMPLETED" and child["result"] == "child says pineapple"
    outs = tether.tool_outputs(r["id"])
    assert re.match(r"ses_[0-9a-f]+", outs[0]), outs[
        0
    ]  # spawn returns the id at once (always async)
    assert "COMPLETED" in outs[1] and len(outs[1]) < 600, "wait returns a compact digest"
    assert outs[2].strip() == "child says pineapple"
    assert "pineapple" in outs[3]


def test_agent_send_resumes_a_finished_child(tether: Tether, chaos) -> None:
    chaos.route("CHILD-TASK", ("done", "first answer"), ("done", "second answer"))
    chaos.route(
        "PARENT-TASK",
        "agent spawn CHILD-TASK",
        lambda body: f"agent wait {session_id_in(body)}",
        lambda body: f"agent send {session_id_in(body)} now do more",
        lambda body: f"agent wait {session_id_in(body)}",
        lambda body: f"agent read {session_id_in(body)} --full",
        ("done", "ok"),
    )
    r = tether.run("PARENT-TASK", "--tools", "agent", "--max-steps", "10")
    assert r["status"] == "COMPLETED", r
    assert tether.tool_outputs(r["id"])[4].strip() == "second answer"


def test_child_sandbox_is_never_wider_than_the_parent(tether: Tether, chaos) -> None:
    chaos.route("CHILD-TASK", ("done", "ok"))
    chaos.route(
        "PARENT-TASK",
        "agent spawn CHILD-TASK",
        lambda b: f"agent wait {session_id_in(b)}",
        ("done", "ok"),
    )
    r = tether.run("PARENT-TASK", "--tools", "agent", "--sandbox", "read-only")
    assert r["status"] == "COMPLETED", r
    child = next(s for s in _sessions(tether) if s["parent_id"] == r["id"])
    assert '"profile": "read-only"' in child["sandbox_json"], child["sandbox_json"]


def test_child_gets_the_parents_tools_and_never_more(tether: Tether, chaos) -> None:
    # AD-57: a child spawned with no --tools had only `done` and spent 7 steps on refused
    # shell commands; one asking for a tool the parent lacks must not get it
    chaos.route("CHILD-ONE", "bash wc -w a.txt", ("done", "3"))
    chaos.route("CHILD-TWO", ("done", "ok"))
    chaos.route(
        "PARENT-TASK",
        "agent spawn CHILD-ONE count",
        lambda b: f"agent wait {session_id_in(b)}",
        "agent spawn --tools web,edit CHILD-TWO",
        ("done", "ok"),
    )
    (tether.ws / "a.txt").write_text("one two three\n")
    r = tether.run("PARENT-TASK", "--tools", "bash,agent", "--max-steps", "6")
    assert r["status"] == "COMPLETED", r
    one, two = (s for s in _sessions(tether) if s["parent_id"] == r["id"])
    assert one["tools_json"] == '["bash", "agent"]' and one["result"] == "3"
    assert two["tools_json"] == '["bash", "agent"]'  # nothing asked is held: the parent's
    assert "started with bash, agent, not web, edit" in tether.tool_outputs(r["id"])[2]


def test_pipeline_runs_stages_in_order_with_an_upstream_digest(tether: Tether, chaos) -> None:
    (tether.ws / "flow.yaml").write_text(
        "name: flow\nstages:\n"
        "  - id: draft\n    goal: 'STAGE-ONE: {{goal}}'\n"
        "  - id: review\n    goal: 'STAGE-TWO review the draft'\n    tools: edit\n"
    )
    chaos.route("STAGE-ONE", ("done", "the draft says kiwi"))
    chaos.route("STAGE-TWO", ("done", "reviewed"))
    p = tether.cli("pipeline", "--json", "--model", "e2e/scripted", "flow.yaml", "make a thing")
    assert p.returncode == 0, p.stderr
    rows = _sessions(tether)
    stages = [s for s in rows if s["parent_id"]]
    assert [s["status"] for s in stages] == ["COMPLETED", "COMPLETED"]
    second = next(b for b in chaos.requests if "STAGE-TWO" in str(b["messages"][1]))
    assert "kiwi" in str(second["messages"]), "stage 2 must see a digest of stage 1"
    assert [t["function"]["name"] for t in second["tools"]] == ["act"]


def test_pipeline_row_shows_its_stages_model(tether: Tether, chaos) -> None:
    (tether.ws / "one.yaml").write_text(
        "name: one\nstages:\n  - id: only\n"
        "    model: e2e/scripted\n    goal: 'ROW-MODEL {{goal}}'\n"
    )
    chaos.route("ROW-MODEL", ("done", "ok"))
    p = tether.cli("pipeline", "--json", "one.yaml", "note")
    assert p.returncode == 0, p.stderr
    root = next(s for s in _sessions(tether) if not s["parent_id"])
    assert root["model"] == "e2e/scripted", root["model"]


def test_a_quoted_goal_with_no_verb_spawns_a_child(tether: Tether, chaos) -> None:
    """AD-30: nemotron typed `agent "Summarize diff.py ..."` and lost a step to an error."""
    chaos.route("CHILD-TASK", ("done", "child done"))
    chaos.route(
        "PARENT-TASK",
        'agent "CHILD-TASK summarize it"',
        lambda body: f"agent wait {session_id_in(body)}",
        ("done", "ok"),
    )
    r = tether.run("PARENT-TASK", "--tools", "agent", "--max-steps", "5")
    assert r["status"] == "COMPLETED", r
    child = next(s for s in _sessions(tether) if s["parent_id"] == r["id"])
    assert child["goal"] == "CHILD-TASK summarize it" and child["status"] == "COMPLETED"
