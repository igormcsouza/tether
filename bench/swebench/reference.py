"""Reference point for the SWE-bench table: mini-SWE-agent + Claude 4.5 Haiku (high), Verified, bash only.

  python3 bench/swebench/reference.py [--out bench/swebench/reference.json]

The leaderboard (SWE-bench/swe-bench.github.io) names the submission folder; its per-instance results are
in SWE-bench/experiments. Counts the resolved ids on bench/swebench/subset.txt and writes reference.json.
"""

import argparse
import json
import os
import sys
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
LEADERBOARDS = "https://raw.githubusercontent.com/SWE-bench/swe-bench.github.io/master/data/leaderboards.json"
DETAILS = "https://raw.githubusercontent.com/SWE-bench/experiments/main/evaluation/verified/{folder}/per_instance_details.json"
NAME, AGENT = "Claude 4.5 Haiku (high)", "mini-SWE-agent"


def _get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def entry(leaderboards: dict) -> dict:
    """The Verified leaderboard row for the reference run (its folder names the experiments submission)."""
    for board in leaderboards["leaderboards"]:
        if board.get("name") == "Verified":
            for e in board["results"]:
                if e.get("name") == NAME and e.get("agent") == AGENT:
                    return e
    raise RuntimeError(f"{NAME!r} ({AGENT}) is not on the Verified leaderboard")


def reference(e: dict, details: dict, subset: list[str]) -> dict:
    missing = [i for i in subset if i not in details]
    if missing:
        raise RuntimeError(f"the reference run has no result for {', '.join(missing)}")
    resolved = sorted(i for i in subset if details[i]["resolved"])
    return {
        "name": e["name"], "agent": e["agent"], "folder": e["folder"], "date": e["date"],
        "verified_resolved": sum(1 for v in details.values() if v["resolved"]), "verified_total": len(details),
        "subset_resolved": len(resolved), "subset_total": len(subset), "subset_resolved_ids": resolved,
        "source": DETAILS.format(folder=e["folder"]),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Haiku mini-SWE-agent reference on the subset.")
    ap.add_argument("--out", default=os.path.join(HERE, "reference.json"))
    ap.add_argument("--subset", default=os.path.join(HERE, "subset.txt"))
    a = ap.parse_args(argv)
    with open(a.subset) as f:
        subset = [line.strip() for line in f if line.strip()]
    e = entry(_get_json(LEADERBOARDS))
    ref = reference(e, _get_json(DETAILS.format(folder=e["folder"])), subset)
    with open(a.out, "w") as f:
        json.dump(ref, f, indent=2)
        f.write("\n")
    print(f"{ref['name']} ({ref['agent']}): {ref['verified_resolved']}/{ref['verified_total']} Verified, "
          f"{ref['subset_resolved']}/{ref['subset_total']} on the subset")
    return 0


if __name__ == "__main__":
    sys.exit(main())
