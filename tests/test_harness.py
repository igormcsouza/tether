"""Unit tests for tether/harness.py (agent loop, loop-stall breaker, worker spawn, recovery)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import FakeScriptedProvider
from tether import ActionCall, Harness, ModelResponse, register_provider, tool
from tether.decorator import ToolSpec
from tether.harness import detect_cycle, is_quiet, read_target, spawn_detached_worker
from tether.providers.base import ProviderError
from tether.store import SQLiteStore


async def test_deterministic_loop_stall_breaker(tmp_path: Path) -> None:
    """Verify consecutive identical commands trigger a deterministic [LOOP DETECTED] nudge."""
    call_count = 0

    @tool(name="ping", description="Ping a host")
    def ping(host: str) -> str:
        nonlocal call_count
        call_count += 1
        return f"pong from {host}"

    provider = FakeScriptedProvider(
        [
            ModelResponse(
                content="",
                action=ActionCall(cmd="ping"),
                prompt_tokens=100,
                completion_tokens=20,
            ),
            ModelResponse(
                content="",
                action=ActionCall(cmd="edit view missing_file_xyz.txt"),
                prompt_tokens=110,
                completion_tokens=20,
            ),
            ModelResponse(
                content="",
                action=ActionCall(cmd="ping example.com"),
                prompt_tokens=120,
                completion_tokens=25,
            ),
            ModelResponse(
                content="",
                action=ActionCall(cmd="ping example.com"),
                prompt_tokens=130,
                completion_tokens=25,
            ),
            ModelResponse(
                content="",
                action=ActionCall(cmd="done", stdin="Recovered from loop"),
                prompt_tokens=140,
                completion_tokens=30,
            ),
        ]
    )
    harness = Harness(db_path=tmp_path / "tether.db", tools=[ping, "edit"], provider=provider)
    session = await harness.run("Ping example.com once")
    assert session.status == "COMPLETED"
    assert session.result == "Recovered from loop"
    assert call_count == 1
    assert session.total_prompt_tokens == 600
    assert session.total_completion_tokens == 120
    turns = [t for t in harness.store.get_turns(session.id) if t.role == "assistant"]
    assert [t.event_type for t in turns] == [
        "syntax_error",
        "tool_error",
        "ok",
        "loop_stall",
        "completed",
    ]
    step5_prompt = "\n".join(m["content"] for m in provider.recorded_calls[4])
    assert "[LOOP DETECTED]" in step5_prompt


async def test_harness_lifecycle_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover worker spawn, skill resolution, late inbox messages, max_steps, and provider errors."""
    store = SQLiteStore(db_path=tmp_path / "tether.db")
    s1 = store.create_session("Goal 1")

    monkeypatch.setattr(
        "tether.harness.subprocess.Popen",
        lambda *a, **kw: type("FakePopen", (), {"pid": 4242})(),
    )
    assert spawn_detached_worker(tmp_path / "tether.db", s1.id) == 4242

    sk_dir = tmp_path / "skills"
    sk_dir.mkdir(exist_ok=True)
    (sk_dir / "helper.md").write_text(
        "---\nname: helper\nmodel: ollama/qwen3.5:9b\ntools: [web]\n---\nHelp instructions",
        encoding="utf-8",
    )
    custom_sk = sk_dir / "custom_sk"
    custom_sk.mkdir(exist_ok=True)
    (custom_sk / "SKILL.md").write_text(
        "---\nname: custom_sk\ndescription: Custom\ntools: [web, custom-op]\n---\nUse custom-op.",
        encoding="utf-8",
    )
    (custom_sk / "tools.py").write_text(
        "from tether import tool\n"
        "@tool(name='custom-op')\n"
        "def custom_op() -> str:\n"
        "    return 'ok'\n",
        encoding="utf-8",
    )

    def plain_fn(x: str) -> str:
        return x

    h = Harness(
        db_path=tmp_path / "tether.db",
        skill="helper",
        tools=[plain_fn, plain_fn, ToolSpec("t2", "d", plain_fn, [], False, False)],
        skill_search_dirs=[sk_dir],
    )
    h2 = Harness(db_path=tmp_path / "tether.db", tools="all")
    assert "web" in h2._enabled_tool_names

    sid_spawned = h.spawn("Spawned goal")
    assert sid_spawned.startswith("ses_")

    with pytest.raises(ValueError, match="not found"):
        await h.send("ses_missing", "msg")
    with pytest.raises(ValueError, match="not found"):
        await h.execute_session("ses_missing")

    store.update_session(sid_spawned, status="RUNNING", pid=os.getpid())
    assert (await h.send(sid_spawned, "while running")).status == "RUNNING"
    store.update_session(sid_spawned, status="COMPLETED")
    monkeypatch.setattr("tether.harness.spawn_detached_worker", lambda *a, **kw: os.getpid())
    assert (await h.send(sid_spawned, "resume headless", headless=True)).status == "PENDING"

    step_idx = 0

    class ScriptedProvider:
        model_name = "qwen3.5:9b"

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            nonlocal step_idx
            step_idx += 1
            if step_idx == 1:
                return ModelResponse(content="Thinking out loud without calling act")
            if step_idx == 2:
                store.enqueue_inbox(s_nudge.id, "Wait, add one more detail!")
                return ModelResponse(content="", action=ActionCall(cmd="done", stdin="First draft"))
            return ModelResponse(content="", action=ActionCall(cmd="done", stdin="Final draft"))

    register_provider("harness-mock", lambda name: ScriptedProvider())
    h_nudge = Harness(
        db_path=tmp_path / "tether.db",
        model="harness-mock/qwen",
        provider=ScriptedProvider(),
        max_steps=5,
        skill_search_dirs=[sk_dir],
    )
    s_nudge = h_nudge.create_session("Nudge & late inbox test")
    store.update_session(s_nudge.id, status="PENDING")
    s_with_skill = store.create_session(
        "Skill session", model="harness-mock/qwen", skill="custom_sk"
    )

    done_rec = await h_nudge.execute_session(s_nudge.id)
    assert done_rec.status == "COMPLETED" and done_rec.result == "Final draft"

    step_idx = 2
    done_sk = await h_nudge.execute_session(s_with_skill.id)
    assert done_sk.status == "COMPLETED"

    class NeverDoneProvider:
        model_name = "qwen3.5:9b"

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            return ModelResponse(content="Still thinking...")

    h_max = Harness(db_path=tmp_path / "tether.db", provider=NeverDoneProvider(), max_steps=2)
    s_max = await h_max.run("Never finishes")
    assert s_max.status == "WAITING_INPUT" and "out of steps" in (s_max.result or "")

    class CrashProvider:
        model_name = "qwen3.5:9b"

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            raise RuntimeError("provider exploded")

    h_crash = Harness(db_path=tmp_path / "tether.db", provider=CrashProvider(), max_steps=2)
    s_crash = await h_crash.run("Crash test")
    assert s_crash.status == "FAILED" and "provider exploded" in (s_crash.result or "")


