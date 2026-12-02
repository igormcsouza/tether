"""#199 point a repeated live read at the earlier output; #136 escalate loops."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import FakeScriptedProvider
from tether import ActionCall, Harness, ModelResponse
from tether.sandbox import SandboxPolicy


def _script(cmds: list[str]) -> list[ModelResponse]:
    steps = [ModelResponse(content="", action=ActionCall(cmd=c), prompt_tokens=10) for c in cmds]
    return [*steps, ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok"))]


async def _run(
    tmp_path: Path, cmds: list[str], tools: tuple[str, ...] = ("edit",)
) -> tuple[Harness, FakeScriptedProvider, str]:
    ws = tmp_path / "ws"
    ws.mkdir()
    for name in "abc":
        (ws / f"{name}.py").write_text(f"X = '{name}'\n", encoding="utf-8")
    provider = FakeScriptedProvider(_script(cmds))
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=list(tools),
        sandbox=SandboxPolicy(workspace_root=ws, use_kernel_sandbox=False),
        provider=provider,
    )
    session = await harness.run("goal")
    return harness, provider, session.id


def _prompt(provider: FakeScriptedProvider, call: int) -> str:
    return "\n".join(str(m.get("content")) for m in provider.recorded_calls[call])


def _executed_views(harness: Harness, sid: str) -> int:
    return sum(1 for t in harness.store.get_turns(sid) if t.obs_id)


async def test_repeat_read_of_unchanged_live_file_is_not_re_run(tmp_path: Path) -> None:
    harness, provider, sid = await _run(
        tmp_path, ["edit view a.py", "edit view b.py", "edit view a.py"]
    )
    assert _executed_views(harness, sid) == 2  # a, b; the third read ran nothing
    first = next(t.obs_id for t in harness.store.get_turns(sid) if t.obs_id)
    note = _prompt(provider, 3)
    assert "unchanged" in note and str(first) in note


async def test_the_pointer_is_given_once_then_the_read_runs(tmp_path: Path) -> None:
    cmds = [
        "edit view a.py",
        "edit view b.py",
        "edit view a.py",
        "edit view c.py",
        "edit view a.py",
    ]
    harness, _, sid = await _run(tmp_path, cmds)
    assert _executed_views(harness, sid) == 4  # a, b, c, then a again for real


async def test_an_edit_makes_the_file_readable_again(tmp_path: Path) -> None:
    cmds = ["edit view a.py", "edit write a.py", "edit view b.py", "edit view a.py"]
    harness, _, sid = await _run(tmp_path, cmds)
    assert _executed_views(harness, sid) == 4  # the edit invalidated a.py: the last read runs


@pytest.mark.parametrize(
    "write",
    ["cat > a.py << 'EOF'\nX = 2\nEOF", "echo X = 2 > a.py", "printf 'X = 2' >> a.py"],
)
async def test_a_shell_write_without_bash_prefix_makes_the_file_readable_again(
    tmp_path: Path, write: str
) -> None:
    """A write run through the bash fallback (no `bash ` prefix) is a change too: the next read
    must show the new content, not claim the file is unchanged."""
    cmds = ["cat a.py", write, "cat b.py", "cat a.py"]
    harness, provider, sid = await _run(tmp_path, cmds, ("edit", "bash"))
    assert _executed_views(harness, sid) == 4
    assert "X = 2" in _prompt(provider, 4)


async def test_a_repeat_note_is_one_line_that_quotes_the_command_head(tmp_path: Path) -> None:
    """A repeated heredoc was quoted whole: stall notes ran a median 1,945 chars (58 in stored
    Polyglot runs, up to 6,645). Now one line quotes the first line, at most 80 chars (AD-5)."""
    body = "\n".join(f"line_{i} = {i}" for i in range(200))
    write = f"cat > a.py << 'EOF'\n{body}\nEOF"
    provider = FakeScriptedProvider(_script(["bash true", write, write]))
    harness = Harness(
        db_path=tmp_path / "tether.db",
        tools=["bash"],
        provider=provider,
        sandbox=SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False),
    )
    await harness.run("goal")
    msgs = provider.recorded_calls[-1]
    text = next(str(m["content"]) for m in reversed(msgs) if "[LOOP]" in str(m.get("content")))
    note = text[text.index("[LOOP]") :].rstrip(")")
    assert "\n" not in note and len(note) < 300
    assert "`cat > a.py << 'EOF'…`" in note and "line_199" not in note
