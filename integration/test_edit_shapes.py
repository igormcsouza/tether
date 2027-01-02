"""#317: a correct diff sent to `edit replace <path>` is applied. Scripted: the proxy answers
with a fixed command, so the result never depends on what the model says."""

from __future__ import annotations

from integration.kit import Tether

DIFF = "@@ -1,3 +1,3 @@\n x = 1\n-y = 2\n+y = 20\n z = 3\n"


def test_diff_sent_to_replace_is_applied(tether: Tether, chaos) -> None:
    chaos.script(("edit replace f.py", DIFF))
    (tether.ws / "f.py").write_text("x = 1\ny = 2\nz = 3\n")
    tether.run("shapes", "--tools", "edit", "--verify", "true", "--max-steps", "3")
    assert (tether.ws / "f.py").read_text() == "x = 1\ny = 20\nz = 3\n"


def test_content_flag_after_the_verb_is_not_written_into_the_file(tether: Tether, chaos) -> None:
    """#428: `edit write p --content c` writes `c`, not the flag text."""
    chaos.script(
        ("""edit write f.py --content 'x = 1\\ny = "2"'""", None),
        ('edit append f.py --text "z = 3"', None),
    )
    tether.run("shapes", "--tools", "edit", "--verify", "true", "--max-steps", "4")
    assert (tether.ws / "f.py").read_text().split("\n")[:3] == ["x = 1", 'y = "2"', "z = 3"]