async def test_pre_done_verification_gates_and_self_healing(tmp_path: Path) -> None:
    """Verify failing pre-done gate blocks completion, feeds stderr back, and self-heals."""
    from tether.sandbox import SandboxPolicy

    ws = tmp_path / "ws"
    ws.mkdir()
    target_file = ws / "module.py"
    target_file.write_text("VALUE = 1\n", encoding="utf-8")

    provider = FakeScriptedProvider(
        [
            # Step 1: Agent prematurely calls done while VALUE != 42
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="Premature completion")),
            # Step 2: Agent sees [VERIFICATION GATE FAILED] and fixes module.py
            ModelResponse(
                content="",
                action=ActionCall(cmd="edit write module.py", stdin="VALUE = 42\n"),
            ),
            # Step 3: Agent calls done again; gate now exits 0
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="Verified deliverable")),
        ]
    )

    sandbox = SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False)
    gate_cmd = "python3 -c 'import module, sys; sys.exit(0 if module.VALUE == 42 else 1)'"
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit"],
        verify=[gate_cmd],
        sandbox=sandbox,
        provider=provider,
    )

    session = await harness.run("Set VALUE = 42 in module.py")
    assert session.status == "COMPLETED"
    assert session.result == "Verified deliverable"
    assert session.step_count == 3

    # Verify step 2 prompt included the deterministic verification gate failure diagnostic
    step2_prompt = "\n".join(m["content"] for m in provider.recorded_calls[1])
    assert "[VERIFICATION GATE FAILED:" in step2_prompt
    assert "Fix the reported issues before calling `done` again." in step2_prompt


async def test_bare_done_still_runs_verification_gates(tmp_path: Path) -> None:
    """A bare `done` completes the session only once the gates pass (#169)."""
    from tether.sandbox import SandboxPolicy

    ws = tmp_path / "ws_bare"
    ws.mkdir()
    (ws / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    provider = FakeScriptedProvider(
        [
            ModelResponse(content="", action=ActionCall(cmd="done")),
            ModelResponse(
                content="", action=ActionCall(cmd="edit write module.py", stdin="VALUE = 42\n")
            ),
            ModelResponse(content="", action=ActionCall(cmd="done")),
        ]
    )
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["edit"],
        verify=["python3 -c 'import module, sys; sys.exit(0 if module.VALUE == 42 else 1)'"],
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=provider,
    )
    session = await harness.run("Set VALUE = 42 in module.py")
    assert session.status == "COMPLETED" and session.step_count == 3
    assert session.result == "Done."
    assert "[VERIFICATION GATE FAILED:" in "\n".join(
        m["content"] for m in provider.recorded_calls[1]
    )


async def test_verification_gate_circuit_breaker_and_skill_verify(tmp_path: Path) -> None:
    """Verify circuit breaker trips on consecutive gate failures and skills declare verify gates."""
    from tether.sandbox import SandboxPolicy

    ws = tmp_path / "ws_cb"
    ws.mkdir()
    sk_dir = tmp_path / "skills"
    sk_dir.mkdir()
    (sk_dir / "strict.md").write_text(
        "---\n"
        "name: strict\n"
        "description: Strict verifier\n"
        "tools: [bash]\n"
        "verify:\n"
        "  - python3 -c \"import sys; print('X' * 2500); sys.exit(2)\"\n"
        "---\n"
        "Always pass verification.",
        encoding="utf-8",
    )

    provider = FakeScriptedProvider(
        [
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="Try 1")),
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="Try 2")),
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="Try 3")),
        ]
    )

    sandbox = SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False)
    harness = Harness(
        db_path=tmp_path / "tether.db",
        skill="strict",
        verify="echo ok",
        max_verify_failures=2,
        sandbox=sandbox,
        provider=provider,
        skill_search_dirs=[sk_dir],
    )
    session = await harness.run("Test circuit breaker")
    assert session.status == "FAILED"
    assert "consecutive times" in (session.result or "")
    assert session.step_count == 2

    # Also test sandbox violation inside verification gate (e.g., blocked sudo command)
    bad_gate_provider = FakeScriptedProvider(
        [
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="Try bad gate")),
        ]
    )
    h_bad = Harness(
        db_path=tmp_path / "tether.db",
        verify=["sudo rm -rf /"],
        max_verify_failures=1,
        sandbox=sandbox,
        provider=bad_gate_provider,
    )
    s_bad = await h_bad.run("Bad gate command")
    assert s_bad.status == "FAILED"


@pytest.mark.parametrize(
    "gate",
    ["sudo rm -rf /", "exit 127", "exit 124"],
    ids=["sandbox_violation", "127", "timeout"],
)
async def test_broken_gate_fails_immediately_as_gate_error(tmp_path: Path, gate: str) -> None:
    """A gate that errors (not fails) ends the session at once with gate_error and exit 3."""
    from tether.api import exit_code, failure_info
    from tether.sandbox import SandboxPolicy

    provider = FakeScriptedProvider(
        [ModelResponse(content="", action=ActionCall(cmd="done", stdin="x"))] * 3
    )
    harness = Harness(
        db_path=tmp_path / "tether.db",
        verify=[gate],
        max_verify_failures=3,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
        provider=provider,
    )
    session = await harness.run("Broken gate")
    assert session.status == "FAILED"
    assert session.step_count == 1
    assert f"Verification gate `{gate}` misconfigured:" in (session.result or "")
    fail = failure_info(session)
    assert fail is not None and fail["kind"] == "gate" and fail["gate"] == gate
    assert exit_code(session) == 3
    turns = harness.store.get_turns(session.id)
    assert [t.event_type for t in turns if t.role == "assistant"] == ["gate_error"]
    assert "misconfigured, not your work" in turns[-1].content


