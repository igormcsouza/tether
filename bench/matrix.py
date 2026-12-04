"""Release matrix: three models x (Polyglot-Python, coding ladder) x N runs, for one cut version.

  python3 bench/matrix.py --version v0.4.0 --tether-bin .venv/bin/tether --out /data/matrix-v0.4.0 [--dry-run]

Three queues run at once. The local model owns the GPU, so its cells run one at a time; the hosted
models run beside it (`--par` per provider group, as bench/run.py). Inside a queue the cells run in order:
SWE-bench Verified (bench/swebench/run.py, all its trials, then grade.py), then one ladder call per run.
Polyglot-Python stays selectable with `--suites polyglot`. Every cell is resumable (run.py, grade.py and
ladder/run.py skip finished cells), so running the same command again resumes.
Summary: python3 bench/matrix_report.py <out> --version v0.4.0
SWE-bench runs tether inside the instance images: --tether-bin must be in a venv built on uv's managed
Python (`uv venv --python 3.12 --managed-python <dir>`), see docs/benchmarks/swebench.md.
"""

import argparse
import asyncio
import os
import shlex
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
MODELS = {  # provider prefix + name = tether model id; group = bench/run.py group(id)
    "qwen": {"label": "qwen3.5:9b", "id": "ollama/qwen3.5:9b", "provider": "ollama", "name": "qwen3.5:9b", "group": "ollama"},
    "haiku": {"label": "haiku", "id": "claude-softmedium/haiku", "provider": "claude-softmedium", "name": "haiku", "group": "claude"},
    "nemotron": {"label": "nemotron", "id": "nvidia/nvidia/nemotron-3-ultra-550b-a55b", "provider": "nvidia",
                 "name": "nvidia/nemotron-3-ultra-550b-a55b", "group": "nvidia"},
}
SUITES = ("swebench", "polyglot", "ladder")
DEFAULT_SUITES = "swebench,ladder"  # polyglot is saturated for Haiku and Nemotron (PO, 2026-12-04)
CTX = 32768  # tether's default window, used for the ladder too (the ladder's own default is 8192)
PAR = "ollama=1,claude=3,nvidia=6"  # bench/run.py --par: the GPU one at a time, hosted groups beside it


def plan(models, suites, out, tether_bin, runs):
    """{alias: [(label, argv)]} in run order. `out` and `tether_bin` must be absolute: the children run in a workspace."""
    queues = {}
    for alias in models:
        m, cells = MODELS[alias], []
        if "swebench" in suites:
            # the tether venv is the parent of bin/: run.py mounts it into each container
            cells.append((f"swebench-{alias}", [
                sys.executable, f"{HERE}/swebench/run.py", "--models", m["id"], "--trials", str(runs),
                "--tether-venv", os.path.dirname(os.path.dirname(tether_bin)), "--out", f"{out}/swebench/{alias}",
                "--par", PAR]))
            cells.append((f"swebench-grade-{alias}", [
                sys.executable, f"{HERE}/swebench/grade.py", f"{out}/swebench/{alias}"]))
        if "polyglot" in suites:
            cells.append((f"polyglot-{alias}", [
                sys.executable, f"{HERE}/run.py", "--runners", "tether", "--models", m["id"], "--tasks", "polyglot",
                "--trials", str(runs), "--poly-verify", "--seeded", "--tether-bin", tether_bin,
                "--out", f"{out}/polyglot/{alias}", "--par", PAR]))
        if "ladder" in suites:
            for k in range(1, runs + 1):
                cells.append((f"ladder-{alias}-r{k}", [
                    # the ladder imports tether (tether.schema): the release venv's python has it
                    os.path.join(os.path.dirname(tether_bin), "python"), f"{HERE}/ladder/run.py", "--single", "--models", m["name"], "--provider", m["provider"],
                    "--ctx", f"{m['name']}={CTX}", "--tether-bin", tether_bin, "--out", f"{out}/ladder/{alias}/r{k}"]))
        queues[alias] = cells
    return queues


async def run_queue(cells, logs, log):
    failed = 0
    for label, argv in cells:
        log(f"start {label}: {shlex.join(argv)}")
        with open(os.path.join(logs, f"{label}.log"), "ab") as lf:
            proc = await asyncio.create_subprocess_exec(*argv, stdout=lf, stderr=asyncio.subprocess.STDOUT)
            code = await proc.wait()
        log(f"exit {code}: {label}")
        failed += code != 0
    return failed


async def run_all(queues, logs, log):
    return sum(await asyncio.gather(*(run_queue(cells, logs, log) for cells in queues.values())))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Release matrix: 3 models x SWE-bench Verified and the coding ladder x N runs.")
    ap.add_argument("--version", required=True, help="the cut release, e.g. v0.4.0 (written to the log)")
    ap.add_argument("--tether-bin", required=True, help="the tether build under test: a venv's bin/tether or a path")
    ap.add_argument("--out", required=True)
    ap.add_argument("--models", default=",".join(MODELS), help=f"any of {','.join(MODELS)}")
    ap.add_argument("--suites", default=DEFAULT_SUITES, help=f"any of {','.join(SUITES)}")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true", help="print the plan and start nothing")
    a = ap.parse_args(argv)
    models, suites = a.models.split(","), a.suites.split(",")
    if not set(models) <= MODELS.keys():
        ap.error(f"unknown model in --models; choose from {','.join(MODELS)}")
    if not set(suites) <= set(SUITES):
        ap.error(f"unknown suite in --suites; choose from {','.join(SUITES)}")
    if a.runs < 1:
        ap.error("--runs must be at least 1")
    out = os.path.abspath(a.out)
    tether_bin = os.path.abspath(a.tether_bin) if os.sep in a.tether_bin else a.tether_bin
    queues = plan(models, suites, out, tether_bin, a.runs)
    if a.dry_run:
        print(f"matrix {a.version}: tether {tether_bin}, {a.runs} runs, out {out}")
        for alias, cells in queues.items():
            where = "one cell at a time, owns the GPU" if alias == "qwen" else "beside the other queues"
            print(f"queue {alias} ({where}):")
            for label, argv in cells:
                print(f"  {label}: {shlex.join(argv)}")
        print("dry run: nothing started")
        return 0
    if not shutil.which(tether_bin):
        ap.error(f"tether not found: {tether_bin}")
    logs = os.path.join(out, "logs")
    os.makedirs(logs, exist_ok=True)

    def log(msg):
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
        with open(os.path.join(out, "matrix.log"), "a") as f:
            f.write(line + "\n")
        print(line, flush=True)

    log(f"matrix {a.version}: tether {tether_bin}, {a.runs} runs")
    failed = asyncio.run(run_all(queues, logs, log))
    log(f"done: {failed} cell(s) exited non-zero")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
