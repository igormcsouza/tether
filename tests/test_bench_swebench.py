"""bench/swebench: subset, docker argv, results, grading, reference. No docker, no network."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SW = Path(__file__).resolve().parent.parent / "bench" / "swebench"
MODEL = "nvidia/nvidia/nemotron-3-ultra-550b-a55b"
VENV = "/home/u/venv"
HOME = "/home/u"


def _load(name: str, file: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SW / file)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mods(monkeypatch: pytest.MonkeyPatch) -> dict[str, ModuleType]:
    monkeypatch.syspath_prepend(str(SW))
    return {
        "common": _load("swe_common_t", "common.py"),
        "dataset": _load("swe_dataset_t", "dataset.py"),
        "subset": _load("swe_subset_t", "subset.py"),
        "run": _load("swe_run_t", "run.py"),
        "grade": _load("swe_grade_t", "grade.py"),
        "reference": _load("swe_reference_t", "reference.py"),
    }


# --- 1. the subset -----------------------------------------------------------------------------


def test_allocate_splits_slots_by_size_with_largest_remainder(mods: dict) -> None:
    alloc = mods["subset"].allocate
    assert alloc({"a": 10, "b": 30, "c": 60}, 10) == {"a": 1, "b": 3, "c": 6}
    # 2 slots over three equal repos: the two with the ties broken by name get one each
    assert alloc({"a": 1, "b": 1, "c": 1}, 2) == {"a": 1, "b": 1, "c": 0}
    assert sum(alloc({"x": 7, "y": 5, "z": 3, "w": 1}, 50).values()) == 50


def test_pick_excludes_requests_allocates_per_repo_and_is_deterministic(mods: dict) -> None:
    subset = mods["subset"]
    rows = [{"instance_id": f"big__big-{i}", "repo": "big/big"} for i in range(40)]
    rows += [{"instance_id": f"small__small-{i}", "repo": "small/small"} for i in range(20)]
    rows += [{"instance_id": f"psf__requests-{i}", "repo": "psf/requests"} for i in range(10)]
    got = subset.pick(rows, 6)
    assert got == subset.pick(rows, 6)  # same input, same subset
    assert got == sorted(got) and len(got) == len(set(got)) == 6
    assert not [i for i in got if i.startswith("psf__")]
    assert sum(i.startswith("big__") for i in got) == 4  # 6 * 40/60 and 6 * 20/60 split by size
    assert sum(i.startswith("small__") for i in got) == 2


def test_committed_subset_is_fifty_sorted_unique_ids_without_requests() -> None:
    ids = (SW / "subset.txt").read_text().splitlines()
    assert len(ids) == 50 and len(set(ids)) == 50 and ids == sorted(ids)
    assert not [i for i in ids if i.startswith("psf__requests")]


# --- dataset ----------------------------------------------------------------------------------


def test_fetch_rows_pages_until_the_total(mods: dict) -> None:
    total = 250
    seen: list[int] = []

    def get(url: str) -> dict:
        offset = int(re.search(r"offset=(\d+)", url).group(1))  # type: ignore[union-attr]
        seen.append(offset)
        size = max(0, min(100, total - offset))
        return {
            "num_rows_total": total,
            "rows": [{"row": {"instance_id": str(offset + i)}} for i in range(size)],
        }

    rows = mods["dataset"].fetch_rows(get)
    assert len(rows) == total and rows[-1]["instance_id"] == "249"
    assert seen == [0, 100, 200]


def test_fetch_rows_fails_on_an_empty_page_before_the_total(mods: dict) -> None:
    def get(url: str) -> dict:
        return {"num_rows_total": 10, "rows": []}

    with pytest.raises(RuntimeError, match="no rows at offset 0"):
        mods["dataset"].fetch_rows(get)


# --- 2. run.py: names, docker argv, status, resume -------------------------------------------


def test_image_name_maps_the_double_underscore_and_cell_names_are_docker_safe(mods: dict) -> None:
    common = mods["common"]
    assert (
        common.image_for("django__django-11099")
        == "swebench/sweb.eval.x86_64.django_1776_django-11099:latest"
    )
    name = common.cell(MODEL, "django__django-11099", 2)
    assert name == "nvidia_nvidia_nemotron-3-ultra-550b-a55b__django__django-11099__t2"
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)


def test_group_is_the_par_key_matrix_passes(mods: dict) -> None:
    run = mods["run"]
    assert run.group(MODEL) == "nvidia"
    assert run.group("ollama/qwen3.5:9b") == "ollama"
    assert run.group("claude-softmedium/haiku") == "claude"


def test_script_runs_tether_with_wall_steps_model_and_the_goal_from_a_file(mods: dict) -> None:
    body = mods["run"].script(f"{VENV}/bin/tether", MODEL, 100, 1800)
    assert (
        f"timeout -k 30 1800 {VENV}/bin/tether run --json --tools bash,edit "
        f"--max-steps 100 --model {MODEL} "
        '"$(cat /out/goal.txt)"'
    ) in body
    assert "git -C /testbed diff --cached -- . ':(exclude).tether' >/out/patch.diff" in body
    assert "tether_exit.txt" in body
    assert body.index("source /opt/miniconda3/bin/activate testbed") < body.index("timeout")
    assert body.endswith(f"chown -R {os.getuid()}:{os.getgid()} /out")


def test_docker_argv_mounts_env_and_body_for_a_nvidia_cell(mods: dict) -> None:
    run = mods["run"]
    image = mods["common"].image_for("django__django-11099")
    body = run.script(f"{VENV}/bin/tether", MODEL, 100, 1800)
    argv = run.docker_argv(
        "cell1", "/r/cell1", image, body, MODEL, VENV, HOME, "http://localhost:11435"
    )
    assert argv[:2] == ["docker", "run"] and argv[argv.index("--network") + 1] == "host"
    pairs = {(argv[i], argv[i + 1]) for i in range(len(argv) - 1) if argv[i] in ("-v", "-e")}
    assert ("-e", "TETHER_SANDBOX=container") in pairs and ("-e", "HOME=/root") in pairs
    assert ("-e", "NVIDIA_API_KEY") in pairs  # the name only: the value comes from the environment
    assert ("-e", "OLLAMA_HOST=http://localhost:11435") in pairs
    assert ("-v", f"{VENV}:{VENV}:ro") in pairs
    assert ("-v", f"{HOME}/.local/share/uv/python:{HOME}/.local/share/uv/python:ro") in pairs
    assert ("-v", f"{HOME}/.tether/providers.yaml:/root/.tether/providers.yaml:ro") in pairs
    assert ("-v", "/r/cell1:/out") in pairs
    assert argv[-4:] == [image, "bash", "-c", body]
    assert not any("claude" in a for a in argv)  # no claude mounts for a hosted model


def test_docker_argv_adds_the_claude_cli_for_the_claude_provider(mods: dict) -> None:
    run = mods["run"]
    argv = run.docker_argv("c", "/r/c", "img", "x", "claude-softmedium/haiku", VENV, HOME, "h")
    joined = " ".join(argv)
    assert f"{HOME}/.local/share/claude:{HOME}/.local/share/claude:ro" in joined
    assert f"{HOME}/.local/bin/claude:{HOME}/.local/bin/claude:ro" in joined
    assert f"{HOME}/.claude-softmedium:{HOME}/.claude-softmedium" in joined
    assert f"PATH={run.IMAGE_PATH}:{HOME}/.local/bin" in argv


def test_run_status_says_timeout_infra_or_ok(mods: dict) -> None:
    status = mods["run"].run_status
    assert status(124, "", False) == "timeout"  # coreutils timeout
    assert status(137, "", False) == "timeout"  # killed after the -k grace
    assert status(0, "", True) == "timeout"  # the host had to kill the container
    assert status(None, "", False) == "infra"  # tether never wrote its exit code
    assert status(5, "HTTP 503, unavailable after 3 attempts", False) == "infra"
    assert status(0, "", False) == "ok"
    assert status(5, "some worker error", False) == "ok"


def test_session_fields_parse_tether_json_and_say_when_they_do_not(mods: dict) -> None:
    run = mods["run"]
    out = json.dumps(
        {"status": "COMPLETED", "steps": 12, "tokens": {"prompt": 1000, "completion": 200}}
    )
    assert run.session_fields(out) == {
        "status": "COMPLETED",
        "steps": 12,
        "prompt_tokens": 1000,
        "completion_tokens": 200,
    }
    assert run.session_fields("") == {"parse_error": True}


def test_pending_skips_finished_cells_for_resume(mods: dict) -> None:
    got = mods["run"].pending(["m1"], ["a", "b"], 2, {("m1", "a", 1)})
    assert got == [("m1", "a", 2), ("m1", "b", 1), ("m1", "b", 2)]


def test_read_results_keeps_the_last_record_of_a_rerun(mods: dict, tmp_path: Path) -> None:
    common = mods["common"]
    rows = [
        {"model": "m", "instance": "a", "trial": 1, "pass": False},
        {"model": "m", "instance": "a", "trial": 1, "pass": True},
        {"model": "m", "instance": "b", "trial": 1, "pass": False},
    ]
    common.write_results(str(tmp_path), rows)
    got = common.read_results(str(tmp_path))
    assert [(r["instance"], r["pass"]) for r in got] == [("a", True), ("b", False)]


# --- 3. grade.py ------------------------------------------------------------------------------


def test_verdicts_map_each_bucket_and_leave_ambiguous_out(mods: dict) -> None:
    report = {
        "resolved_ids": ["a"],
        "unresolved_ids": ["b"],
        "empty_patch_ids": ["c"],
        "infra_failure_ids": ["d"],
        "error_ids": ["e"],
        "ambiguous_failure_ids": ["f"],
    }
    got = mods["grade"].verdicts(report)
    assert got == {"a": "resolved", "b": "unresolved", "c": "empty", "d": "infra", "e": "error"}


def test_predictions_take_the_patch_or_an_empty_one(mods: dict, tmp_path: Path) -> None:
    common = mods["common"]
    cell = tmp_path / common.cell("m", "a", 1)
    cell.mkdir()
    (cell / "patch.diff").write_text("diff --git a b\n")
    rows = [
        {"model": "m", "instance": "a", "trial": 1},
        {"model": "m", "instance": "b", "trial": 1},
    ]
    preds = mods["grade"].predictions(rows, str(tmp_path), "m_t1")
    assert preds == [
        {"instance_id": "a", "model_name_or_path": "m_t1", "model_patch": "diff --git a b\n"},
        {"instance_id": "b", "model_name_or_path": "m_t1", "model_patch": ""},
    ]


def test_grade_rows_sets_pass_and_regrades_infra_once(mods: dict) -> None:
    grade = mods["grade"]
    rows = [
        {"model": "m", "instance": "a", "trial": 1, "pass": None},
        {"model": "m", "instance": "b", "trial": 1},
        {"model": "m", "instance": "c", "trial": 1},
    ]
    calls: list[tuple[str, list[str]]] = []

    def run_group(label: str, group: list[dict]) -> dict[str, str]:
        calls.append((label, [r["instance"] for r in group]))
        if label.endswith("-retry"):
            return {"b": "unresolved"}
        return {"a": "resolved", "b": "infra"}

    grade.grade_rows(rows, run_group)
    assert calls == [("m_t1", ["a", "b", "c"]), ("m_t1-retry", ["b"])]
    assert [(r["instance"], r["graded"], r["pass"]) for r in rows] == [
        ("a", "resolved", True),
        ("b", "unresolved", False),
        ("c", "error", False),
    ]


def test_grade_group_reads_the_report_the_harness_names(
    mods: dict, tmp_path: Path, monkeypatch
) -> None:
    grade = mods["grade"]

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        report_dir = Path(cmd[cmd.index("--report_dir") + 1])
        label = cmd[cmd.index("--run_id") + 1]
        assert cmd[cmd.index("--predictions_path") + 1] == str(tmp_path / f"preds_{label}.jsonl")
        report_dir.mkdir(parents=True, exist_ok=True)
        (report_dir / f"{label}.{label}.json").write_text(
            json.dumps({"resolved_ids": ["a"], "error_ids": ["b"]})
        )
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(grade.subprocess, "run", fake_run)
    preds = [{"instance_id": "a", "model_name_or_path": "m_t1", "model_patch": "x"}]
    assert grade.grade_group(str(tmp_path), "m_t1", preds, 2) == {"a": "resolved", "b": "error"}
    assert json.loads((tmp_path / "preds_m_t1.jsonl").read_text()) == preds[0]


def test_grade_group_fails_loudly_without_a_report(mods: dict, tmp_path: Path, monkeypatch) -> None:
    grade = mods["grade"]
    monkeypatch.setattr(
        grade.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1)
    )
    with pytest.raises(RuntimeError, match="no report for m_t1"):
        grade.grade_group(str(tmp_path), "m_t1", [], 1)


# --- 4. reference.py --------------------------------------------------------------------------


def test_reference_finds_the_haiku_run_and_counts_the_subset(mods: dict) -> None:
    ref = mods["reference"]
    board = {
        "leaderboards": [
            {
                "name": "Verified",
                "results": [
                    {"name": "Other", "agent": "mini-SWE-agent", "folder": "x", "date": "d"},
                    {"name": ref.NAME, "agent": ref.AGENT, "folder": "f", "date": "2026-02-17"},
                ],
            }
        ]
    }
    e = ref.entry(board)
    details = {"a": {"resolved": True}, "b": {"resolved": False}, "c": {"resolved": True}}
    got = ref.reference(e, details, ["a", "b"])
    assert got["verified_resolved"] == 2 and got["verified_total"] == 3
    assert got["subset_resolved"] == 1 and got["subset_resolved_ids"] == ["a"]
    assert got["source"].endswith("/f/per_instance_details.json")


def test_reference_refuses_a_missing_instance_and_a_missing_run(mods: dict) -> None:
    ref = mods["reference"]
    with pytest.raises(RuntimeError, match="not on the Verified leaderboard"):
        ref.entry({"leaderboards": []})
    with pytest.raises(RuntimeError, match="no result for z"):
        ref.reference(
            {"name": "n", "agent": "a", "folder": "f", "date": "d"},
            {"a": {"resolved": True}},
            ["z"],
        )
