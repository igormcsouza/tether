"""SWE-bench Verified rows (500) from the Hugging Face datasets server: public, no key, stdlib only.

Rows come back in dataset order, so the subset and the cells are the same on every run.
"""

import json
import urllib.request

URL = (
    "https://datasets-server.huggingface.co/rows?dataset=SWE-bench%2FSWE-bench_Verified"
    "&config=default&split=test&offset={offset}&length=100"
)


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def fetch_rows(get=_get) -> list[dict]:
    """Every row, in dataset order. `get(url) -> page` is injected by the unit tests."""
    rows: list[dict] = []
    while True:
        page = get(URL.format(offset=len(rows)))
        batch = [r["row"] for r in page["rows"]]
        rows += batch
        if len(rows) >= page["num_rows_total"]:
            return rows
        if not batch:  # an empty page before the total is an error, not a short last page
            raise RuntimeError(f"datasets server returned no rows at offset {len(rows)}")
