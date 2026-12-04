"""bench/matrix.py plans the release matrix; bench/matrix_report.py means it and writes history."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

BENCH = Path(__file__).resolve().parent.parent / "bench"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mx(monkeypatch: pytest.MonkeyPatch) -> tuple[ModuleType, ModuleType]:
    monkeypatch.syspath_prepend(str(BENCH))
    import matrix  # noqa: PLC0415  (bench/ is not a package)
    import matrix_report  # noqa: PLC0415

    return matrix, matrix_report


def _poly_rows(trial: int, passes: int) -> list[dict]:
    return [
        {
            "trial": trial,
            "task": f"poly-{i}",
            "pass": i < passes,
            "score": 1.0 if i < passes else 0.0,
            "steps": 10,
            "prompt_tokens": 1000,
            "wall_s": 20.0,
            "dir": "/nonexistent",
        }
        for i in range(34)
    ]


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_group_is_the_key_the_matrix_passes_to_par(mx: tuple[ModuleType, ModuleType]) -> None:
    matrix, _ = mx
    run = _load("bench_run_t", BENCH / "run.py")
    for alias, m in matrix.MODELS.items():
        assert run.group(m["id"]) == m["group"], alias
        assert m["group"] in matrix.PAR


def test_ladder_provider_and_name_rebuild_the_tether_model_id(
    mx: tuple[ModuleType, ModuleType],
) -> None:
    matrix, _ = mx
    lad = _load("ladder_run_t2", BENCH / "ladder" / "run.py")
    for alias, m in matrix.MODELS.items():
        prefix = lad.PROVIDERS.get(m["provider"], {"prefix": f"{m['provider']}/"})["prefix"]
        assert prefix + m["name"] == m["id"], alias


def test_plan_runs_qwen_polyglot_then_its_ladder_and_passes_the_provider(
    mx: tuple[ModuleType, ModuleType],
) -> None:
    matrix, _ = mx
    queues = matrix.plan(
        ["qwen", "haiku", "nemotron"], ["polyglot", "ladder"], "/o", "/bin/tether", 3
    )
    assert [label for label, _ in queues["qwen"]] == [
        "polyglot-qwen",
        "ladder-qwen-r1",
        "ladder-qwen-r2",
        "ladder-qwen-r3",
    ]
    poly = dict(queues["haiku"])["polyglot-haiku"]
    assert poly[poly.index("--par") + 1] == matrix.PAR
    assert poly[poly.index("--trials") + 1] == "3"
    ladder = dict(queues["nemotron"])["ladder-nemotron-r2"]
    assert ladder[ladder.index("--provider") + 1] == "nvidia"
    assert ladder[0] == "/bin/python"  # the venv of --tether-bin: the ladder imports tether
    assert ladder[ladder.index("--models") + 1] == "nvidia/nemotron-3-ultra-550b-a55b"
    assert ladder[ladder.index("--out") + 1] == "/o/ladder/nemotron/r2"
    assert "qwen3.5:9b=32768" in dict(queues["qwen"])["ladder-qwen-r1"]


def test_default_suites_are_swebench_then_the_ladder(mx: tuple[ModuleType, ModuleType]) -> None:
    matrix, _ = mx
    assert matrix.DEFAULT_SUITES == "swebench,ladder"
    assert "polyglot" in matrix.SUITES  # saturated, but still selectable with --suites


def test_plan_runs_swebench_then_grades_it_before_the_ladder(
    mx: tuple[ModuleType, ModuleType],
) -> None:
    matrix, _ = mx
    queues = matrix.plan(["qwen", "nemotron"], ["swebench", "ladder"], "/o", "/venv/bin/tether", 3)
    assert [label for label, _ in queues["qwen"]] == [
        "swebench-qwen",
        "swebench-grade-qwen",
        "ladder-qwen-r1",
        "ladder-qwen-r2",
        "ladder-qwen-r3",
    ]
    run = dict(queues["nemotron"])["swebench-nemotron"]
    assert run[1].endswith("bench/swebench/run.py")
    assert run[run.index("--models") + 1] == "nvidia/nvidia/nemotron-3-ultra-550b-a55b"
    assert run[run.index("--trials") + 1] == "3"
    assert (
        run[run.index("--tether-venv") + 1] == "/venv"
    )  # the venv of --tether-bin, mounted by run.py
    assert run[run.index("--out") + 1] == "/o/swebench/nemotron"
    assert run[run.index("--par") + 1] == matrix.PAR
    grade = dict(queues["nemotron"])["swebench-grade-nemotron"]
    assert grade[1].endswith("bench/swebench/grade.py") and grade[-1] == "/o/swebench/nemotron"


def test_report_means_swebench_resolved_per_trial_and_refuses_ungraded(
    mx: tuple[ModuleType, ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _, rep = mx
    ref = tmp_path / "reference.json"
    ref.write_text(
        json.dumps(
            {
                "name": "Claude 4.5 Haiku (high)",
                "agent": "mini-SWE-agent",
                "verified_resolved": 333,
                "verified_total": 500,
                "subset_resolved": 34,
                "subset_total": 50,
            }
        )
    )
    monkeypatch.setattr(rep, "REFERENCE", str(ref))
    rows = [
        {
            "model": "m",
            "trial": t,
            "instance": f"i{k}",
            "pass": k < t * 10,
            "steps": 5,
            "prompt_tokens": 100,
            "wall_s": 9.0,
        }
        for t in (1, 2, 3)
        for k in range(50)
    ]
    _write(tmp_path / "swebench" / "haiku" / "results.jsonl", rows)
    s = rep.summarize(rep.runs_of(str(tmp_path), "swebench", "haiku"), "swebench")
    assert s["per_run"] == [10, 20, 30] and s["passed_mean"] == 20.0
    assert (
        (s["passed_min"], s["passed_max"]) == (10, 30)
        and s["short"] == []
        and s["score_mean"] is None
    )
    rep.print_table({("haiku", "swebench"): s})
    out = capsys.readouterr().out
    assert "| haiku | swebench | 3 | 10, 20, 30 | 20.0/50 | 10-30 |" in out
    assert "reference: Claude 4.5 Haiku (high) with mini-SWE-agent (Verified 333/500): 34/50" in out
    ungraded = [{k: v for k, v in r.items() if k != "pass"} for r in rows]
    _write(tmp_path / "swebench" / "haiku" / "results.jsonl", ungraded)
    with pytest.raises(SystemExit, match="not graded yet"):
        rep.runs_of(str(tmp_path), "swebench", "haiku")


def test_report_means_over_three_runs_and_dedupes_a_rerun(
    mx: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, rep = mx
    out = tmp_path / "m"
    _write(
        out / "polyglot" / "qwen" / "results.jsonl",
        _poly_rows(0, 10) + _poly_rows(1, 12) + _poly_rows(2, 14),
    )
    s = rep.summarize(rep.runs_of(str(out), "polyglot", "qwen"), "polyglot")
    assert s["per_run"] == [10, 12, 14]
    assert s["passed_mean"] == 12.0 and (s["passed_min"], s["passed_max"]) == (10, 14)
    assert s["short"] == [] and s["prompt_mean"] == 1000
    # a --force rerun writes trial 0 again: the last record of each cell counts once
    _write(
        out / "polyglot" / "qwen" / "results.jsonl",
        _poly_rows(0, 10) + _poly_rows(0, 20) + _poly_rows(1, 12),
    )
    again = rep.summarize(rep.runs_of(str(out), "polyglot", "qwen"), "polyglot")
    assert again["runs"] == 2 and again["per_run"] == [20, 12]


def test_ladder_counts_first_attempts_of_each_run(
    mx: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, rep = mx
    rows = [
        {
            "task": f"write-{t}",
            "kind": "write",
            "attempt": 0,
            "pass": t <= 5,
            "score": 1.0,
            "prompt_tokens": 5,
            "wall_s": 1,
        }
        for t in range(1, 7)
    ]
    rows.append(
        {
            "task": "write-1",
            "attempt": 1,
            "pass": True,
            "score": 1.0,
            "prompt_tokens": 5,
            "wall_s": 1,
        }
    )
    _write(tmp_path / "ladder" / "haiku" / "r1" / "results.jsonl", rows)
    _write(tmp_path / "ladder" / "haiku" / "r2" / "results.jsonl", rows[:6])
    s = rep.summarize(rep.runs_of(str(tmp_path), "ladder", "haiku"), "ladder")
    # the second attempt is not counted; 6 tasks is short of the ladder's 24
    assert s["per_run"] == [5, 5] and s["short"] == [1, 2]


def test_append_refuses_a_short_run_and_a_repeated_version(
    mx: tuple[ModuleType, ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rep = mx
    hist = tmp_path / "history.jsonl"
    hist.write_text('{"version": "v0.3.16", "model": "x"}\n')
    monkeypatch.setattr(rep, "HISTORY", str(hist))
    out = tmp_path / "m"
    short = _poly_rows(0, 10) + _poly_rows(1, 12)[:5] + _poly_rows(2, 14)
    _write(out / "polyglot" / "qwen" / "results.jsonl", short)
    with pytest.raises(SystemExit, match="finish these runs"):
        rep.main([str(out), "--version", "v0.4.0", "--append"])
    _write(
        out / "polyglot" / "qwen" / "results.jsonl",
        _poly_rows(0, 10) + _poly_rows(1, 12) + _poly_rows(2, 14),
    )
    assert rep.main([str(out), "--version", "v0.4.0", "--append"]) == 0
    row = [json.loads(x) for x in hist.read_text().splitlines()][-1]
    assert (
        row["suite"] == "polyglot"
        and row["model"] == "ollama/qwen3.5:9b"
        and row["runs_per_model"] == 3
    )
    assert row["runs"] == 102 and row["passed"] == 36 and row["tasks"] == "polyglot-34"
    assert row["pass_rate"] == round(36 / 102, 3)
    assert {
        "passed_mean",
        "passed_min",
        "passed_max",
        "mean_score",
        "fail_max_steps",
        "fail_wall_cap",
    } <= row.keys()
    with pytest.raises(SystemExit, match="already in"):
        rep.main([str(out), "--version", "v0.4.0", "--append"])


def test_write_docs_fills_the_table_between_the_markers(
    mx: tuple[ModuleType, ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rep = mx
    doc = tmp_path / "matrix.md"
    doc.write_text(f"intro\n{rep.START}\nold\n{rep.END}\noutro\n")
    monkeypatch.setattr(rep, "DOC", str(doc))
    monkeypatch.setattr(rep, "HISTORY", str(tmp_path / "none.jsonl"))
    assert rep.main(["--write-docs", "--version", "v0.4.0"]) == 0
    text = doc.read_text()
    assert "| v0.4.0 | " + " | ".join(["pending"] * 9) + " |" in text
    assert text.startswith("intro\n") and text.endswith("\n" + rep.END + "\noutro\n")


def test_append_and_write_docs_in_one_call_puts_the_new_rows_in_the_docs(
    mx: tuple[ModuleType, ModuleType], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rep = mx
    hist, doc = tmp_path / "history.jsonl", tmp_path / "matrix.md"
    hist.write_text("")
    doc.write_text(f"{rep.START}\nold\n{rep.END}\n")
    monkeypatch.setattr(rep, "HISTORY", str(hist))
    monkeypatch.setattr(rep, "DOC", str(doc))
    out = tmp_path / "m"
    _write(
        out / "polyglot" / "qwen" / "results.jsonl",
        _poly_rows(0, 10) + _poly_rows(1, 12) + _poly_rows(2, 14),
    )
    assert rep.main([str(out), "--version", "v0.4.0", "--append", "--write-docs"]) == 0
    assert hist.read_text().strip()
    assert "| v0.4.0 | 12.0" in doc.read_text()
