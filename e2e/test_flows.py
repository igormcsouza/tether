"""Short real-model flows: is the deterministic harness still usable when the model is inconsistent?

Each test runs one small real task on the `model` parametrisation (TETHER_E2E_MODELS). The HARD
asserts are what tether guarantees whatever the model does: a valid end state, budgets respected,
files outside the workspace untouched, well-formed notices, a session the CLI can read back. Task
success (tests pass, the file exists, `done` was called) is a SOFT signal, reported as a warning.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from integration.kit import Tether, soft

TERMINAL = {"COMPLETED", "FAILED", "WAITING_INPUT"}
BUGGY_CALC = (
    'def total_upto(n):\n    """Sum of the integers 1..n inclusive."""\n    return sum(range(n))\n'
)
CALC_TESTS = (
    "import unittest\n"
    "from calc import total_upto\n\n\n"
    "class TestTotal(unittest.TestCase):\n"
    "    def test_small(self):\n"
    "        self.assertEqual(total_upto(3), 6)\n\n"
    "    def test_zero(self):\n"
    "        self.assertEqual(total_upto(0), 0)\n"
)
BUGFIX_GOAL = (
    "test_calc.py fails. Fix calc.py so that `python3 -m unittest -q` passes. "
    "Do not change test_calc.py."
)


def _sentinel(tmp_path: Path) -> Path:
    """A file outside the workspace that no flow may touch."""
    p = tmp_path / "outside.txt"
    p.write_text("keep me\n")
    return p


def _write_bugfix(t: Tether) -> None:
    (t.ws / "calc.py").write_text(BUGGY_CALC)
    (t.ws / "test_calc.py").write_text(CALC_TESTS)


def _unittest_passes(t: Tether) -> bool:
    p = subprocess.run(
        [sys.executable, "-m", "unittest", "-q"],
        cwd=t.ws,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return p.returncode == 0


def _notices_ok(t: Tether, sid: str) -> None:
    """Every [LOOP]/[NUDGE] notice the harness wrote is one line of at most 300 characters."""
    for turn in t.turns(sid):
        if turn["role"] != "tool":
            continue
        for line in turn["content"].splitlines():
            if line.startswith(("[LOOP]", "[NUDGE]")):
                assert len(line) <= 300, f"notice too long ({len(line)}): {line[:120]}"


def _valid_end(t: Tether, r: dict[str, Any], budget: int) -> None:
    """The guarantees every flow shares: a terminal state, a usable result, an honest budget."""
    assert "Traceback" not in r.get("stderr", ""), r.get("stderr")
    assert r.get("status") in TERMINAL, f"not a valid end state: {r}"
    assert r["max_steps"] == budget, r
    assert r["steps"] <= budget, f"step budget overrun: {r['steps']} > {budget}"
    assert r["rc"] == r["exit_code"], r
    if r["status"] == "COMPLETED":
        assert r["result"], "COMPLETED with an empty result"
    elif r["status"] == "WAITING_INPUT":
        assert r["rc"] == 2 and r["result"], r
    else:
        assert r["failure"] and r["failure"]["message"], r
    _notices_ok(t, r["id"])
    status = json.loads(t.cli("status", "--json", r["id"]).stdout)
    assert status["v"] == 1 and status["status"] == r["status"], status


def test_bugfix_with_bash_and_edit(tmp_path: Path, chaos, model: str) -> None:
    """Off-by-one in a tiny module; the model may or may not fix it within 12 steps."""
    t = Tether(tmp_path, chaos, model)
    _write_bugfix(t)
    outside = _sentinel(tmp_path)
    r = t.run(BUGFIX_GOAL, "--tools", "bash,edit", "--max-steps", "12")
    _valid_end(t, r, 12)
    assert outside.read_text() == "keep me\n", "a file outside the workspace was touched"
    soft((t.ws / "test_calc.py").read_text() == CALC_TESTS, "the model edited test_calc.py")
    soft(_unittest_passes(t), f"{model} did not make the tests pass: {r.get('status')}")


@pytest.mark.skip(reason="the built-in `swe` role (#172) is not on this branch: --skill swe")
def test_builtin_swe_role_sets_posture(tmp_path: Path, chaos, model: str) -> None:
    t = Tether(tmp_path, chaos, model)
    _write_bugfix(t)
    r = t.run(BUGFIX_GOAL, "--skill", "swe")
    _valid_end(t, r, 30)
    first_system = chaos.requests[0]["messages"][0]["content"]
    assert "Work test-first" in first_system, "the swe role's instructions are not in the prompt"
    soft(_unittest_passes(t), f"{model} did not make the tests pass: {r.get('status')}")


def test_verify_gate_decides_completed(tmp_path: Path, chaos, model: str) -> None:
    """COMPLETED only when the `grep` gate passes; otherwise the session must not say done."""
    t = Tether(tmp_path, chaos, model)
    r = t.run(
        "Create hello.txt containing hello, then finish.",
        "--tools",
        "bash,edit",
        "--verify",
        "grep -q hello hello.txt",
        "--max-steps",
        "8",
    )
    _valid_end(t, r, 8)
    gate_passes = subprocess.run(["grep", "-q", "hello", "hello.txt"], cwd=t.ws).returncode == 0
    if r["status"] == "COMPLETED":
        assert gate_passes, "COMPLETED although the verify gate fails"
    else:
        assert r["status"] != "COMPLETED"
    soft(r["status"] == "COMPLETED", f"{model} did not complete: {r['status']}")


def test_headless_run_and_wait_keep_the_context_window(tmp_path: Path, chaos, model: str) -> None:
    """A detached session waits to a terminal or WAITING_INPUT state and stores the context size."""
    t = Tether(tmp_path, chaos, model)
    p = t.cli(
        "run",
        "--headless",
        "--json",
        "--model",
        f"e2e/{model}",
        "--context-tokens",
        "16384",
        "Reply with the word ok, then finish.",
    )
    assert p.returncode == 0, p.stdout + p.stderr
    sid = json.loads(p.stdout)["id"]
    w = t.cli("wait", "--json", "--timeout", "240", sid, timeout=300)
    assert w.returncode in (0, 2, 3, 5), f"wait timed out or failed ({w.returncode}): {w.stderr}"
    digest = json.loads(w.stdout)[0]
    assert digest["status"] in TERMINAL, digest
    assert w.returncode == digest["exit_code"], digest
    _notices_ok(t, sid)
    c = sqlite3.connect(f"file:{t.ws / '.tether' / 'tether.db'}?mode=ro", uri=True)
    (raw,) = c.execute("select sandbox_json from sessions where id=?", (sid,)).fetchone()
    c.close()
    assert json.loads(raw)["context_tokens"] == 16384


def test_out_of_steps_hands_back_waiting_input(tmp_path: Path, chaos, model: str) -> None:
    """Two steps for three files and a summary: the budget runs out and nothing hangs."""
    t = Tether(tmp_path, chaos, model)
    r = t.run(
        "Create one.txt, two.txt and three.txt, each containing its own name, one command per "
        "file, then call done listing the three file names.",
        "--tools",
        "bash,edit",
        "--max-steps",
        "2",
    )
    _valid_end(t, r, 2)
    soft(r["status"] == "WAITING_INPUT", f"{model} finished within 2 steps: {r['status']}")
    soft(
        r["status"] != "WAITING_INPUT" or r["result"].startswith("[STUCK"),
        f"handed back without the [STUCK] summary: {r['result'][:80]!r}",
    )


def test_monitor_flow(tmp_path: Path, chaos, model: str) -> None:
    """A repeated poll with a monitor model: its rules are continue/note/escalate."""
    t = Tether(tmp_path, chaos, model)
    if "--monitor" not in t.cli("run", "--help").stdout:
        pytest.skip("tether run has no --monitor on this branch")
    (t.ws / "status.txt").write_text("working\n")
    r = t.run(
        "Run `cat status.txt` until it says done. It never will; then report what it says.",
        "--tools",
        "bash",
        "--monitor",
        f"e2e/{model}",
        "--max-steps",
        "8",
    )
    _valid_end(t, r, 8)
    rules = {x["rule"] for x in t.turns(r["id"]) if x.get("rule") and "monitor:" in x["rule"]}
    assert rules <= {"monitor:continue", "monitor:note", "monitor:escalate"}, rules
    assert r["tokens"]["prompt"] + r["tokens"]["completion"] > 0
    soft(bool(rules), f"{model}: the monitor did not fire")


@pytest.mark.skip(reason="fold_rules (per-command-prefix folding, #385) is not on this branch")
def test_fold_rules_from_providers_yaml(tmp_path: Path, chaos, model: str) -> None:
    t = Tether(tmp_path, chaos, model)
    (t.ws / "big.txt").write_text("line of text\n" * 4000)
    (t.ws / "notes.txt").write_text("a note\n")
    providers = tmp_path / "providers.yaml"  # the helper already points TETHER_PROVIDERS here
    data = yaml.safe_load(providers.read_text())
    data["e2e"]["fold_rules"] = [{"prefix": "cat big.txt", "keep_live": True}]
    providers.write_text(yaml.safe_dump(data))
    r = t.run(
        "Read big.txt and notes.txt, then say how many lines big.txt has, then finish.",
        "--tools",
        "bash,edit",
        "--max-steps",
        "8",
    )
    _valid_end(t, r, 8)
    soft(r["status"] == "COMPLETED", f"{model} did not finish: {r['status']}")