async def test_missing_gate_program_fails_at_precheck(tmp_path: Path) -> None:
    """A gate whose program does not exist fails before the first model call (#82)."""
    from tether.sandbox import SandboxPolicy

    provider = FakeScriptedProvider(
        [ModelResponse(content="", action=ActionCall(cmd="done", stdin="x"))] * 3
    )
    harness = Harness(
        db_path=tmp_path / "tether.db",
        verify=["tether_no_such_cmd_xyz"],
        max_verify_failures=3,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
        provider=provider,
    )
    session = await harness.run("Missing program")
    assert session.status == "FAILED"
    assert session.step_count == 0
    assert "Verification gate misconfigured" in session.result


async def test_normal_nonzero_gate_still_retries_as_gate_fail(tmp_path: Path) -> None:
    """A gate command that ran and exited non-zero stays a retryable gate_fail."""
    from tether.sandbox import SandboxPolicy

    provider = FakeScriptedProvider(
        [ModelResponse(content="", action=ActionCall(cmd="done", stdin="x"))] * 2
    )
    harness = Harness(
        db_path=tmp_path / "tether.db",
        verify=["exit 2"],
        max_verify_failures=2,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
        provider=provider,
    )
    session = await harness.run("Real failure")
    assert session.status == "FAILED"
    assert session.step_count == 2
    assert "failed 2 consecutive times" in (session.result or "")
    events = [t.event_type for t in harness.store.get_turns(session.id) if t.role == "assistant"]
    assert events == ["gate_fail", "gate_fail"]


async def test_waiting_input_and_interactive_inquiry(tmp_path: Path) -> None:
    """Verify `done --ask` pauses in WAITING_INPUT, handles late inbox, and resumes on `send`."""
    store = SQLiteStore(db_path=tmp_path / "tether.db")
    provider = FakeScriptedProvider(
        [
            # Step 1: Agent asks a clarifying question via done --ask
            ModelResponse(
                content="",
                action=ActionCall(cmd="done --ask", stdin="Target environment: staging or prod?"),
            ),
            # Step 2 (after user answers via send): Agent completes task
            ModelResponse(
                content="",
                action=ActionCall(cmd="done", stdin="Deployed to staging as requested."),
            ),
        ]
    )
    harness = Harness(db_path=tmp_path / "tether.db", provider=provider)
    paused = await harness.run("Deploy the service")
    assert paused.status == "WAITING_INPUT"
    assert paused.result == "Target environment: staging or prod?"
    assert "waiting for input" in store.get_session_digest(paused.id)

    resumed = await harness.send(paused.id, "Use staging.")
    assert resumed.status == "COMPLETED"
    assert resumed.result == "Deployed to staging as requested."
    step2_prompt = "\n".join(m["content"] for m in provider.recorded_calls[1])
    assert "[WAITING_INPUT] Target environment: staging or prod?" in step2_prompt
    assert "[Follow-up instruction]: Use staging." in step2_prompt

    # Also verify late inbox arrival during `done --ask` continues without suspending
    late_step = 0

    class LateInboxAskProvider:
        model_name = "qwen3.5:9b"

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            nonlocal late_step
            late_step += 1
            if late_step == 1:
                store.enqueue_inbox(s_late.id, "Already answered: use Python 3.12")
                return ModelResponse(
                    content="",
                    action=ActionCall(cmd="done --ask 'Which Python version?'"),
                )
            return ModelResponse(content="", action=ActionCall(cmd="done 'Used Python 3.12'"))

    h_late = Harness(db_path=tmp_path / "tether.db", provider=LateInboxAskProvider())
    s_late = h_late.create_session("Late inbox on ask")
    done_late = await h_late.execute_session(s_late.id)
    assert done_late.status == "COMPLETED"
    assert done_late.result == "Used Python 3.12"


def test_detect_cycle_patterns() -> None:
    a, b, c, d = ("a", None), ("b", None), ("c", None), ("d", None)
    assert detect_cycle([a, b, a, b, a, b]) == ["a", "b"]
    assert detect_cycle([d, a, b, c, a, b, c]) == ["a", "b", "c"]
    assert detect_cycle([a, b, a, b]) is None  # test/view/test/view is normal work
    assert detect_cycle([a, b, c, a, b]) is None
    assert detect_cycle([a, a, a, a, a, a]) is None  # identical run is loop_stall's job
    assert detect_cycle([a, b, c, d]) is None
    assert detect_cycle([a, b, a, b, a, b], window=5) is None  # window cuts the history
    # rm input / rm output / write / cat, twice: a 4-step loop that changes nothing (#173)
    assert detect_cycle([a, b, c, d, a, b, c, d]) == ["a", "b", "c", "d"]
    assert detect_cycle([b, c, d, a, b, c, d]) is None  # one repeat and a bit is not a cycle


class _Run:
    def __init__(self, session: Any, provider: Any, events: list[str], calls: list[str]) -> None:
        self.session, self.provider, self.events, self.calls = session, provider, events, calls


class _InboxOnCall(FakeScriptedProvider):
    """Enqueues a follow-up message while generating the `at`-th reply."""

    def __init__(self, responses: list[ModelResponse], store: SQLiteStore, at: int) -> None:
        super().__init__(responses)
        self.store, self.at, self.session_id = store, at, ""
        self.answer_only: list[bool] = []

    async def generate(
        self, messages: Any, tools: Any, *, answer_only: bool = False
    ) -> ModelResponse:
        self.answer_only.append(answer_only)
        if len(self.recorded_calls) + 1 == self.at:
            self.store.enqueue_inbox(self.session_id, "keep going")
        return await super().generate(messages, tools)


