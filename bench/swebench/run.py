"""SWE-bench Verified cells for tether, bash only: one docker container per cell (model, instance, trial).

  python3 bench/swebench/run.py --models nvidia/nvidia/nemotron-3-ultra-550b-a55b --trials 3 \\
      --tether-venv <dir> --out <dir> [--par ollama=1,claude=3,nvidia=6] [--max-steps 100] \\
      [--wall 1800] [--ids a,b]

The cell's container is the instance's image (repo at /testbed, conda env `testbed`). The tether venv
(built on uv's managed Python) is mounted read-only at its own absolute path, so tether runs inside
the image. When tether stops, the cell's patch is `git diff` of /testbed (tether's .tether excluded);
grade.py grades it. Writes <out>/<cell>/{done.json,patch.diff,stdout.txt,stderr.txt} and one line in
<out>/results.jsonl. A cell already in results.jsonl is skipped (resume).
"""

import argparse
import asyncio
import json
import os
import re
import shlex
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import common  # noqa: E402  (bench/swebench/common.py)
import dataset  # noqa: E402  (bench/swebench/dataset.py)

GOAL_TAIL = "Fix this issue in the repository at /testbed. Do not modify the tests."
PROVIDER_ERROR = re.compile(r"unavailable after|ProviderError|429|503|Not Found")
KILL_GRACE = 900  # seconds past --wall before the host kills the container (the in-container timeout comes first)
TIMEOUT_EXITS = (124, 137)  # coreutils timeout: TERM, or KILL after -k
IMAGE_PATH = "/opt/miniconda3/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"  # the image PATH (claude adds its dir)
SUBSET = os.path.join(HERE, "subset.txt")


def group(model: str) -> str:
    """bench/matrix.py's --par key for a model: ollama/ local, claude* the claude command provider, else NVIDIA."""
    return "ollama" if model.startswith("ollama/") else "claude" if model.startswith("claude") else "nvidia"


def script(tether: str, model: str, steps: int, wall: int) -> str:
    """The container's shell. Fixed text: the goal is read from /out/goal.txt, never spliced in."""
    run = shlex.join(["timeout", "-k", "30", str(wall), tether, "run", "--json", "--tools", "bash,edit",
                      "--max-steps", str(steps), "--model", model])
    return "\n".join([
        "cd /testbed",
        "source /opt/miniconda3/bin/activate testbed",  # the instance's env: the repo's deps and python
        f'{run} "$(cat /out/goal.txt)" >/out/stdout.txt 2>/out/stderr.txt </dev/null',
        "echo $? >/out/tether_exit.txt",
        "git -C /testbed add -A && git -C /testbed diff --cached -- . ':(exclude).tether' >/out/patch.diff",
        f"chown -R {os.getuid()}:{os.getgid()} /out",  # docker runs as root; the host user owns the cell
    ])


def docker_argv(name: str, cell_dir: str, image: str, body: str, model: str, tether_venv: str,
                home: str, ollama_host: str) -> list[str]:
    uv_py = os.path.join(home, ".local", "share", "uv", "python")
    argv = ["docker", "run", "--rm", "--name", name, "--network", "host",
            "-e", "TETHER_SANDBOX=container", "-e", "HOME=/root", "-e", "NVIDIA_API_KEY",
            "-e", f"OLLAMA_HOST={ollama_host}",
            "-v", f"{cell_dir}:/out",
            "-v", f"{home}/.tether/providers.yaml:/root/.tether/providers.yaml:ro",
            "-v", f"{tether_venv}:{tether_venv}:ro", "-v", f"{uv_py}:{uv_py}:ro"]
    if group(model) == "claude":  # the claude command provider needs the CLI and its config
        local = os.path.join(home, ".local")
        argv += ["-v", f"{local}/share/claude:{local}/share/claude:ro",
                 "-v", f"{local}/bin/claude:{local}/bin/claude:ro",
                 "-v", f"{home}/.claude-softmedium:{home}/.claude-softmedium",
                 "-e", f"PATH={IMAGE_PATH}:{local}/bin"]
    return argv + [image, "bash", "-c", body]


