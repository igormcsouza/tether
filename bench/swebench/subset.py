"""Pick the SWE-bench Verified subset for the release matrix (deterministic).

  python3 bench/swebench/subset.py [--n 50] [--out bench/swebench/subset.txt]

Slots per repo are split by largest remainder over repo sizes (psf/requests excluded: its tests
need the internet). Each repo's ids are drawn with random.Random(seed) and the union is sorted,
so re-running writes the same file.
"""

import argparse
import collections
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dataset  # noqa: E402  (bench/swebench/dataset.py)

HERE = os.path.dirname(os.path.abspath(__file__))
EXCLUDE = {"psf/requests"}


def allocate(counts: dict[str, int], n: int) -> dict[str, int]:
    """Split n slots over repos in proportion to their sizes (largest remainder, ties by name)."""
    total = sum(counts.values())
    quota = {repo: n * c / total for repo, c in counts.items()}
    slots = {repo: math.floor(q) for repo, q in quota.items()}
    left = n - sum(slots.values())
    for repo in sorted(counts, key=lambda r: (-(quota[r] - slots[r]), r))[:left]:
        slots[repo] += 1
    return slots


def pick(rows: list[dict], n: int = 50, seed: int = 0) -> list[str]:
    by_repo: dict[str, list[str]] = collections.defaultdict(list)
    for row in rows:
        if row["repo"] not in EXCLUDE:
            by_repo[row["repo"]].append(row["instance_id"])
    slots = allocate({repo: len(ids) for repo, ids in by_repo.items()}, n)
    rng = random.Random(seed)
    chosen: list[str] = []
    for repo in sorted(by_repo):
        chosen += rng.sample(sorted(by_repo[repo]), slots[repo])
    return sorted(chosen)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write the SWE-bench Verified subset (one id per line).")
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--out", default=os.path.join(HERE, "subset.txt"))
    a = ap.parse_args(argv)
    ids = pick(dataset.fetch_rows(), a.n)
    with open(a.out, "w") as f:
        f.write("".join(i + "\n" for i in ids))
    print(f"wrote {len(ids)} ids to {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