async def _run_commands(
    tmp_path: Path, cmds: list[str], inbox_at: int = 0, max_steps: int = 15
) -> _Run:
    calls: list[str] = []

    @tool(name="ping", description="Ping a host")
    def ping(host: str) -> str:
        calls.append(host)
        return "pong"

    script = [
        ModelResponse(content="", action=ActionCall(cmd=c), prompt_tokens=10, completion_tokens=5)
        for c in cmds
    ]
    script.append(
        ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok"), prompt_tokens=10)
    )
    db = tmp_path / "tether.db"
    provider = _InboxOnCall(script, SQLiteStore(db_path=db), inbox_at)
    harness = Harness(db_path=db, tools=[ping], provider=provider, max_steps=max_steps)
    rec = harness.create_session("goal")
    provider.session_id = rec.id
    session = await harness.execute_session(rec.id)
    events = [t.event_type for t in harness.store.get_turns(session.id) if t.role == "assistant"]
    return _Run(session, provider, events, calls)


async def test_cycle_stall_three_command_cycle(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, [f"ping {h}.com" for h in "abcabc"])
    assert run.session.status == "COMPLETED"
    assert run.events == ["ok"] * 5 + ["cycle_stall", "completed"]
    assert run.calls == ["a.com", "b.com", "c.com", "a.com", "b.com"]
    nudge = "\n".join(m["content"] for m in run.provider.recorded_calls[6])
    assert "[CYCLE DETECTED]" in nudge
    assert "`ping a.com` -> `ping b.com` -> `ping c.com`" in nudge
    assert "may not have changed" in nudge


async def test_cycle_stall_two_command_cycle(tmp_path: Path) -> None:
    cmds = ["ping 1,40p", "ping 40,100p"] * 3
    run = await _run_commands(tmp_path, cmds)
    assert run.events == ["ok"] * 5 + ["cycle_stall", "completed"]


async def test_test_view_pairs_twice_do_not_cycle_stall(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, ["ping t", "ping v", "ping t", "ping v"])
    assert run.events == ["ok"] * 4 + ["completed"]
    assert len(run.calls) == 4


async def test_varied_commands_do_not_cycle_stall(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, [f"ping h{i}" for i in range(6)])
    assert "cycle_stall" not in run.events


async def test_identical_run_stays_loop_stall(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, ["ping x"] * 4)
    assert run.events == ["ok", "loop_stall", "loop_stall", "loop_stall", "completed"]


async def test_repeated_unknown_done_comma_is_a_loop_stall(tmp_path: Path) -> None:
    """`done,` is an unknown command, not a `done` call: the loop guard must still catch it."""
    run = await _run_commands(tmp_path, ["done,"] * 4)
    assert "loop_stall" in run.events


async def test_cycle_history_resets_on_inbox_message(tmp_path: Path) -> None:
    # Message consumed before step 5: a,b,a,b | a,b must not fire as a 6-action cycle.
    run = await _run_commands(tmp_path, ["ping a", "ping b"] * 3, inbox_at=4)
    assert "cycle_stall" not in run.events


async def test_cycle_history_resets_after_nudge(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, [f"ping {h}" for h in "abcabc" * 2])
    assert run.events == ["ok"] * 5 + ["cycle_stall"] + ["ok"] * 5 + ["cycle_stall", "completed"]


async def test_quiet_nudge_after_six_quiet_steps(tmp_path: Path) -> None:
    # First command is a change (ping), then 8 quiet commands (bash cat)
    # Nudge should appear on the 6th quiet command (bash cat f5)
    cmds = ["ping a.com"] + [f"bash cat f{i}" for i in range(8)]
    run = await _run_commands(tmp_path, cmds)

    # Check that exactly one observation contains the nudge
    observations = run.provider.store.list_observations(run.session.id)
    nudge_obs = [o for o in observations.values() if "[NUDGE]" in o.raw_output]
    assert len(nudge_obs) == 1, f"Expected exactly one nudge, got {len(nudge_obs)}"

    # The nudge should be on the 6th quiet command (step 7: ping + 6 quiet = step 7)
    # Observations are 1-indexed by step
    assert nudge_obs[0].step == 7, f"Nudge at step {nudge_obs[0].step}, expected 7"

    # Also verify is_quiet function directly
    from tether.harness import is_quiet

    assert is_quiet("bash cat x")
    assert not is_quiet("ping a.com")
    assert is_quiet("git diff")
    assert not is_quiet("git commit -m x")
    assert not is_quiet("")


async def test_empty_api_key_env_fails_session_naming_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "providers.yaml"
    cfg.write_text(
        "acme:\n  kind: openai\n  base_url: http://x/v1\n  api_key_env: ACME_KEY\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TETHER_PROVIDERS", str(cfg))
    for value in ("", None):  # empty and unset behave the same
        if value is None:
            monkeypatch.delenv("ACME_KEY", raising=False)
        else:
            monkeypatch.setenv("ACME_KEY", value)
        harness = Harness(db_path=tmp_path / "t.db", model="acme/m")
        rec = harness.create_session("goal")
        done = await harness.execute_session(rec.id)
        assert done.status == "FAILED" and done.result is not None
        assert done.result.startswith("Worker error: ProviderError:")
        assert "`ACME_KEY`" in done.result


async def test_resolve_value_error_fails_session_with_tool_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "providers.yaml"
    cfg.write_text("acme: [not, a, mapping]\n", encoding="utf-8")
    monkeypatch.setenv("TETHER_PROVIDERS", str(cfg))
    harness = Harness(db_path=tmp_path / "t.db", model="acme/m")
    rec = harness.create_session("goal")
    done = await harness.execute_session(rec.id)
    assert done.status == "FAILED" and done.result is not None
    assert done.result.startswith("Worker error: ValueError: providers.yaml")
    assert [t.event_type for t in harness.store.get_turns(rec.id)] == ["tool_error"]


async def test_send_extends_exhausted_session_ceiling(tmp_path: Path) -> None:
    """#75: `max_steps` is an absolute ceiling; resuming an exhausted session extends it."""

    class NeverDoneProvider:
        model_name = "qwen3.5:9b"

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            return ModelResponse(content="Still thinking...")

    h = Harness(db_path=tmp_path / "t.db", provider=NeverDoneProvider(), max_steps=3)
    first = await h.run("goal")
    assert (first.status, first.step_count, first.max_steps) == ("WAITING_INPUT", 3, 3)

    second = await h.send(first.id, "go on")
    assert (second.status, second.step_count, second.max_steps) == ("WAITING_INPUT", 6, 6)

    # a session paused early keeps its larger remaining budget (no extension)
    paused = h.create_session("g2")
    h.store.update_session(paused.id, status="WAITING_INPUT", step_count=1, max_steps=10)
    resumed = await h.send(paused.id, "continue")
    assert (resumed.step_count, resumed.max_steps) == (10, 10)


