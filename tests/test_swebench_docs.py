"""The SWE-bench page carries the reference numbers with their sources, and how to run it."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = (ROOT / "docs" / "benchmarks" / "swebench.md").read_text()


def test_reports_the_reference_numbers_with_their_sources() -> None:
    for number in ("66.6%", "70.7%", "56.2%", "2606.15007", "2610.24914", "131k"):
        assert number in PAGE, number
    assert "mini-SWE-agent" in PAGE and "bench/swebench/reference.py" in PAGE


def test_shows_how_to_run_it_and_the_subset_rule() -> None:
    for command in ("bench/swebench/subset.py", "bench/swebench/run.py", "bench/swebench/grade.py"):
        assert command in PAGE, command
    assert "psf/requests" in PAGE and "seed 0" in PAGE
