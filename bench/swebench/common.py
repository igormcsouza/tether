"""Names and results shared by run.py, grade.py and the matrix (SWE-bench Verified cells)."""

import json
import os
import re


def safe(model: str) -> str:
    """A model id as a file or container name: `nvidia/x:y` -> `nvidia_x_y`."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", model)


def cell(model: str, instance: str, trial: int) -> str:
    return f"{safe(model)}__{instance}__t{trial}"


def image_for(instance: str) -> str:
    """The official instance image (Docker Hub): `django__django-1` -> `django_1776_django-1`."""
    return "swebench/sweb.eval.x86_64." + instance.replace("__", "_1776_") + ":latest"


def read_results(out: str) -> list[dict]:
    """One record per (model, instance, trial): a rerun appends, and the last record counts."""
    path = os.path.join(out, "results.jsonl")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        rows = [json.loads(line) for line in f if line.strip()]
    return list({(r["model"], r["instance"], r["trial"]): r for r in rows}.values())


def write_results(out: str, rows: list[dict]) -> None:
    with open(os.path.join(out, "results.jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
