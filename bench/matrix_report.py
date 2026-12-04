"""Release matrix summary: the mean over runs per (model, suite) of one version (see matrix.py).

  python3 bench/matrix_report.py <out> --version v0.4.0 [--append]
  python3 bench/matrix_report.py --write-docs [--version v0.4.0]

Reads <out>/swebench/<alias>/results.jsonl (graded by grade.py; run N is trial N), <out>/polyglot/<alias>/results.jsonl
(run N is trial N-1) and <out>/ladder/<alias>/r<N>/results.jsonl (the first attempt of the tether harness). A run's
count is how many of its 50 SWE-bench instances, 34 exercises or 24 tasks passed.
--append adds one row per (model, suite) to bench/history.jsonl; it refuses a short run and a version already
recorded. --write-docs regenerates the table between the markers in docs/benchmarks/matrix.md.
"""

import argparse
import collections
import datetime
import json
import os
import re
import statistics
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import report  # noqa: E402  (bench/report.py: splits failures into outcomes)
from matrix import CTX, MODELS  # noqa: E402

SIZE = {"swebench": 50, "polyglot": 34, "ladder": 24}  # SWE-bench subset, Polyglot-Python exercises, coding-ladder tasks
HISTORY = os.path.join(HERE, "history.jsonl")
REFERENCE = os.path.join(HERE, "swebench", "reference.json")  # bench/swebench/reference.py: mini-SWE-agent + Haiku
DOC = os.path.join(os.path.dirname(HERE), "docs", "benchmarks", "matrix.md")
START, END = "<!-- matrix:start -->", "<!-- matrix:end -->"
NOTE_OF = {"swebench": "SWE-bench Verified subset, bash only, graded by swebench 5.0.2",
           "polyglot": "--poly-verify --seeded", "ladder": "ladder --single, first attempt"}


def read_rows(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]


def dedupe(rows, key):
    """A cell can be written twice (a --force rerun): the last record wins."""
    return list({key(r): r for r in rows}.values())


def runs_of(out, suite, alias):
    """{run number: records}. SWE-bench: one file, trial N is run N. Polyglot: trial N-1 is run N. Ladder: one r<N> dir per run."""
    if suite == "swebench":
        path = os.path.join(out, "swebench", alias, "results.jsonl")
        rows = dedupe(read_rows(path), lambda r: (r["trial"], r["instance"]))
        if any("pass" not in r for r in rows):
            raise SystemExit(f"{path}: not graded yet, run bench/swebench/grade.py on it first")
        runs = {}
        for r in rows:
            runs.setdefault(r["trial"], []).append(r)
        return runs
    if suite == "polyglot":
        rows = dedupe(read_rows(os.path.join(out, "polyglot", alias, "results.jsonl")), lambda r: (r["trial"], r["task"]))
        runs = {}
        for r in rows:
            runs.setdefault(r["trial"] + 1, []).append(r)
        return runs
    base = os.path.join(out, "ladder", alias)
    runs = {}
    for name in os.listdir(base) if os.path.isdir(base) else []:
        path = os.path.join(base, name, "results.jsonl")
        m = re.fullmatch(r"r(\d+)", name)
        if m and os.path.exists(path):
            rows = [r for r in read_rows(path) if r.get("attempt") == 0 and r.get("harness", "tether") == "tether"]
            runs[int(m.group(1))] = dedupe(rows, lambda r: r["task"])
    return runs


def avg(xs, nd=1):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    return round(statistics.fmean(xs)) if nd == 0 else round(statistics.fmean(xs), nd)


def summarize(runs, suite):
    """Passed per run, then mean, min and max over the runs; None when there is no run."""
    if not runs:
        return None
    rows = [r for k in sorted(runs) for r in runs[k]]
    per_run = [sum(1 for r in runs[k] if r["pass"]) for k in sorted(runs)]
    # SWE-bench rows have no score: the pass is the score
    s = {
        "runs": len(runs), "per_run": per_run, "cells": len(rows), "passed_total": sum(per_run),
        "passed_mean": avg(per_run, 2), "passed_min": min(per_run), "passed_max": max(per_run),
        "score_mean": avg([r["score"] for r in rows if "score" in r], 3), "steps_mean": avg([r.get("steps") for r in rows]),
        "prompt_mean": avg([r.get("prompt_tokens") for r in rows], 0), "wall_mean": avg([r.get("wall_s") for r in rows], 0),
        "short": [k for k in sorted(runs) if len(runs[k]) != SIZE[suite]],
    }
    if suite == "polyglot":
        outcomes = collections.Counter(report.outcome(r) for r in rows)
        s.update(fail_max_steps=outcomes["max_steps"], fail_wall_cap=outcomes["timeout"])
    return s


