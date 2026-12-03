"""A skill's frontmatter sets the run's posture (#172): step budget, window, fold, params, and
the monitor model and fold rules (#412, #385).

Precedence: explicit caller value > skill > providers.yaml entry > default. A headless worker
(built with defaults) runs the window the session was created with.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import FakeScriptedProvider
from tether import ActionCall, Harness, ModelResponse, register_provider
from tether.cli import _async_main
from tether.context import ContextAssembler
from tether.skills import parse_skill_markdown

DONE = ModelResponse(
    content="", action=ActionCall(cmd="done", stdin="ok"), prompt_tokens=1, completion_tokens=1
)
ENTRY = "decl:\n  kind: openai\n  base_url: http://x\n  api_key_env: K\n"


def _providers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    monkeypatch.setenv("TETHER_PROVIDERS", str(p))


def _skill(tmp_path: Path, body: str) -> list[Path]:
    d = tmp_path / "skills"
    d.mkdir(exist_ok=True)
    (d / "role.md").write_text(f"---\nname: role\n{body}\n---\nDo the role.\n", encoding="utf-8")
    return [d]


class _Spy(ContextAssembler):
    seen: list[dict[str, Any]] = []

    def __init__(self, **kw: Any) -> None:
        _Spy.seen.append(kw)
        super().__init__(**kw)


# --- parsing ----------------------------------------------------------------------------------
def test_parse_reads_the_four_keys() -> None:
    sk = parse_skill_markdown(
        "---\nmax_steps: 4\ncontext_tokens: 2048\nfold_after: 3\n"
        "params:\n  temperature: 0.2\n---\nbody",
        "role",
    )
    assert (sk.max_steps, sk.context_tokens, sk.fold_after) == (4, 2048, 3)
    assert sk.params == {"temperature": 0.2}


def test_parse_defaults_when_the_keys_are_absent() -> None:
    sk = parse_skill_markdown("---\nname: role\n---\nbody", "role")
    assert (sk.max_steps, sk.context_tokens, sk.fold_after, sk.params) == (None, None, None, {})
    assert (sk.monitor, sk.fold_rules) == (None, [])


def test_parse_reads_monitor_and_fold_rules() -> None:
    sk = parse_skill_markdown(
        "---\nmonitor: ' ollama/qwen3.5:9b '\n"
        "fold_rules:\n  - prefix: web fetch\n    keep_live: true\n"
        "  - prefix: pytest\n    fold_after: 1\n---\nbody",
        "role",
    )
    assert sk.monitor == "ollama/qwen3.5:9b"
    assert sk.fold_rules == [
        {"prefix": "web fetch", "keep_live": True},
        {"prefix": "pytest", "fold_after": 1},
    ]


@pytest.mark.parametrize("bad", ["''", "'   '", "5", "[ollama/m]", "true"])
def test_parse_rejects_a_monitor_that_is_not_a_model_id(bad: str) -> None:
    with pytest.raises(ValueError, match="skill 'role': monitor must be a model id string"):
        parse_skill_markdown(f"---\nmonitor: {bad}\n---\nbody", "role")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("fold_rules: web fetch", "skill 'role': fold_rules must be a list of mappings"),
        ("fold_rules:\n  - keep_live: true", "skill 'role': fold_rules[1] needs a non-empty"),
        ("fold_rules:\n  - prefix: pytest\n    keeplive: true", "skill 'role': fold_rules[1] has"),
        ("fold_rules:\n  - prefix: bash pytest", "skill 'role': fold_rules[1] prefix"),
    ],
)
def test_parse_rejects_bad_fold_rules_naming_the_skill(body: str, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_skill_markdown(f"---\n{body}\n---\nbody", "role")


@pytest.mark.parametrize("key", ["max_steps", "context_tokens", "fold_after"])
@pytest.mark.parametrize("bad", ["0", "-2", "many", "true", "2.5"])
def test_parse_rejects_a_value_that_is_not_a_positive_int(key: str, bad: str) -> None:
    with pytest.raises(ValueError, match=f"skill 'role': {key} must be a positive integer"):
        parse_skill_markdown(f"---\n{key}: {bad}\n---\nbody", "role")


@pytest.mark.parametrize("bad", ["[1, 2]", "5", "text"])
def test_parse_rejects_params_that_are_not_a_mapping(bad: str) -> None:
    with pytest.raises(ValueError, match="skill 'role': params must be a mapping"):
        parse_skill_markdown(f"---\nparams: {bad}\n---\nbody", "role")


# --- precedence -------------------------------------------------------------------------------
def test_max_steps_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _providers(monkeypatch, tmp_path, "")
    search = _skill(tmp_path, "max_steps: 3")
    db = tmp_path / "t.db"
    assert Harness(db_path=db).max_steps == 15
    assert Harness(db_path=db, skill="role", skill_search_dirs=search).max_steps == 3
    assert Harness(db_path=db, skill="role", skill_search_dirs=search, max_steps=7).max_steps == 7


def test_max_steps_zero_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="--max-steps must be a positive integer"):
        Harness(db_path=tmp_path / "t.db", max_steps=0)


def test_context_and_fold_precedence_explicit_skill_providers_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(monkeypatch, tmp_path, ENTRY + "  context_tokens: 32000\n  fold_after: 8\n")
    search = _skill(tmp_path, "context_tokens: 1000\nfold_after: 5")
    db = tmp_path / "t.db"

    h = Harness(model="decl/m", db_path=db)
    assert (h.max_context_tokens, h.fold_observations_after, h.auto_fold) == (32000, 8, False)

    h = Harness(model="decl/m", db_path=db, skill="role", skill_search_dirs=search)
    assert (h.max_context_tokens, h.fold_observations_after, h.auto_fold) == (1000, 5, False)

    h = Harness(
        model="decl/m",
        db_path=db,
        skill="role",
        skill_search_dirs=search,
        max_context_tokens=100,
        fold_observations_after=4,
    )
    assert (h.max_context_tokens, h.fold_observations_after, h.auto_fold) == (100, 4, False)


def test_skill_without_fold_keeps_auto_fold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(monkeypatch, tmp_path, "")
    search = _skill(tmp_path, "context_tokens: 1000")
    h = Harness(db_path=tmp_path / "t.db", skill="role", skill_search_dirs=search)
    assert (h.max_context_tokens, h.auto_fold, h.fold_observations_after) == (1000, True, 2)


def test_params_merge_and_caller_keys_win(tmp_path: Path) -> None:
    search = _skill(tmp_path, "params:\n  temperature: 0.2\n  seed: 1")
    h = Harness(db_path=tmp_path / "t.db", skill="role", skill_search_dirs=search)
    assert h.params == {"temperature": 0.2, "seed": 1}
    h = Harness(
        db_path=tmp_path / "t.db", skill="role", skill_search_dirs=search, params={"seed": 9}
    )
    assert h.params == {"temperature": 0.2, "seed": 9}


# --- headless worker and replay ---------------------------------------------------------------
async def test_worker_runs_the_window_the_session_was_created_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "t.db"
    creator = Harness(
        db_path=db,
        max_context_tokens=9000,
        fold_observations_after=3,
        provider=FakeScriptedProvider([DONE]),
    )
    rec = creator.create_session("goal")
    _Spy.seen.clear()
    monkeypatch.setattr("tether.harness.ContextAssembler", _Spy)
    worker = Harness(db_path=db, provider=FakeScriptedProvider([DONE]))
    await worker.execute_session(rec.id)
    kw = _Spy.seen[0]
    assert (kw["max_context_tokens"], kw["fold_after_turns"], kw["auto_fold"]) == (9000, 3, False)


async def test_worker_keeps_auto_fold_when_the_session_has_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "t.db"
    rec = Harness(db_path=db, provider=FakeScriptedProvider([DONE])).create_session("goal")
    assert "fold_after" not in rec.sandbox_config
    _Spy.seen.clear()
    monkeypatch.setattr("tether.harness.ContextAssembler", _Spy)
    await Harness(db_path=db, provider=FakeScriptedProvider([DONE])).execute_session(rec.id)
    assert (_Spy.seen[0]["max_context_tokens"], _Spy.seen[0]["auto_fold"]) == (32768, True)


def test_replay_keeps_the_stored_window(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    rec = Harness(
        db_path=db, max_context_tokens=9000, fold_observations_after=3, params={"seed": 4}
    ).create_session("goal")
    again = Harness.from_session(rec, db_path=db)
    assert (again.max_context_tokens, again.fold_observations_after, again.auto_fold) == (
        9000,
        3,
        False,
    )
    assert again.params == {"seed": 4}


# --- CLI and MCP surfaces ---------------------------------------------------------------------
class _Idle:
    model_name = "posture/m"

    async def generate(self, messages: Any, tools: Any) -> ModelResponse:
        return ModelResponse(
            content="", action=ActionCall(cmd="echo hi"), prompt_tokens=1, completion_tokens=1
        )


async def test_cli_run_without_max_steps_uses_the_skill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _providers(monkeypatch, tmp_path, "")
    monkeypatch.chdir(tmp_path)
    _skill(tmp_path, "max_steps: 2")
    register_provider("posture", lambda name: _Idle())
    db = str(tmp_path / "t.db")
    argv = ["run", "--json", "--db", db, "--skill", "role", "--model", "posture/m", "g"]
    assert await _async_main(argv) == 2
    data = json.loads(capsys.readouterr().out)
    assert (data["max_steps"], data["steps"]) == (2, 2)


def test_mcp_run_passes_no_max_steps_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mcp")
    from tether.mcp import TetherMCP

    seen: list[dict[str, Any]] = []

    class Boom(Exception):
        pass

    class Rec(Harness):
        def __init__(self, *a: Any, **kw: Any) -> None:
            seen.append(kw)
            raise Boom

    monkeypatch.setattr("tether.mcp.Harness", Rec)
    impl = TetherMCP(db_path=tmp_path / "t.db", workspace=tmp_path)
    with pytest.raises(Boom):
        asyncio.run(impl.call("tether_run", {"goal": "g", "wait": False}))
    assert seen[0]["max_steps"] is None


# --- monitor and fold rules (#412, #385) ------------------------------------------------------
def test_monitor_precedence_explicit_skill_none(tmp_path: Path) -> None:
    search = _skill(tmp_path, "monitor: ollama/judge")
    db = tmp_path / "t.db"
    assert Harness(db_path=db).monitor is None
    assert Harness(db_path=db, skill="role", skill_search_dirs=search).monitor == "ollama/judge"
    explicit = Harness(db_path=db, skill="role", skill_search_dirs=search, monitor="ollama/other")
    assert explicit.monitor == "ollama/other"


def test_fold_rules_precedence_explicit_skill_providers_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    declared = "  fold_rules:\n    - prefix: pytest\n      fold_after: 4\n"
    _providers(monkeypatch, tmp_path, ENTRY + declared)
    search = _skill(tmp_path, "fold_rules:\n  - prefix: web fetch\n    keep_live: true")
    db = tmp_path / "t.db"
    skill_rule = [{"prefix": "web fetch", "keep_live": True}]
    declared_rule = [{"prefix": "pytest", "fold_after": 4}]

    assert Harness(model="decl/m", db_path=db).fold_rules == declared_rule
    h = Harness(model="decl/m", db_path=db, skill="role", skill_search_dirs=search)
    assert h.fold_rules == skill_rule
    explicit = [{"prefix": "cat", "fold_first": True}]
    h = Harness(
        model="decl/m",
        db_path=db,
        skill="role",
        skill_search_dirs=search,
        fold_rules=explicit,
    )
    assert h.fold_rules == explicit
    # an explicit empty list is a caller's choice: it beats the skill's rules
    h = Harness(model="decl/m", db_path=db, skill="role", skill_search_dirs=search, fold_rules=[])
    assert h.fold_rules == []


def test_fold_rules_refused_when_explicit_value_is_invalid(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    with pytest.raises(ValueError, match="fold_rules\\[1\\]"):
        Harness(db_path=db, fold_rules=[{"keep_live": True}])


async def test_skill_monitor_and_fold_rules_are_stored_with_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _providers(monkeypatch, tmp_path, "")
    search = _skill(
        tmp_path,
        "monitor: ollama/judge\nfold_rules:\n  - prefix: web fetch\n    keep_live: true",
    )
    db = tmp_path / "t.db"
    rec = Harness(
        db_path=db, skill="role", skill_search_dirs=search, provider=FakeScriptedProvider([DONE])
    ).create_session("goal")
    assert rec.sandbox_config["monitor"] == "ollama/judge"
    assert rec.sandbox_config["fold_rules"] == [{"prefix": "web fetch", "keep_live": True}]

    # a headless worker built with defaults keeps the session's monitor and rules
    seen: list[dict[str, Any]] = []

    class _Rules(ContextAssembler):
        def __init__(self, **kw: Any) -> None:
            seen.append(kw)
            super().__init__(**kw)

    monkeypatch.setattr("tether.harness.ContextAssembler", _Rules)
    await Harness(db_path=db, provider=FakeScriptedProvider([DONE])).execute_session(rec.id)
    assert seen[0]["fold_rules"][0].prefix == "web fetch"