@pytest.mark.parametrize(
    ("cmd", "quiet"),
    [
        ("python3 -m unittest discover -s tests -t . 2>&1", True),
        ("bash python3 -m pytest -q", True),
        # built-in tools that only look things up are reads, not changes (#173)
        ('web search "brazil election news"', True),
        ("web fetch https://example.com", True),
        ("mem search budget", True),
        ("mem recall obs_3", True),
        ("agent status ses_1", True),
        ("agent wait ses_1 ses_2", True),
        ("agent read ses_1", True),
        ("agent query ses_1 totals", True),
        ("mem pin k v", False),
        ("agent spawn research it", False),
        ("agent send ses_1 more", False),
        ('python3 -c "print(1)"', True),
        ("python3 -c \"open('f','w').write('x')\"", False),
        ("cat a.py", True),
        ("cat > a.py << 'EOF'\nx\nEOF", False),
        ("pytest -q > out.txt", False),
        ("ls 2>&1", True),
        ("python3 cli.py report s.csv", False),
    ],
)
def test_is_quiet_counts_verification_not_writes(cmd: str, quiet: bool) -> None:
    from tether.harness import is_quiet

    assert is_quiet(cmd) is quiet


@pytest.mark.parametrize(
    ("cmd", "target"),
    [
        ("edit view a.py --lines 1:40", "a.py"),
        ("bash sed -n 1,40p src/a.py", "src/a.py"),
        ("cat a.py", "a.py"),
        ("grep -n foo a.py", "a.py"),
        ("edit write a.py", None),
        ("ls", None),
        ("pytest -q", None),
    ],
)
def test_read_target(cmd: str, target: str | None) -> None:
    assert read_target(cmd) == target


async def test_range_shifting_reads_warn_then_hand_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tether.harness.RANGE_STALL_READS", 3)
    cmds = [f"edit view a.py --lines {i}:{i + 9}" for i in range(1, 60)]
    run = await _run_commands(tmp_path, cmds, max_steps=60)
    assert run.session.status == "WAITING_INPUT"
    assert "[STUCK" in (run.session.result or "")  # after both restarts, handed back
    assert run.session.step_count < 60
    warn = "\n".join(m["content"] for m in run.provider.recorded_calls[3])
    assert "3 reads of `a.py`" in warn


async def test_a_change_resets_the_stall_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tether.harness.RANGE_STALL_READS", 2)
    reads = [f"edit view a.py --lines {i}:{i + 9}" for i in range(1, 7)]  # 3 warnings
    run = await _run_commands(tmp_path, [*reads, "ping x", *reads, "ping y"])
    assert run.session.status == "COMPLETED"
    assert run.events.count("cycle_stall") == 6


async def test_context_overflow_warns_once_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = [
        ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok"), prompt_tokens=10)
    ]
    db = tmp_path / "tether.db"
    harness = Harness(
        db_path=db, provider=_InboxOnCall(script, SQLiteStore(db), 0), max_context_tokens=20
    )
    rec = harness.create_session("goal")
    await harness.execute_session(rec.id)
    err = capsys.readouterr().err
    assert err.count("over --context-tokens 20") == 1
    assert "raise the budget" in err


async def test_explore_nudge_when_nothing_changes(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, [f"bash cat f{i}" for i in range(14)])  # no change at all
    obs = run.provider.store.list_observations(run.session.id)
    steps = [o.step for o in obs.values() if "[NUDGE] 12 lookups and no answer yet" in o.raw_output]
    assert steps == [12]


async def test_explore_nudge_repeats_while_the_model_only_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tether.harness.EXPLORE_NUDGE_STEPS", 2)
    monkeypatch.setattr("tether.harness.EXPLORE_NUDGE_EVERY", 3)
    run = await _run_commands(tmp_path, [f"bash cat f{i}" for i in range(9)])
    obs = run.provider.store.list_observations(run.session.id)
    lookups = "lookups and no answer yet"
    assert [o.step for o in obs.values() if lookups in o.raw_output] == [2, 5, 8]


async def test_explore_nudge_is_off_after_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tether.harness.EXPLORE_NUDGE_STEPS", 2)
    run = await _run_commands(tmp_path, ["ping a.com", "bash cat f0", "bash cat f1", "bash cat f2"])
    obs = run.provider.store.list_observations(run.session.id)
    assert not [o for o in obs.values() if "[NUDGE] No file changes in" in o.raw_output]


async def test_quiet_nudge_repeats_while_the_model_keeps_verifying(tmp_path: Path) -> None:
    # #132: change, then 22 distinct reads: hints at quiet steps 6, 14 and 22 (steps 7, 15, 23)
    run = await _run_commands(
        tmp_path, ["ping a.com"] + [f"bash cat f{i}" for i in range(22)], max_steps=30
    )
    obs = run.provider.store.list_observations(run.session.id)
    assert [o.step for o in obs.values() if "[NUDGE] No file changes for" in o.raw_output] == [
        7,
        15,
        23,
    ]


async def test_quiet_nudge_restarts_after_the_next_change(tmp_path: Path) -> None:
    cmds = ["ping a.com", *[f"bash cat f{i}" for i in range(6)], "ping b.com"]
    cmds += [f"bash cat g{i}" for i in range(6)]
    run = await _run_commands(tmp_path, cmds, max_steps=20)
    obs = run.provider.store.list_observations(run.session.id)
    nudges = [o.step for o in obs.values() if "[NUDGE] No file changes for" in o.raw_output]
    assert nudges == [7, 14]


async def test_no_steps_left_hint_for_tiny_budgets(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, [f"ping h{i}.com" for i in range(6)], max_steps=7)
    obs = run.provider.store.list_observations(run.session.id)
    assert not [o for o in obs.values() if "steps left" in o.raw_output]