def print_table(summaries):
    print("| model | suite | runs | passed per run | mean passed | min-max | mean score | mean prompt tokens | mean wall (s) |")
    print("|---|---|---|---|---|---|---|---|---|")
    for (alias, suite), s in summaries.items():
        if s is None:
            print(f"| {alias} | {suite} | 0 | - | - | - | - | - | - |")
            continue
        score = "-" if s["score_mean"] is None else s["score_mean"]
        print(f"| {alias} | {suite} | {s['runs']} | {', '.join(map(str, s['per_run']))} | "
              f"{s['passed_mean']:.1f}/{SIZE[suite]} | {s['passed_min']}-{s['passed_max']} | {score} | "
              f"{s['prompt_mean']} | {s['wall_mean']} |")
        if s["short"]:
            print(f"note: {alias} {suite}: runs {s['short']} have fewer than {SIZE[suite]} records", file=sys.stderr)
    if os.path.exists(REFERENCE):
        with open(REFERENCE) as f:
            ref = json.load(f)
        print(f"reference: {ref['name']} with {ref['agent']} (Verified {ref['verified_resolved']}/{ref['verified_total']}): "
              f"{ref['subset_resolved']}/{ref['subset_total']} on the SWE-bench subset")


def history_row(version, alias, suite, s):
    row = {
        "date": datetime.date.today().isoformat(), "version": version, "model": MODELS[alias]["id"], "runner": "tether",
        "tasks": f"{suite}-{SIZE[suite]}", "trials": s["runs"], "context": CTX, "runs": s["cells"],
        "passed": s["passed_total"], "pass_rate": round(s["passed_total"] / s["cells"], 3), "mean_score": s["score_mean"],
        "mean_steps": s["steps_mean"], "mean_prompt_tokens": s["prompt_mean"], "mean_wall_s": s["wall_mean"],
        "note": f"release matrix {version}: {s['runs']} runs, mean and min-max of passes per run; "
                + NOTE_OF[suite],
        "suite": suite, "runs_per_model": s["runs"], "passed_mean": s["passed_mean"],
        "passed_min": s["passed_min"], "passed_max": s["passed_max"],
    }
    if suite == "polyglot":
        row.update(fail_max_steps=s["fail_max_steps"], fail_wall_cap=s["fail_wall_cap"])
    return row


def append(version, summaries):
    recorded = read_rows(HISTORY)
    short = [f"{a} {s}" for (a, s), v in summaries.items() if v and v["short"]]
    if short:
        raise SystemExit(f"not appended, finish these runs first (matrix.py resumes): {', '.join(short)}")
    new = []
    for (alias, suite), s in summaries.items():
        if s is None:
            print(f"skipped {alias} {suite}: no runs")
            continue
        if any(r.get("version") == version and r.get("suite") == suite and r.get("model") == MODELS[alias]["id"]
               and "runs_per_model" in r for r in recorded):
            raise SystemExit(f"already in {HISTORY}: {version} {alias} {suite}")
        new.append(history_row(version, alias, suite, s))
    with open(HISTORY, "a") as f:
        for row in new:
            f.write(json.dumps(row) + "\n")
    print(f"appended {len(new)} row(s) to {HISTORY}")


def write_docs(label):
    rows = [r for r in read_rows(HISTORY) if "runs_per_model" in r]
    cols = [(alias, suite) for suite in SIZE for alias in MODELS]
    lines = ["| version | " + " | ".join(f"{MODELS[a]['label']} {s}" for a, s in cols) + " |",
             "|---|" + "---|" * len(cols)]
    if not rows:
        lines.append(f"| {label} | " + " | ".join("pending" for _ in cols) + " |")
    for version in dict.fromkeys(r["version"] for r in rows):
        cells = []
        for alias, suite in cols:
            hit = [r for r in rows if r["version"] == version and r["suite"] == suite and r["model"] == MODELS[alias]["id"]]
            if hit:
                h = hit[-1]
                cells.append(f"{h['passed_mean']:.1f}/{SIZE[suite]} ({h['passed_min']}-{h['passed_max']})")
            else:
                cells.append("pending")
        lines.append(f"| {version} | " + " | ".join(cells) + " |")
    with open(DOC) as f:
        text = f.read()
    before, start, rest = text.partition(START)
    _, end, after = rest.partition(END)
    if not (start and end):
        raise SystemExit(f"{DOC}: the markers {START} and {END} are missing")
    with open(DOC, "w") as f:
        f.write(before + START + "\n" + "\n".join(lines) + "\n" + END + after)
    print(f"wrote {len(lines) - 2} row(s) to {DOC}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Release matrix: mean over runs per (model, suite) of one version.")
    ap.add_argument("out", nargs="?", help="the matrix.py --out directory")
    ap.add_argument("--version", help="the release, e.g. v0.4.0")
    ap.add_argument("--append", action="store_true", help="add one row per (model, suite) to bench/history.jsonl")
    ap.add_argument("--write-docs", action="store_true", help="regenerate the table in docs/benchmarks/matrix.md")
    a = ap.parse_args(argv)
    if a.out:  # summarize (and append) first, so --append --write-docs puts the new rows in the docs
        if not a.version:
            ap.error("need --version with <out>")
        out = os.path.abspath(a.out)
        summaries = {(alias, suite): summarize(runs_of(out, suite, alias), suite) for suite in SIZE for alias in MODELS}
        print_table(summaries)
        if a.append:
            append(a.version, summaries)
    elif not a.write_docs:
        ap.error("need <out> and --version (or --write-docs)")
    if a.write_docs:
        return write_docs(a.version or "next release")
    return 0


if __name__ == "__main__":
    sys.exit(main())
