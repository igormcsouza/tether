"""Grade the SWE-bench cells of one run dir with the official harness; write pass and graded per cell.

  python3 bench/swebench/grade.py <out> [--workers 4]

One predictions file per (model, trial), `preds_<model>_t<k>.jsonl`, from each cell's patch.diff ("" when
the cell left none). The harness is swebench 5.0.2, run with uv: it is not a tether dependency (Rule 7).
graded is resolved | unresolved | empty | infra | error; infra failures are graded once more.
"""

import argparse
import collections
import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402  (bench/swebench/common.py)

GRADER = ["uv", "run", "--no-project", "--with", "swebench==5.0.2", "python", "-m",
          "swebench.harness.run_evaluation", "--dataset_name", "SWE-bench/SWE-bench_Verified"]
BUCKETS = (("resolved_ids", "resolved"), ("unresolved_ids", "unresolved"), ("empty_patch_ids", "empty"),
           ("infra_failure_ids", "infra"), ("error_ids", "error"))


def verdicts(report: dict) -> dict[str, str]:
    """instance id -> graded, from one harness report. An id in no bucket (ambiguous) is an error."""
    out: dict[str, str] = {}
    for key, name in BUCKETS:
        for iid in report.get(key, []):
            out[iid] = name
    return out


def predictions(rows: list[dict], out: str, label: str) -> list[dict]:
    preds = []
    for r in rows:
        path = os.path.join(out, common.cell(r["model"], r["instance"], r["trial"]), "patch.diff")
        patch = open(path, errors="replace").read() if os.path.exists(path) else ""
        preds.append({"instance_id": r["instance"], "model_name_or_path": label, "model_patch": patch})
    return preds


def grade_group(out: str, label: str, preds: list[dict], workers: int) -> dict[str, str]:
    """Run the official harness on one predictions file; returns {instance id: graded}."""
    preds_path = os.path.join(out, f"preds_{label}.jsonl")
    with open(preds_path, "w") as f:
        f.writelines(json.dumps(p) + "\n" for p in preds)
    report_dir = os.path.join(out, "reports")
    cmd = [*GRADER, "--predictions_path", preds_path, "--run_id", label, "--max_workers", str(workers),
           "--report_dir", report_dir]
    proc = subprocess.run(cmd, cwd=out, check=False)
    # the harness names its report <model_name_or_path>.<run_id>.json
    report_path = os.path.join(report_dir, f"{label}.{label}.json")
    if not os.path.exists(report_path):
        raise RuntimeError(f"no report for {label} (harness exit {proc.returncode}); see {out}/logs")
    with open(report_path) as f:
        return verdicts(json.load(f))


def grade_rows(rows: list[dict], run_group) -> None:
    """Set pass and graded on every row. run_group(label, rows) grades one (model, trial) group."""
    groups: dict[tuple, list[dict]] = collections.defaultdict(list)
    for r in rows:
        groups[(r["model"], r["trial"])].append(r)
    for (model, trial), group in sorted(groups.items()):
        label = f"{common.safe(model)}_t{trial}"
        verdict = run_group(label, group)
        infra = [r for r in group if verdict.get(r["instance"]) == "infra"]
        if infra:  # an infra failure is graded once more, alone
            verdict.update(run_group(f"{label}-retry", infra))
        for r in group:
            graded = verdict.get(r["instance"], "error")
            r["graded"], r["pass"] = graded, graded == "resolved"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Grade SWE-bench cells with the official harness.")
    ap.add_argument("out", help="the run.py --out directory")
    ap.add_argument("--workers", type=int, default=4, help="harness --max_workers")
    a = ap.parse_args(argv)
    out = os.path.abspath(a.out)
    rows = common.read_results(out)
    if not rows:
        ap.error(f"no results in {out}/results.jsonl: run run.py first")

    def run_group(label: str, group: list[dict]) -> dict[str, str]:
        verdict = grade_group(out, label, predictions(group, out, label), a.workers)
        print(f"{label}: {collections.Counter(verdict.get(r['instance'], 'error') for r in group)}", flush=True)
        return verdict

    grade_rows(rows, run_group)
    common.write_results(out, rows)
    print(f"graded {len(rows)} cell(s) in {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