@pytest.mark.parametrize(
    ("cmd", "quiet"),
    [
        ("awk 'NR>=470 && NR<=500 {printf \"%d:%s\\n\", NR, $0}' tether/cli.py", True),
        ("bash awk '/a/{n++} END{print n}' README.md", True),
        ("awk '{print $1 > \"out.txt\"}' f", False),
        ("awk 'BEGIN{system(\"rm x\")}'", False),
        ("awk '{print}' f | tee g", False),
        ("gawk -i inplace '{print}' f", False),
    ],
)
def test_awk_is_quiet_unless_it_writes(cmd: str, quiet: bool) -> None:
    assert is_quiet(cmd) is quiet
    assert (read_target(cmd) is not None) is quiet


@pytest.mark.parametrize(
    ("cmd", "quiet"),
    [
        ("grep -n x f; awk 'NR>=820 && NR<=856' f", True),  # `>=` is a comparison, not a redirect
        ("cat f | awk 'NR>5'", True),
        ("echo hi > out.txt", False),
        ("cat a >> b", False),
        ("ls >out", False),
    ],
)
def test_comparison_operators_are_not_redirects(cmd: str, quiet: bool) -> None:
    assert is_quiet(cmd) is quiet


async def test_provider_hint_reaches_the_model_and_the_session_continues(tmp_path: Path) -> None:
    provider = FakeScriptedProvider(
        [
            ModelResponse(content="", hint="Your last call was cut off."),
            ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok")),
        ]
    )
    harness = Harness(provider=provider, db_path=tmp_path / "t.db", max_steps=5)
    rec = await harness.run("go")
    assert rec.status == "COMPLETED"
    assert any("Your last call was cut off." in str(m) for m in provider.recorded_calls[-1])


async def _stalled_after_a_change(tmp_path: Path, gate: str) -> Any:
    @tool(name="ping", description="Ping a host")
    def ping(host: str) -> str:
        return "pong"

    script = [
        ModelResponse(content="", action=ActionCall(cmd="ping x"), prompt_tokens=10)
        for _ in range(8)
    ]
    db = tmp_path / "tether.db"
    harness = Harness(db_path=db, tools=[ping], provider=FakeScriptedProvider(script), verify=gate)
    rec = harness.create_session("goal")
    return await harness.execute_session(rec.id)


async def test_stall_after_a_change_with_passing_gate_is_completed(tmp_path: Path) -> None:
    # #163: the work was done and checked; the model only forgot to call `done`
    session = await _stalled_after_a_change(tmp_path, "true")
    assert session.status == "COMPLETED" and "Finished by the harness" in (session.result or "")


async def test_stall_with_failing_gate_stays_failed(tmp_path: Path) -> None:
    session = await _stalled_after_a_change(tmp_path, "false")
    assert session.status == "FAILED" and (session.result or "").startswith("Verification gate")


class _FlakyProvider:
    """Raises ProviderError `fails` times, then calls done."""

    model_name = "qwen3.5:9b"

    def __init__(self, fails: int) -> None:
        self.fails = fails
        self.calls = 0

    async def generate(self, messages: Any, tools: Any) -> ModelResponse:
        self.calls += 1
        if self.calls <= self.fails:
            raise ProviderError("ollama model `qwen3.5:9b` unavailable after 3 attempts")
        return ModelResponse(content="", action=ActionCall(cmd="done ok"))


async def test_outage_is_retried_at_turn_level_then_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#171 floor: retry a provider outage once; #147: two failed calls in a row end the session."""
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("tether.harness.asyncio.sleep", fake_sleep)

    ok = _FlakyProvider(fails=1)
    done = await Harness(db_path=tmp_path / "a.db", provider=ok, max_steps=3).run("go")
    assert done.status == "COMPLETED" and ok.calls == 2 and len(sleeps) == 1

    dead = _FlakyProvider(fails=99)
    failed = await Harness(db_path=tmp_path / "b.db", provider=dead, max_steps=3).run("go")
    assert failed.status == "FAILED" and "unavailable after 3 attempts" in (failed.result or "")
    assert dead.calls == 2  # first try + 1 turn-level retry


async def _unfinished(tmp_path: Path, cmds: list[str], verify: list[str]) -> str:
    from tether.sandbox import SandboxPolicy

    script = [ModelResponse(content="", action=ActionCall(cmd=c)) for c in cmds]
    h = Harness(
        db_path=tmp_path / "t.db",
        tools=["edit"],
        provider=FakeScriptedProvider(script),
        max_steps=len(cmds),
        verify=verify,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
    )
    return (await h.run("goal")).result or ""


async def test_max_steps_result_reports_changes_and_gate(tmp_path: Path) -> None:
    """#171 floor: a session that never calls done still ends with something usable."""
    write = "edit write a.py\nprint(1)"
    res = await _unfinished(tmp_path, [write], ["false"])
    assert "[STUCK: out of steps (1) without calling `done`.]" in res
    assert "Changed: `edit write a.py" in res and "Gate `false` fails (exit 1)" in res
    (tmp_path / "ok").mkdir()
    assert "Finished by the harness" in await _unfinished(tmp_path / "ok", [write], ["true"])
    res = await _unfinished(tmp_path, ["ls"], [])
    assert "No change was made." in res


_PASSING_TEST = (
    "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
)
_FAILING_TEST = _PASSING_TEST.replace("pass\n", "self.fail('x')\n")


async def _green_run(tmp_path: Path, cmds: list[str], test_src: str = _PASSING_TEST) -> Any:
    from tether.sandbox import SandboxPolicy

    (tmp_path / "test_ok.py").write_text(test_src)
    provider = FakeScriptedProvider(
        [ModelResponse(content="", action=ActionCall(cmd=c)) for c in cmds]
    )
    h = Harness(
        db_path=tmp_path / "t.db",
        tools=["edit", "bash"],
        provider=provider,
        max_steps=len(cmds),
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
    )
    session = await h.run("goal")
    return session, provider


WRITE = "edit write a.txt\nx"
TEST = "python3 -m unittest test_ok"


