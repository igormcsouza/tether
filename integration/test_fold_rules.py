"""Fold rules per command prefix (AD-66, #385): keep_live, fold_after and a bad rule.

Scripted (the proxy plays the model; tether and bash are real). Each scenario runs a control
without rules so the assertions show what the rule itself changes.

The scenarios use `seq`, not `cat`: a `cat <file>` is a live read, kept unfolded by age while it
is among the last 8 distinct reads (AD-21), whatever the rules say. A rule test on `cat` would
test that exemption, not the rule. `seq` is no file read, so only the rule and K decide.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from integration.kit import Tether
from integration.proxy import Chaos


def _set_rules(tether: Tether, rules: list[dict]) -> None:
    path = Path(tether.env["TETHER_PROVIDERS"])
    data = yaml.safe_load(path.read_text())
    data["e2e"]["fold_rules"] = rules
    path.write_text(yaml.safe_dump(data))


def _folded_cmds(req: dict) -> list[str]:
    """The command of each folded observation in a request (tombstones show `bash ...`)."""
    return re.findall(r"\[obs_\d+ folded: `([^`]*)`", json.dumps(req["messages"]))


def _run(
    tether: Tether, chaos: Chaos, rules: list[dict], cmds: list[str], window: int
) -> list[dict]:
    _set_rules(tether, rules)
    chaos.requests.clear()
    chaos.script(*(f"bash {c}" for c in cmds), ("done", "ok"))
    d = tether.run("fold", "--tools", "bash", "--context-tokens", str(window), "--fold-after", "2")
    assert d["rc"] == 0, d
    return list(chaos.requests)


# `seq 1 N` output is 700 to 1,900 chars (over the 200-char fold threshold, under the 2,400-char
# observation cap). Fourteen `seq 1 200`-sized reads sit between the half-window target (2,000
# tokens) and the 4,000-token window: age folding runs, the window backstop never does.
BIG = "seq 1 200"
OTHERS = [f"seq 1 {n}" for n in range(201, 214)]


def test_keep_live_keeps_the_big_read_whole_while_older_reads_fold(tether: Tether, chaos) -> None:
    kept = _run(tether, chaos, [{"prefix": BIG, "keep_live": True}], [BIG, *OTHERS], 4000)
    control = _run(tether, chaos, [], [BIG, *OTHERS], 4000)

    assert all(f"bash {BIG}" not in _folded_cmds(r) for r in kept), kept[-1]["messages"]
    folded = _folded_cmds(kept[-1])
    assert set(folded) <= {f"bash {o}" for o in OTHERS} and folded, folded
    assert f"bash {BIG}" in _folded_cmds(control[-1]), "control: the big read folds by age"


def test_fold_after_folds_the_matched_read_one_turn_after_it_runs(tether: Tether, chaos) -> None:
    # One 1,892-char read: over the 400-token target of an 800-token window, under the window.
    rule = _run(
        tether, chaos, [{"prefix": "seq 1 500", "fold_after": 1}], ["seq 1 500", "seq 1 510"], 800
    )
    control = _run(tether, chaos, [], ["seq 1 500", "seq 1 510"], 800)

    # Same age (one turn), one observation, same window: only the rule differs.
    assert _folded_cmds(rule[1]) == ["bash seq 1 500"], rule[1]["messages"]
    assert _folded_cmds(control[1]) == [], control[1]["messages"]


def test_a_bad_fold_rule_fails_the_session_before_any_model_call(tether: Tether, chaos) -> None:
    _set_rules(tether, [{"prefix": "x", "nope": 1}])
    chaos.script(("done", "ok"))
    r = tether.run("fold", "--tools", "bash")
    # The rule is read by the worker, so the session is created and ends FAILED (exit 5).
    assert r["rc"] == 5, r
    assert r["status"] == "FAILED", r
    assert "fold_rules" in r["failure"]["message"], r
    assert chaos.requests == []
