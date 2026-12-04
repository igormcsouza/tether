"""Opt-in monitor (#412): parsing and digest units, and the harness branches it can change."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import FakeScriptedProvider
from tether import ActionCall, Harness, ModelResponse, register_provider, tool
from tether.monitor import (
    MONITOR_DIGEST_CHARS,
    MONITOR_MAX_CALLS,
    MONITOR_MAX_TIMEOUTS,
    MONITOR_NOTE_CHARS,
    MONITOR_SYSTEM,
    Verdict,
    build_digest,
    judge,
    parse_verdict,
)
from tether.store import TELL_EXPLORE, TurnRecord

CONTINUE = '{"verdict": "continue", "note": ""}'
STALL_FACT = "[LOOP] `ping example.com` ran again with the same input; its output is above."


@tool(name="ping", description="Ping a host")
def ping(host: str) -> str:
    return "pong"


class ScriptedMonitor:
    """A monitor model with scripted replies (`continue` once they run out); records requests."""

    model_name = "mon/fake"

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        answer_only: bool = False,
    ) -> ModelResponse:
        self.calls.append({"messages": messages, "tools": tools, "answer_only": answer_only})
        text = self.replies.pop(0) if self.replies else CONTINUE
        return ModelResponse(content=text, prompt_tokens=30, completion_tokens=5)


def _agent(cmds: list[str]) -> FakeScriptedProvider:
    """Each command, then `done`, as model turns of 100 prompt and 10 completion tokens."""
    turns = [*cmds, "done"]
    return FakeScriptedProvider(
        [
            ModelResponse(
                content="", action=ActionCall(cmd=c), prompt_tokens=100, completion_tokens=10
            )
            for c in turns
        ]
    )


async def _run(
    tmp_path: Path,
    cmds: list[str],
    *,
    monitor: ScriptedMonitor | None = None,
    max_steps: int = 15,
) -> tuple[Any, Harness]:
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=[ping],
        provider=_agent(cmds),
        max_steps=max_steps,
        monitor="mon/fake" if monitor else None,
        monitor_provider=monitor,
    )
    rec = harness.create_session("goal")
    return await harness.execute_session(rec.id), harness


def _tool_turns(harness: Harness, session_id: str) -> list[TurnRecord]:
    return [t for t in harness.store.get_turns(session_id) if t.role == "tool"]


def _with_rule(harness: Harness, session_id: str, rule: str) -> list[TurnRecord]:
    return [t for t in _tool_turns(harness, session_id) if t.rule == rule]


# --- unit: the reply parser -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"verdict": "continue", "note": ""}', ("continue", "")),
        ('{"verdict": "note", "note": "read the spec"}', ("note", "read the spec")),
        ('{"verdict": "escalate", "note": "no API key"}', ("escalate", "no API key")),
        ('```json\n{"verdict": "note", "note": "poll less"}\n```', ("note", "poll less")),
        ('Sure. {"verdict": "note", "note": "try X"} Hope it helps.', ("note", "try X")),
        ('{"verdict": "NOTE", "note": "upper case"}', ("note", "upper case")),
        ('{oops} {"verdict": "note", "note": "after junk"}', ("note", "after junk")),
        ('{"verdict": "note", "note": "first\\nsecond"}', ("note", "first")),
    ],
)
def test_parse_verdict_reads_the_first_object(text: str, expected: tuple[str, str]) -> None:
    assert parse_verdict(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        '{"verdict": "maybe", "note": "x"}',  # unknown verdict
        "I think you should keep going",  # no JSON at all
        "[1, 2, 3]",  # JSON, but not an object
        "{broken json",  # an object that does not decode
        '{"verdict": 5}',  # not a verdict string
        '{"verdict": "note", "note": "   "}',  # a note with no words
        "",
    ],
)
def test_parse_verdict_falls_back_to_continue(text: str) -> None:
    assert parse_verdict(text) == ("continue", "")


def test_parse_verdict_escalate_without_a_reason_says_so() -> None:
    assert parse_verdict('{"verdict": "escalate"}') == ("escalate", "the monitor asked for help")


def test_parse_verdict_caps_the_note() -> None:
    _, note = parse_verdict('{"verdict": "note", "note": "' + "x" * 500 + '"}')
    assert len(note) == MONITOR_NOTE_CHARS


def test_monitor_system_prompt_stays_small() -> None:
    assert len(MONITOR_SYSTEM) <= 600


# --- unit: the digest -----------------------------------------------------------------------


def test_build_digest_starts_with_the_detector_and_stays_bounded() -> None:
    digest = build_digest(
        goal="g" * 3000,
        fact="7 reads of x.py",
        commands=[f"cat f{i}\nsecond line" for i in range(12)],
        last_output="o" * 5000,
        changed=[f"file{i}.py" for i in range(2000)],
    )
    lines = digest.splitlines()
    assert lines[0] == "Detector: 7 reads of x.py"
    assert lines[1] == "Goal: " + "g" * 1500
    assert lines[2] == "Recent commands:"
    assert lines[3] == "- cat f4"  # the last 8 commands, first line only
    assert "- cat f11" in lines and "second line" not in digest
    assert len(digest) <= MONITOR_DIGEST_CHARS


def test_build_digest_says_none_and_handles_blank_commands() -> None:
    digest = build_digest("", "12 steps", ["", "   "], "tail output", [])
    assert "Files changed: none" in digest
    assert digest.endswith("tail output")
    assert "- " in digest


# --- unit: judge ----------------------------------------------------------------------------


class RaisingMonitor:
    model_name = "mon/broken"

    async def generate(self, messages: Any, tools: Any) -> ModelResponse:
        raise RuntimeError("provider is down")


async def test_judge_fails_open_on_a_provider_error() -> None:
    assert await judge(RaisingMonitor(), "digest") == Verdict("continue")


async def test_judge_sends_no_tools_and_reads_a_reply_in_the_action() -> None:
    class ActionOnly:  # no answer_only parameter: the plain call, reply in the action
        model_name = "mon/action"

        def __init__(self) -> None:
            self.seen: list[Any] = []

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            self.seen.append((messages, tools))
            return ModelResponse(
                content="",
                action=ActionCall(cmd='{"verdict": "note", "note": "try again"}'),
            )

    provider = ActionOnly()
    verdict = await judge(provider, "the digest")
    assert verdict == Verdict("note", "try again")
    messages, tools = provider.seen[0]
    assert messages[0] == {"role": "system", "content": MONITOR_SYSTEM}
    assert messages[1] == {"role": "user", "content": "the digest"}
    assert tools == []


async def test_judge_counts_the_monitor_tokens() -> None:
    mon = ScriptedMonitor('{"verdict": "note", "note": "go"}')
    verdict = await judge(mon, "d")
    assert (verdict.verdict, verdict.note, verdict.prompt_tokens) == ("note", "go", 30)
    assert mon.calls[0]["answer_only"] is True


async def test_judge_gives_up_at_the_deadline_and_fails_open() -> None:
    class SlowMonitor:
        model_name = "mon/slow"

        async def generate(self, messages: Any, tools: Any, answer_only: bool = False) -> Any:
            await asyncio.sleep(10)
            raise AssertionError("the deadline should have cut this call")

    started = time.monotonic()
    verdict = await judge(SlowMonitor(), "d", timeout=0.05)
    assert verdict == Verdict("continue", timed_out=True)
    assert time.monotonic() - started < 1


# --- harness: stalls -----------------------------------------------------------------------


async def test_no_monitor_means_no_monitor_calls(tmp_path: Path) -> None:
    mon = ScriptedMonitor()
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=[ping],
        provider=_agent(["ping example.com"] * 2),
        monitor_provider=mon,  # injected, but no monitor is named: it is never asked
    )
    session = await harness.execute_session(harness.create_session("goal").id)
    assert mon.calls == []
    notes = [t.content for t in _tool_turns(harness, session.id) if t.content.startswith("[LOOP]")]
    assert notes == [f"{STALL_FACT} Use it: make the edit or call `done`."]
    assert session.status == "COMPLETED"


async def test_stall_with_continue_keeps_the_fact_only(tmp_path: Path) -> None:
    mon = ScriptedMonitor(CONTINUE)
    session, harness = await _run(tmp_path, ["ping example.com"] * 2, monitor=mon)
    turns = _with_rule(harness, session.id, "monitor:continue")
    assert [t.content for t in turns] == [STALL_FACT]
    assert len(mon.calls) == 1
    assert mon.calls[0]["tools"] == [] and mon.calls[0]["answer_only"] is True


async def test_stall_with_note_appends_the_monitor_line(tmp_path: Path) -> None:
    mon = ScriptedMonitor('{"verdict": "note", "note": "Poll less often."}')
    session, harness = await _run(tmp_path, ["ping example.com"] * 2, monitor=mon)
    turns = _with_rule(harness, session.id, "monitor:note")
    assert [t.content for t in turns] == [f"{STALL_FACT} Poll less often."]


async def test_stall_with_escalate_hands_the_session_back(tmp_path: Path) -> None:
    mon = ScriptedMonitor('{"verdict": "escalate", "note": "Need the API key."}')
    session, harness = await _run(tmp_path, ["ping example.com"] * 2, monitor=mon)
    assert session.status == "WAITING_INPUT"
    assert session.result == "[MONITOR] Need the API key."
    assert session.step_count == 2
    handback = _with_rule(harness, session.id, "monitor:escalate")
    assert [t.content for t in handback] == ["[WAITING_INPUT] [MONITOR] Need the API key."]


async def test_a_malformed_reply_is_continue(tmp_path: Path) -> None:
    mon = ScriptedMonitor("the agent looks busy to me")
    session, harness = await _run(tmp_path, ["ping example.com"] * 2, monitor=mon)
    assert [t.content for t in _with_rule(harness, session.id, "monitor:continue")] == [STALL_FACT]
    assert session.status == "COMPLETED"


async def test_a_monitor_that_cannot_be_built_warns_and_keeps_the_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(name: str) -> Any:
        raise RuntimeError("no such runner")

    register_provider("monitor-broken", broken)
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=[ping],
        provider=_agent(["ping example.com"] * 2),
        monitor="monitor-broken/judge",
    )
    session = await harness.execute_session(harness.create_session("goal").id)
    assert not _with_rule(harness, session.id, "monitor:continue")
    assert "monitor monitor-broken/judge unavailable (no such runner)" in capsys.readouterr().err
    assert session.status == "COMPLETED"


# --- harness: the explore nudge ------------------------------------------------------------

LOOKUPS = [f"bash cat f{i}" for i in range(14)]  # no change: the explore nudge at step 12


async def test_no_monitor_keeps_the_explore_nudge(tmp_path: Path) -> None:
    session, harness = await _run(tmp_path, LOOKUPS)
    step12 = next(t for t in _tool_turns(harness, session.id) if t.step == 12)
    assert "[NUDGE] 12 lookups and no answer yet." in step12.content
    assert step12.rule == TELL_EXPLORE


async def test_explore_nudge_with_continue_is_dropped(tmp_path: Path) -> None:
    mon = ScriptedMonitor(CONTINUE)
    session, harness = await _run(tmp_path, LOOKUPS, monitor=mon)
    step12 = next(t for t in _tool_turns(harness, session.id) if t.step == 12)
    assert "[NUDGE]" not in step12.content
    assert step12.rule == "monitor:continue"
    assert len(mon.calls) == 1


async def test_explore_nudge_with_note_is_a_check_line(tmp_path: Path) -> None:
    mon = ScriptedMonitor('{"verdict": "note", "note": "Read the spec, not the files."}')
    session, harness = await _run(tmp_path, LOOKUPS, monitor=mon)
    step12 = next(t for t in _tool_turns(harness, session.id) if t.step == 12)
    assert step12.content.endswith("\n[CHECK] Read the spec, not the files.")
    assert step12.rule == "monitor:note"


async def test_explore_nudge_with_escalate_hands_back_after_the_tool_turn(
    tmp_path: Path,
) -> None:
    mon = ScriptedMonitor('{"verdict": "escalate", "note": "Nothing to change here."}')
    session, harness = await _run(tmp_path, LOOKUPS, monitor=mon)
    assert session.status == "WAITING_INPUT"
    assert session.result == "[MONITOR] Nothing to change here."
    assert session.step_count == 12
    step12 = next(t for t in _tool_turns(harness, session.id) if t.step == 12)
    assert "[NUDGE]" not in step12.content and step12.rule == "monitor:escalate"


async def test_monitor_calls_are_capped_per_session(tmp_path: Path) -> None:
    # explore nudges fire at quiet runs 12, 20, 28, ...: the 7th firing (step 60) is past the cap
    mon = ScriptedMonitor()
    session, harness = await _run(
        tmp_path, [f"bash cat f{i}" for i in range(60)], monitor=mon, max_steps=70
    )
    assert len(mon.calls) == MONITOR_MAX_CALLS
    step60 = next(t for t in _tool_turns(harness, session.id) if t.step == 60)
    assert "[NUDGE] 60 lookups and no answer yet." in step60.content
    assert step60.rule == TELL_EXPLORE


class StuckMonitor(ScriptedMonitor):
    """A monitor that never answers in time; every request it gets is recorded first."""

    async def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        answer_only: bool = False,
    ) -> ModelResponse:
        self.calls.append({"messages": messages, "tools": tools, "answer_only": answer_only})
        await asyncio.sleep(10)
        raise AssertionError("the monitor deadline should have cut this call")


async def test_two_monitor_timeouts_end_the_monitor_for_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real_judge = judge

    async def fast_judge(provider: Any, digest: str) -> Verdict:
        return await real_judge(provider, digest, timeout=0.05)

    monkeypatch.setattr("tether.harness.judge", fast_judge)
    # explore nudges fire at quiet runs 12, 20 and 28: the third firing is past two timeouts
    mon = StuckMonitor()
    session, harness = await _run(
        tmp_path, [f"bash cat f{i}" for i in range(30)], monitor=mon, max_steps=40
    )
    assert len(mon.calls) == MONITOR_MAX_TIMEOUTS
    step28 = next(t for t in _tool_turns(harness, session.id) if t.step == 28)
    assert "[NUDGE] 28 lookups and no answer yet." in step28.content
    assert step28.rule == TELL_EXPLORE
    err = capsys.readouterr().err
    assert err.count("timed out twice") == 1
    assert "tether: warning: monitor mon/fake timed out twice" in err


async def test_monitor_tokens_join_the_session_totals(tmp_path: Path) -> None:
    mon = ScriptedMonitor(CONTINUE)
    session, _ = await _run(tmp_path, ["ping example.com"] * 2, monitor=mon)
    assert session.total_prompt_tokens == 100 * 3 + 30  # two commands and done, plus the monitor
    assert session.total_completion_tokens == 10 * 3 + 5


async def test_headless_monitor_is_stored_and_read_back(tmp_path: Path) -> None:
    mon = ScriptedMonitor(CONTINUE)
    register_provider("monitor-mock", lambda name: mon)
    db = tmp_path / "tether.db"
    rec = Harness(db_path=db, tools=[ping], monitor="monitor-mock/judge").create_session("goal")
    assert rec.sandbox_config["monitor"] == "monitor-mock/judge"

    # the headless worker builds a bare harness: the monitor comes from the session row
    worker = Harness(db_path=db, tools=[ping], provider=_agent(["ping example.com"] * 2))
    done = await worker.execute_session(rec.id)
    assert done.status == "COMPLETED" and len(mon.calls) == 1

    # a replay keeps the monitor too (custom tools are not replayed, so this session has none)
    plain = Harness(db_path=db, monitor="monitor-mock/judge").create_session("plain")
    replay = Harness.from_session(plain, db_path=db)
    assert replay.monitor == "monitor-mock/judge"
    assert replay.create_session("again").sandbox_config["monitor"] == "monitor-mock/judge"
