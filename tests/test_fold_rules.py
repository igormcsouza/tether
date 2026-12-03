"""Fold rules per command prefix (#385): opt-in, declarative, budget still wins.

A rule changes WHICH observations fold by age (keep_live, fold_after, fold_first). The
pressure folding in `assemble` is unchanged, so a kept observation still folds under budget.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

import tether.harness as harness_mod
from tests.conftest import FakeScriptedProvider
from tether import ActionCall, Harness, ModelResponse
from tether.context import ContextAssembler, FoldRule, parse_fold_rules, tombstone
from tether.providers.declarative import load_declared
from tether.store import ObservationRecord, SQLiteStore, TurnRecord

Hist = tuple[list[TurnRecord], dict[str, ObservationRecord], list[str]]


def _hist(tmp_path: Path, specs: list[tuple[str, int]]) -> Hist:
    """One step per (cmd, chars) entry: a tool observation of that size. Returns turns,
    observations and the obs ids in step order."""
    store = SQLiteStore(db_path=tmp_path / "tether.db")
    rec = store.create_session("goal")
    observations: dict[str, ObservationRecord] = {}
    ids: list[str] = []
    for i, (cmd, size) in enumerate(specs, start=1):
        store.add_turn(rec.id, step=i, role="assistant", content="", tool_cmd=cmd)
        obs = store.add_observation(rec.id, step=i, cmd=cmd, raw_output="line\n" * (size // 5))
        observations[obs.id] = obs
        ids.append(obs.id)
        store.add_turn(rec.id, step=i, role="tool", content=obs.raw_output, obs_id=obs.id)
    return store.get_turns(rec.id), observations, ids


def _folded(asm: ContextAssembler, hist: Hist, step: int, used: int) -> set[str]:
    turns, observations, _ = hist
    return asm._age_fold_set(turns, observations, set(), step, used)


def _rules(*raw: dict[str, Any]) -> list[FoldRule]:
    return parse_fold_rules(list(raw))


# --- parsing -------------------------------------------------------------------------------


def test_parse_valid_rules_and_defaults() -> None:
    assert parse_fold_rules(None) == []
    assert parse_fold_rules([]) == []
    rules = parse_fold_rules(
        [
            {"prefix": " web fetch ", "keep_live": True},
            {"prefix": "pytest", "fold_after": 6},
            {"prefix": "web fetch", "fold_first": True},
        ]
    )
    assert rules == [
        FoldRule("web fetch", keep_live=True),
        FoldRule("pytest", fold_after=6),
        FoldRule("web fetch", fold_first=True),
    ]


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("web fetch", "fold_rules must be a list"),
        (["web fetch"], "fold_rules[1] must be a mapping"),
        ([{"keep_live": True}], "needs a non-empty string `prefix`"),
        ([{"prefix": "  "}], "needs a non-empty string `prefix`"),
        ([{"prefix": 3}], "needs a non-empty string `prefix`"),
        ([{"prefix": "bash pytest"}], "must not start with `bash`"),
        ([{"prefix": "cd repo && ls"}], "must not start with `bash` or `cd"),
        ([{"prefix": "ls", "fold_firs": True}], "unknown key(s) ['fold_firs']"),
        ([{"prefix": "ls", "keep_live": "yes"}], "`keep_live` must be true or false"),
        ([{"prefix": "ls", "fold_first": 1}], "`fold_first` must be true or false"),
        ([{"prefix": "ls", "fold_after": 0}], "`fold_after` must be a positive integer (got 0)"),
        ([{"prefix": "ls", "fold_after": True}], "`fold_after` must be a positive integer"),
        ([{"prefix": "ls", "fold_after": "3"}], "`fold_after` must be a positive integer"),
    ],
)
def test_parse_rejects_bad_rules(raw: Any, message: str) -> None:
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_fold_rules(raw)


# --- matching ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd", "prefix", "matches"),
    [
        ("pytest -q", "pytest", True),
        ("pytest", "pytest", True),
        ("pytestx -q", "pytest", False),
        ("web", "web fetch", False),
        ("cd sub && bash web fetch u", "web fetch", True),
        ("bash pytest -q", "pytest", True),
        ("ls", "web fetch", False),
    ],
)
def test_prefix_match_strips_cd_and_bash(cmd: str, prefix: str, matches: bool) -> None:
    asm = ContextAssembler(fold_rules=_rules({"prefix": prefix, "keep_live": True}))
    assert (asm._fold_rule(cmd) is not None) is matches


def test_first_matching_rule_wins() -> None:
    asm = ContextAssembler(
        fold_rules=_rules(
            {"prefix": "web", "fold_after": 4}, {"prefix": "web fetch", "keep_live": True}
        )
    )
    rule = asm._fold_rule("web fetch u")
    assert rule == FoldRule("web", fold_after=4)


# --- semantics (through _age_fold_set) -----------------------------------------------------


def test_keep_live_keeps_only_the_latest_match(tmp_path: Path) -> None:
    hist = _hist(
        tmp_path,
        [("web fetch a", 1000), ("ls b", 1000), ("web fetch c", 1000), ("web fetch d", 1000)],
    )
    asm = ContextAssembler(fold_rules=_rules({"prefix": "web fetch", "keep_live": True}))
    folded = _folded(asm, hist, step=5, used=10**6)
    assert folded == {hist[2][0], hist[2][1], hist[2][2]}  # the older fetches and the ls
    assert hist[2][3] not in folded


def test_fold_after_shorter_than_k(tmp_path: Path) -> None:
    hist = _hist(tmp_path, [("pytest -q", 1000), ("ls b", 1000), ("ls c", 1000)])
    plain = ContextAssembler(fold_after_turns=5)
    assert _folded(plain, hist, step=4, used=10**6) == set()  # K=5: nothing is old enough
    rule = ContextAssembler(
        fold_after_turns=5, fold_rules=_rules({"prefix": "pytest", "fold_after": 2})
    )
    assert _folded(rule, hist, step=4, used=10**6) == {hist[2][0]}


def test_fold_after_longer_than_k(tmp_path: Path) -> None:
    hist = _hist(tmp_path, [("pytest -q", 1000), ("ls b", 1000)])
    plain = ContextAssembler(fold_after_turns=1)
    assert _folded(plain, hist, step=3, used=10**6) == set(hist[2])
    rule = ContextAssembler(
        fold_after_turns=1, fold_rules=_rules({"prefix": "pytest", "fold_after": 3})
    )
    assert _folded(rule, hist, step=3, used=10**6) == {hist[2][1]}


def test_fold_first_orders_auto_folds(tmp_path: Path) -> None:
    # K=2, window 4000 so the target is 2000 tokens; one 1000-char fold saves about 230 tokens.
    hist = _hist(
        tmp_path,
        [("ls a", 1000), ("web fetch u", 1000), ("ls b", 1000), ("ls c", 1000)],
    )
    ls_a, web, ls_b = hist[2][0], hist[2][1], hist[2][2]
    auto = dict(auto_fold=True, max_context_tokens=4000)
    fetch_first = _rules({"prefix": "web fetch", "fold_first": True})
    assert _folded(ContextAssembler(**auto), hist, 5, used=2100) == {ls_a}
    assert _folded(ContextAssembler(**auto, fold_rules=fetch_first), hist, 5, used=2100) == {web}
    # Two folds needed: the match first, then the oldest of the rest (not ls b).
    assert _folded(ContextAssembler(**auto, fold_rules=fetch_first), hist, 5, used=2400) == {
        web,
        ls_a,
    }
    assert ls_b not in _folded(ContextAssembler(**auto, fold_rules=fetch_first), hist, 5, used=2400)


def test_fold_first_changes_nothing_in_fixed_mode(tmp_path: Path) -> None:
    hist = _hist(tmp_path, [("ls a", 1000), ("web fetch u", 1000), ("ls b", 1000), ("ls c", 1000)])
    fetch_first = _rules({"prefix": "web fetch", "fold_first": True})
    plain = _folded(ContextAssembler(fold_after_turns=2), hist, 5, used=10**6)
    with_rule = _folded(
        ContextAssembler(fold_after_turns=2, fold_rules=fetch_first), hist, 5, 10**6
    )
    assert plain == with_rule == {hist[2][0], hist[2][1], hist[2][2]}


def test_budget_still_folds_a_kept_observation(tmp_path: Path) -> None:
    hist = _hist(tmp_path, [("web fetch a", 2000), ("ls b", 1000), ("ls c", 1000)])
    turns, observations, ids = hist
    asm = ContextAssembler(
        fold_after_turns=2,
        auto_fold=True,
        max_context_tokens=1000,
        fold_rules=_rules({"prefix": "web fetch", "keep_live": True}),
    )
    # Age folding keeps the only fetch (the latest match) ...
    assert ids[0] not in _folded(asm, hist, step=4, used=10**6)
    # ... but the window still folds it when the prompt would overflow.
    messages = asm.assemble(
        system_prompt="S",
        goal="goal",
        turns=turns,
        observations=observations,
        pins={},
        current_step=4,
    )
    assert any(tombstone(observations[ids[0]]) in str(m.get("content")) for m in messages)


# --- Harness and providers.yaml precedence -------------------------------------------------


def _yaml(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    p = tmp_path / "p.yaml"
    p.write_text(text, encoding="utf-8")
    monkeypatch.setenv("TETHER_PROVIDERS", str(p))


DECL = "decl:\n  kind: openai\n  base_url: http://x\n  api_key_env: K\n"


def test_default_has_no_rules_and_stores_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TETHER_PROVIDERS", str(tmp_path / "none.yaml"))
    h = Harness(db_path=tmp_path / "t.db")
    assert h.fold_rules == []
    assert "fold_rules" not in h.create_session("goal").sandbox_config


def test_explicit_beats_providers_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "t.db"
    _yaml(monkeypatch, tmp_path, DECL + "  fold_rules:\n    - prefix: ls\n")
    assert Harness(model="decl/m", db_path=db).fold_rules == [{"prefix": "ls"}]
    explicit = [{"prefix": "web fetch", "keep_live": True}]
    assert Harness(model="decl/m", db_path=db, fold_rules=explicit).fold_rules == explicit
    assert Harness(model="decl/m", db_path=db, fold_rules=[]).fold_rules == []


def test_providers_yaml_rejects_bad_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _yaml(monkeypatch, tmp_path, DECL + "  fold_rules:\n    - prefix: ls\n      fold_after: -1\n")
    with pytest.raises(ValueError, match=r"entry `decl` has invalid `fold_rules`.*fold_after"):
        load_declared()
    # Harness init ignores an unreadable providers.yaml (as for other keys); no rules apply.
    assert Harness(model="decl/m", db_path=tmp_path / "t.db").fold_rules == []


def test_harness_rejects_bad_explicit_rules(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="needs a non-empty string `prefix`"):
        Harness(db_path=tmp_path / "t.db", fold_rules=[{"prefix": ""}])


# --- headless worker and replay ------------------------------------------------------------


async def test_headless_worker_uses_stored_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "t.db"
    rules = [{"prefix": "web fetch", "keep_live": True}]
    done = ModelResponse(content="", action=ActionCall(cmd="done", stdin="ok"))
    rec = Harness(
        db_path=db, fold_rules=rules, provider=FakeScriptedProvider([done])
    ).create_session("goal")
    seen: list[Any] = []
    real = harness_mod.ContextAssembler

    def spy(**kw: Any) -> ContextAssembler:
        seen.append(kw.get("fold_rules"))
        return real(**kw)

    monkeypatch.setattr(harness_mod, "ContextAssembler", spy)
    # The worker is a bare Harness, as `tether _worker` builds it: the stored rules apply.
    worker = Harness(db_path=db, provider=FakeScriptedProvider([done]))
    assert (await worker.execute_session(rec.id)).status == "COMPLETED"
    assert seen == [[FoldRule("web fetch", keep_live=True)]]

    # A session created without rules takes the worker's own rules.
    plain = Harness(db_path=db, provider=FakeScriptedProvider([done])).create_session("goal")
    seen.clear()
    own = Harness(db_path=db, fold_rules=[{"prefix": "ls"}], provider=FakeScriptedProvider([done]))
    assert (await own.execute_session(plain.id)).status == "COMPLETED"
    assert seen == [[FoldRule("ls")]]


def test_from_session_replays_the_stored_rules(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    rules = [{"prefix": "pytest", "fold_after": 6}]
    rec = Harness(db_path=db, fold_rules=rules).create_session("goal")
    assert rec.sandbox_config["fold_rules"] == rules
    assert Harness.from_session(rec, db_path=db).fold_rules == rules
