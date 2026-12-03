"""`tether models` with ollama down (a closed port) and a bad providers.yaml (#310)."""

from __future__ import annotations

import socket

from integration.kit import Tether


def test_models_with_ollama_down_is_one_line_and_exit_zero(tether: Tether) -> None:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = tether.cli("models", env={"OLLAMA_HOST": f"http://127.0.0.1:{port}"})
    assert p.returncode == 0, p.stdout + p.stderr
    assert "not reachable: start Ollama or set OLLAMA_HOST" in p.stdout
    assert "anthropic/<model>" in p.stdout


def test_models_with_invalid_providers_yaml_exits_one(tether: Tether, tmp_path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("x:\n  kind: nope\n")
    p = tether.cli("models", env={"TETHER_PROVIDERS": str(bad)})
    assert p.returncode == 1
    assert "providers.yaml: entry `x` has unknown kind" in p.stderr
