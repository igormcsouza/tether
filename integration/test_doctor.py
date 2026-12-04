"""`tether doctor` setup checks with a closed port: the failing check names OLLAMA_HOST."""

from __future__ import annotations

import socket

from integration.kit import Tether


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _check(out: str, name: str) -> list[str]:
    """The `ok`/`FAIL` line for one check, split into words."""
    for line in out.splitlines():
        words = line.split()
        if len(words) >= 2 and words[1] == name:
            return words
    return []


def test_doctor_fails_on_a_closed_port_and_names_ollama_host(tether: Tether, chaos) -> None:
    host = f"http://127.0.0.1:{_closed_port()}"
    p = tether.cli("doctor", "--model", "ollama/qwen3.5:9b", env={"OLLAMA_HOST": host})
    assert p.returncode == 1, p.stdout + p.stderr
    words = _check(p.stdout, "ollama")
    assert words[:1] == ["FAIL"] and "OLLAMA_HOST" in " ".join(words), p.stdout
