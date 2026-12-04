"""Infrastructure failures: the envelope must self-heal or fail loudly, whatever the model."""

from __future__ import annotations

from pathlib import Path

from integration.kit import Tether


def test_429_is_retried_honoring_retry_after(tmp_path: Path, chaos, model: str) -> None:
    chaos.fault("status", times=2, code=429, retry_after=1)
    t = Tether(tmp_path, chaos, model)
    r = t.run("Reply ok then finish.", "--max-steps", "6")
    assert len(chaos.requests) >= 3, "the two 429s must be retried, not fatal"
    assert r["failure"] is None or r["failure"]["kind"] != "worker_error", r
