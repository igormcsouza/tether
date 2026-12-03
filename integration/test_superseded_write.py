"""A file written whole again replays its older write as a prefix (AD-63): what tether sends
(scripted, no model). The latest write of each file stays whole."""

from __future__ import annotations

import json

from integration.kit import Tether
from integration.proxy import Chaos

BODY = "\n".join(f"line_{i} = {i}" for i in range(120))


def test_older_heredoc_write_is_replayed_as_a_prefix(tether: Tether, chaos: Chaos) -> None:
    chaos.script(
        f"cat > a.py << 'EOF'\n{BODY}\nold_tail = 1\nEOF",
        f"cat > a.py << 'EOF'\n{BODY}\nnew_tail = 2\nEOF",
        ("done", "ok"),
    )  # fmt: skip
    tether.run("write a.py", "--tools", "edit,bash", "--max-steps", "4")
    before = json.dumps(chaos.requests[1]["messages"])
    after = json.dumps(chaos.requests[2]["messages"])
    assert "old_tail" in before  # the latest write is whole
    assert "old_tail" not in after and "line_1 = 1" in after and "new_tail" in after
    assert (tether.ws / "a.py").read_text().rstrip().endswith("new_tail = 2")
