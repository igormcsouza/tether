"""The built-in `swe` role (#172): found with no setup, overridable, posture and prompt budget."""

from __future__ import annotations

from pathlib import Path

import pytest

from tether import Harness, SkillLoader
from tether.context import ContextAssembler, estimate_tokens
from tether.skills import BUILTIN_SKILLS_DIR


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run from an empty workspace with an empty home and providers file (no user skills)."""
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    providers = tmp_path / "providers.yaml"
    providers.write_text("", encoding="utf-8")
    monkeypatch.setenv("TETHER_PROVIDERS", str(providers))
    return work


def test_swe_is_found_with_no_search_dirs(isolated: Path) -> None:
    sk = SkillLoader().load("swe")
    assert sk is not None
    assert sk.path == BUILTIN_SKILLS_DIR / "swe" / "SKILL.md"
    assert sk.tools == ["bash", "edit"]
    assert sk.max_steps == 30
    assert (sk.context_tokens, sk.fold_after, sk.verify) == (None, None, [])
    assert len(sk.instructions) <= 450


def test_a_workspace_swe_overrides_the_builtin(isolated: Path) -> None:
    d = isolated / "skills" / "swe"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: swe\n---\nMy own role.\n", encoding="utf-8")
    sk = SkillLoader().load("swe")
    assert sk is not None
    assert sk.instructions == "My own role." and sk.path == d / "SKILL.md"


def test_harness_swe_sets_steps_and_tools(isolated: Path, tmp_path: Path) -> None:
    h = Harness(db_path=tmp_path / "t.db", skill="swe")
    assert h.max_steps == 30
    assert {"bash", "edit"} <= set(h._enabled_tool_names)


def test_swe_prompt_adds_at_most_120_tokens(isolated: Path) -> None:
    sk = SkillLoader().load("swe")
    assert sk is not None
    index = "- bash: run a shell command\n- edit: view or change files\n- done: finish"
    base = ContextAssembler().build_system_prompt(index)
    with_swe = ContextAssembler().build_system_prompt(index, skill_instructions=sk.instructions)
    added = estimate_tokens(with_swe) - estimate_tokens(base)
    assert 0 < added <= 120, f"swe role adds {added} tokens to the system prompt"
