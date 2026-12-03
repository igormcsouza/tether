"""`tether doctor` against a real ollama: a present model passes, a missing one gets a pull hint."""

from __future__ import annotations

import pytest

from integration.kit import Tether


def _check(out: str, name: str) -> list[str]:
    """The `ok`/`FAIL` line for one check, split into words."""
    for line in out.splitlines():
        words = line.split()
        if len(words) >= 2 and words[1] == name:
            return words
    return []


def test_doctor_passes_against_the_proxy(tether: Tether, chaos, model: str) -> None:
    p = tether.cli("doctor", "--model", f"ollama/{model}", env={"OLLAMA_HOST": chaos.url})
    assert p.returncode == 0, p.stdout + p.stderr
    assert _check(p.stdout, "ollama")[:1] == ["ok"], p.stdout
    assert _check(p.stdout, "model")[:1] == ["ok"], p.stdout


@pytest.mark.ollama
def test_doctor_tells_you_to_pull_a_missing_model(tether: Tether, chaos) -> None:
    p = tether.cli(
        "doctor",
        "--model",
        "ollama/no-such-model:1b",
        env={"OLLAMA_HOST": chaos.url},
    )
    assert p.returncode == 1, p.stdout + p.stderr
    assert _check(p.stdout, "ollama")[:1] == ["ok"], p.stdout
    assert _check(p.stdout, "model")[:1] == ["FAIL"], p.stdout
    assert "ollama pull no-such-model:1b" in p.stdout, p.stdout