def run_status(tether_rc: int | None, stderr: str, killed: bool) -> str:
    """ok, timeout (the wall clock stopped it), or infra (no tether exit, or a provider failure)."""
    if killed or tether_rc in TIMEOUT_EXITS:
        return "timeout"
    if tether_rc is None or (tether_rc == 5 and PROVIDER_ERROR.search(stderr)):
        return "infra"
    return "ok"


def session_fields(stdout: str) -> dict:
    """steps and tokens from `tether run --json` (one JSON object on stdout)."""
    try:
        j = json.loads(stdout)
    except ValueError:
        return {"parse_error": True}
    tokens = j.get("tokens") or {}
    return {"status": j.get("status"), "steps": j.get("steps"),
            "prompt_tokens": tokens.get("prompt"), "completion_tokens": tokens.get("completion")}


def pending(models: list[str], ids: list[str], trials: int, done: set[tuple]) -> list[tuple]:
    return [(m, i, t) for m in models for i in ids for t in range(1, trials + 1) if (m, i, t) not in done]


def _read(path: str) -> str:
    return open(path, errors="replace").read() if os.path.exists(path) else ""


async def _quiet(*argv: str) -> int:
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.DEVNULL,
                                                stderr=asyncio.subprocess.DEVNULL)
    return await proc.wait()


async def run_cell(sem: dict, pulls: dict, args: argparse.Namespace, goal: str, rec: tuple) -> dict:
    model, instance, trial = rec
    name = common.cell(model, instance, trial)
    cell_dir = os.path.join(args.out, name)
    image = common.image_for(instance)
    async with sem[group(model)]:
        async with pulls.setdefault(image, asyncio.Lock()):  # one pull per image, not counted in wall_s
            if await _quiet("docker", "image", "inspect", image) != 0:
                pulled = await _quiet("docker", "pull", image)
                if pulled != 0:
                    return _record(model, instance, trial, args.out, cell_dir, None, pulled, 0.0, "infra", {})
        shutil.rmtree(cell_dir, ignore_errors=True)
        os.makedirs(cell_dir)
        with open(os.path.join(cell_dir, "goal.txt"), "w") as f:
            f.write(goal)
        argv = docker_argv(name, cell_dir, image, script(f"{args.tether_venv}/bin/tether", model, args.max_steps, args.wall),
                           model, args.tether_venv, os.path.expanduser("~"), args.ollama_host)
        t0 = time.time()
        killed = False
        with open(os.path.join(cell_dir, "docker.log"), "wb") as log:
            proc = await asyncio.create_subprocess_exec(*argv, stdout=log, stderr=asyncio.subprocess.STDOUT)
            try:
                rc = await asyncio.wait_for(proc.wait(), args.wall + KILL_GRACE)
            except asyncio.TimeoutError:
                killed = True
                await _quiet("docker", "kill", name)
                rc = await proc.wait()
        wall = round(time.time() - t0, 1)
        tether_text = _read(os.path.join(cell_dir, "tether_exit.txt")).strip()
        tether_rc = int(tether_text) if tether_text.isdigit() else None
        stdout, stderr = _read(os.path.join(cell_dir, "stdout.txt")), _read(os.path.join(cell_dir, "stderr.txt"))
        status = run_status(tether_rc, stderr + stdout, killed)  # a provider failure is in the JSON on stdout
        exit_code = tether_rc if tether_rc is not None else rc
        return _record(model, instance, trial, args.out, cell_dir, exit_code, rc, wall, status, session_fields(stdout))


