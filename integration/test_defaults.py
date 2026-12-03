"""Design guarantees (the Golden Rules) checked against what really goes over the wire.

Real model in the loop (`model` parametrised over TETHER_E2E_MODELS): the assertions are about
what tether sends, so they hold for any model; task success is only a soft signal.
"""

from __future__ import annotations

from integration.kit import Tether
from tether.context import estimate_tokens


def test_disabled_builtin_tool_error_teaches_how_to_enable(tether: Tether, chaos) -> None:
    """Rule 4.3: calling a built-in that is not enabled is a self-healing error, not a crash."""
    chaos.script("web search cats", ("done", "ok"))
    r = tether.run("use the web")
    out = tether.tool_outputs(r["id"])[0]
    assert "`web` is disabled" in out and "Enabled tools: done" in out and "--tools" in out
    assert r["rc"] == 0


def test_missing_args_return_compact_help(tether: Tether, chaos) -> None:
    """Rule 4.2: `<cmd> --help` / bad args reveal the schema JIT, in <= 60 tokens."""
    chaos.script("edit --help", "edit replace x.py", ("done", "ok"))
    r = tether.run("learn edit", "--tools", "edit")
    helps = tether.tool_outputs(r["id"])[:2]
    assert all("Usage: edit view" in h for h in helps)
    assert estimate_tokens(helps[0]) <= 60