async def test_green_tests_after_a_change_get_a_done_nudge(tmp_path: Path) -> None:
    """#177: a passing test run after the last change tells the model it may finish."""
    _, provider = await _green_run(tmp_path, [WRITE, TEST, "ls"])
    seen = "\n".join(m["content"] for m in provider.recorded_calls[2])
    assert "[NUDGE] Tests pass after your last change" in seen
    assert seen.count("Tests pass after your last change") == 1  # one-shot


async def test_failing_tests_get_no_done_nudge(tmp_path: Path) -> None:
    _, provider = await _green_run(tmp_path, [WRITE, TEST, "ls"], _FAILING_TEST)
    assert "Tests pass" not in "\n".join(m["content"] for m in provider.recorded_calls[2])


async def test_unfinished_session_with_green_last_test_is_completed(tmp_path: Path) -> None:
    """The model's own passing test run is an implicit gate when it never calls `done`."""
    session, _ = await _green_run(tmp_path, [WRITE, TEST, "ls"])
    assert session.status == "COMPLETED"
    assert (session.result or "").startswith("Finished by the harness")
    assert "python3 -m unittest test_ok" in (session.result or "")


async def test_a_change_after_the_green_run_cancels_it(tmp_path: Path) -> None:
    session, _ = await _green_run(tmp_path, [WRITE, TEST, "edit write b.txt\ny"])
    assert session.status == "WAITING_INPUT"
    assert "[STUCK: out of steps" in (session.result or "")


async def test_green_run_that_now_fails_stays_failed(tmp_path: Path) -> None:
    class Flip(FakeScriptedProvider):
        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            if len(self.recorded_calls) == 2:  # break the test between the green run and the end
                (tmp_path / "test_ok.py").write_text(_FAILING_TEST)
            return await super().generate(messages, tools)

    from tether.sandbox import SandboxPolicy

    (tmp_path / "test_ok.py").write_text(_PASSING_TEST)
    cmds = [WRITE, TEST, "ls"]
    provider = Flip([ModelResponse(content="", action=ActionCall(cmd=c)) for c in cmds])
    h = Harness(
        db_path=tmp_path / "t.db",
        tools=["edit", "bash"],
        provider=provider,
        max_steps=3,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
    )
    session = await h.run("goal")
    assert session.status == "WAITING_INPUT"
    assert "[STUCK: out of steps" in (session.result or "")


async def test_green_rerun_that_crashes_leaves_the_session_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tether.sandbox import SandboxPolicy

    (tmp_path / "test_ok.py").write_text(_PASSING_TEST)
    cmds = [WRITE, TEST, "ls"]
    real = SandboxPolicy.execute_bash_with_code
    calls = {"n": 0}

    async def flaky(self: SandboxPolicy, cmd: str, stdin: str | None = None) -> Any:
        calls["n"] += cmd == "python3 -m unittest test_ok"
        if calls["n"] > 1:  # the harness's final re-run of the model's own test command
            raise RuntimeError("sandbox gone")
        return await real(self, cmd, stdin)

    monkeypatch.setattr(SandboxPolicy, "execute_bash_with_code", flaky)
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    provider = FakeScriptedProvider(
        [ModelResponse(content="", action=ActionCall(cmd=c)) for c in cmds]
    )
    h = Harness(
        db_path=tmp_path / "t.db",
        tools=["edit", "bash"],
        provider=provider,
        max_steps=3,
        sandbox=sandbox,
    )
    session = await h.run("goal")
    assert session.status == "WAITING_INPUT"
    assert "[STUCK: out of steps" in (session.result or "")


async def test_read_only_stall_gets_one_wrap_up_turn_and_can_finish(tmp_path: Path) -> None:
    """A review that keeps re-reading is asked for its answer once, and that answer counts."""
    run = await _run_commands(tmp_path, ["ls"] * 5)  # 4 loop warnings, then `done` with "ok"
    assert run.session.status == "COMPLETED" and run.session.result == "ok"
    sent = "\n".join(m["content"] for m in run.provider.recorded_calls[5])
    assert "[WRAP UP]" in sent and "the file the task asked for" in sent


async def test_ignoring_the_wrap_up_restarts_twice_then_hands_back(tmp_path: Path) -> None:
    run = await _run_commands(tmp_path, ["ls"] * 45, max_steps=60)
    assert run.session.status == "WAITING_INPUT"
    assert "[STUCK at step" in (run.session.result or "")
    assert "after 2 restarts" in (run.session.result or "")
    sent = "\n".join(m["content"] for c in run.provider.recorded_calls for m in c)
    assert "[WRAP UP]" in sent and "[RESTART at step" in sent


async def test_changed_session_stall_gets_a_wrap_up_that_can_finish(tmp_path: Path) -> None:
    """A session that wrote its file and keeps `cat`-ing it is asked to call done."""
    run = await _run_commands(tmp_path, ["ping a.com", *["ls"] * 5])
    assert run.session.status == "COMPLETED" and run.session.result == "ok"
    sent = "\n".join(m["content"] for m in run.provider.recorded_calls[6])
    assert "[WRAP UP]" in sent and "what is done and what is left" in sent


async def test_wrap_up_after_a_change_is_an_answer_only_turn(tmp_path: Path) -> None:
    """AD-56: the model's reply to the wrap-up after a change comes from a call with no tools,
    so it cannot copy its last command; every other call keeps the tools."""
    run = await _run_commands(tmp_path, ["ping a.com", *["ls"] * 5])
    assert run.session.status == "COMPLETED"
    assert run.provider.answer_only == [False] * 6 + [True]


async def test_read_only_wrap_up_keeps_the_tools(tmp_path: Path) -> None:
    """A read-only session is asked to write its file: its wrap-up turn needs the tools."""
    run = await _run_commands(tmp_path, ["ls"] * 5)
    assert True not in run.provider.answer_only


async def test_ignoring_the_wrap_up_after_a_change_hands_back_what_was_tried(
    tmp_path: Path,
) -> None:
    run = await _run_commands(tmp_path, ["ping a.com", *["ls"] * 45], max_steps=60)
    assert run.session.status == "WAITING_INPUT"
    assert "[STUCK at step" in (run.session.result or "")
    assert "What was tried so far:" in (run.session.result or "")


ANSWER = (
    "Yes, there is news: after losing the election he left the country by land, then flew "
    "to the United States, according to several reports."
)