def _record(model, instance, trial, out, cell_dir, exit_code, docker_rc, wall, status, fields) -> dict:
    patch = _read(os.path.join(cell_dir, "patch.diff"))
    row = {"model": model, "instance": instance, "trial": trial, "wall_s": wall,
           "exit": exit_code if exit_code is not None else docker_rc, "status": fields.get("status"),
           "steps": fields.get("steps"), "prompt_tokens": fields.get("prompt_tokens"),
           "completion_tokens": fields.get("completion_tokens"), "patch_chars": len(patch), "run_status": status}
    if fields.get("parse_error"):
        row["parse_error"] = True
    os.makedirs(cell_dir, exist_ok=True)
    with open(os.path.join(cell_dir, "done.json"), "w") as f:
        json.dump(row, f)
    with open(os.path.join(out, "results.jsonl"), "a") as f:
        f.write(json.dumps(row) + "\n")
    print(f"{common.cell(model, instance, trial)}: {status} exit={row['exit']} {wall}s steps={row['steps']}", flush=True)
    return row


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="SWE-bench Verified cells for tether (bash only), one container each.")
    ap.add_argument("--models", required=True, help="tether model ids, comma separated")
    ap.add_argument("--trials", type=int, default=3)
    ap.add_argument("--tether-venv", required=True, help="a uv venv with tether-sdk installed (bin/tether)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--par", default="ollama=1,claude=3,nvidia=6", help="parallel cells per provider group")
    ap.add_argument("--max-steps", type=int, default=100)
    ap.add_argument("--wall", type=int, default=1800, help="seconds per cell before tether is stopped")
    ap.add_argument("--ids", default="", help="comma separated instance ids (default: bench/swebench/subset.txt)")
    a = ap.parse_args(argv)
    a.tether_venv = os.path.abspath(a.tether_venv)
    a.out = os.path.abspath(a.out)
    a.ollama_host = "http://localhost:11435"  # the bench's tether-ollama container, as bench/run.py and the ladder
    if not os.path.isfile(f"{a.tether_venv}/bin/tether"):
        ap.error(f"no tether at {a.tether_venv}/bin/tether (use a venv with tether-sdk)")
    py = os.path.realpath(f"{a.tether_venv}/bin/python")
    if not py.startswith(os.path.expanduser("~/.local/share/uv/python/")):
        ap.error(f"{a.tether_venv} runs {py}, which the image does not have: build it with "
                 "`uv venv --python 3.12 --managed-python <dir>`")
    if not os.path.exists(os.path.expanduser("~/.tether/providers.yaml")):
        ap.error("~/.tether/providers.yaml is mounted into the cells and must exist")
    models = a.models.split(",")
    sem = {k: asyncio.Semaphore(int(v)) for k, v in (x.split("=") for x in a.par.split(","))}
    if {group(m) for m in models} - sem.keys():
        ap.error(f"--par needs {sorted({group(m) for m in models})}")
    if any(group(m) == "nvidia" for m in models) and not os.environ.get("NVIDIA_API_KEY"):
        ap.error("NVIDIA_API_KEY is not set")
    rows = dataset.fetch_rows()
    problems = {r["instance_id"]: r["problem_statement"] for r in rows}
    if a.ids:
        ids = a.ids.split(",")
    else:
        with open(SUBSET) as f:
            ids = [line.strip() for line in f if line.strip()]
    unknown = [i for i in ids if i not in problems]
    if unknown:
        ap.error(f"not in SWE-bench Verified: {', '.join(unknown)}")
    os.makedirs(a.out, exist_ok=True)
    done = {(r["model"], r["instance"], r["trial"]) for r in common.read_results(a.out)}
    cells = pending(models, ids, a.trials, done)
    print(f"{len(cells)} cells", flush=True)
    pulls: dict = {}
    goals = {i: f"{problems[i].strip()}\n\n{GOAL_TAIL}" for i in ids}
    await asyncio.gather(*(run_cell(sem, pulls, a, goals[i], (m, i, t)) for m, i, t in cells))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