class _NoFinalAnswer(FakeScriptedProvider):
    """Empty reply on the final-answer turn: the prose kept earlier is the answer."""

    async def generate(self, messages, tools):
        if any("[FINAL ANSWER]" in str(m.get("content") or "") for m in messages):
            self.recorded_calls.append(list(messages))
            return ModelResponse(content="")
        return await super().generate(messages, tools)


async def _prose_then(tmp_path: Path, cmds: list[str], prose: str, max_steps: int) -> Any:
    @tool(name="ping", description="Ping a host")
    def ping(host: str) -> str:
        return "pong"

    script = [ModelResponse(content="", action=ActionCall(cmd="ping a"))]
    script += [ModelResponse(content=prose)]
    script += [ModelResponse(content="", action=ActionCall(cmd=c)) for c in cmds]
    provider = _NoFinalAnswer(script)
    h = Harness(db_path=tmp_path / "t.db", tools=[ping], provider=provider, max_steps=max_steps)
    return await h.run("goal"), provider


async def test_a_prose_answer_is_told_it_was_not_delivered(tmp_path: Path) -> None:
    """#173: a model that answers in plain text learns that only `done` delivers it."""
    _, provider = await _prose_then(tmp_path, ["ping b"], ANSWER, 3)
    sent = "\n".join(m["content"] for m in provider.recorded_calls[2])
    assert "was not delivered" in sent and 'act("done", stdin=' in sent


async def test_short_prose_keeps_the_plain_reminder(tmp_path: Path) -> None:
    _, provider = await _prose_then(tmp_path, ["ping b"], "Let me check.", 3)
    sent = "\n".join(m["content"] for m in provider.recorded_calls[2])
    assert "was not delivered" not in sent and "System reminder" in sent


async def test_a_session_out_of_steps_keeps_the_last_prose_answer(tmp_path: Path) -> None:
    session, _ = await _prose_then(tmp_path, ["ping b"], ANSWER, 3)
    assert session.status == "WAITING_INPUT"
    assert "never confirmed with `done`" in (session.result or "")
    assert ANSWER in (session.result or "")


async def test_a_stuck_session_keeps_the_last_prose_answer(tmp_path: Path) -> None:
    session, _ = await _prose_then(tmp_path, ["ping b"] * 45, ANSWER, 60)
    assert session.status == "WAITING_INPUT"
    assert "[STUCK at step" in (session.result or "")
    assert ANSWER in (session.result or "")


async def test_refused_edits_are_not_a_change(tmp_path: Path) -> None:
    # #318: a refused command ran nothing, so the harness must not finish "after its change"
    from tether.sandbox import SandboxPolicy

    target = tmp_path / "f.py"
    target.write_text("x = 1\n")
    refused = ActionCall(cmd="edit replace f.py --lines 1:1")
    harness = Harness(
        db_path=tmp_path / "t.db",
        tools=["edit"],
        provider=FakeScriptedProvider([ModelResponse(content="", action=refused)] * 40),
        verify="true",
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
    )
    session = await harness.execute_session(harness.create_session("goal").id)
    assert target.read_text() == "x = 1\n"
    assert session.status == "WAITING_INPUT"
    assert "Finished by the harness" not in (session.result or "")
    assert "No change was made" in (session.result or "")


async def _workspace_run(tmp_path: Path, cmds: list[tuple[str, str | None]], max_steps: int) -> Any:
    """Scripted run in a workspace-only sandbox; the script ends with a `done` if not stopped."""
    from tether.sandbox import SandboxPolicy

    script = [
        ModelResponse(content="", action=ActionCall(cmd=c, stdin=s), prompt_tokens=10)
        for c, s in cmds
    ]
    db = tmp_path / "t.db"
    h = Harness(
        db_path=db,
        tools=["edit", "bash"],
        provider=FakeScriptedProvider(script),
        max_steps=max_steps,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
    )
    rec = h.create_session("goal")
    session = await h.execute_session(rec.id)
    events = [t.event_type for t in h.store.get_turns(session.id) if t.role == "assistant"]
    return session, events


async def test_revisiting_two_versions_ends_by_the_stall_guard(tmp_path: Path) -> None:
    # AD-50 (shell-6): A, B, A, B... is a real byte change each step, but no progress
    flip = [("edit write report.md", "A" if i % 2 == 0 else "B") for i in range(80)]
    session, events = await _workspace_run(tmp_path, flip, max_steps=80)
    assert session.status == "WAITING_INPUT" and "[STUCK" in (session.result or "")
    assert session.step_count < 80, events
    assert "cycle_stall" in events and "loop_stall" in events


async def test_green_then_bare_echoes_finish_by_the_harness(tmp_path: Path) -> None:
    # AD-50 (bugfix-4): after green, echoes only talk; the stall guard ends the session
    test = "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"
    cmds = [("edit write test_t.py", test), ("python3 -m unittest test_t", None)]
    cmds += [(f"echo step {i}", None) for i in range(6)]
    session, events = await _workspace_run(tmp_path, cmds, max_steps=30)
    assert session.status == "COMPLETED"
    assert "Finished by the harness" in (session.result or "")
    assert session.step_count < 30, events
    assert events.count("loop_stall") == 4


async def test_redirected_echo_is_not_a_bare_echo(tmp_path: Path) -> None:
    cmds = [(f"echo hi > f{i}.txt", None) for i in range(5)] + [("done", "ok")]
    session, events = await _workspace_run(tmp_path, cmds, max_steps=10)
    assert "loop_stall" not in events
    assert session.result == "ok"


async def test_a_provider_that_substitutes_a_model_records_the_model_that_answered(
    tmp_path: Path,
) -> None:
    """Any provider that swaps the model (Ollama's TETHER_OLLAMA_FALLBACK) shows it by its
    model_name; the session records it with the same prefix, no vendor check (AD-5)."""

    class SwappingProvider:
        model_name = "asked:9b"

        async def generate(self, messages: Any, tools: Any) -> ModelResponse:
            self.model_name = "installed:4b"
            return ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok"))

    h = Harness(db_path=tmp_path / "t.db", model="anyvendor/asked:9b", provider=SwappingProvider())
    rec = h.create_session("goal")
    assert (await h.execute_session(rec.id)).model == "anyvendor/installed:4b"
