"""TETHER_OLLAMA_FALLBACK picks an installed model of the requested family and the session records
it (AD-5: no model preferred by name, no vendor check in the harness). Scripted, no model."""

from __future__ import annotations

import json

from integration.kit import Tether
from integration.proxy import Chaos


def test_missing_model_falls_back_to_its_family(tether: Tether, chaos: Chaos) -> None:
    tags = {"models": [{"name": "other:1b"}, {"name": "scripted:big"}]}
    chaos.pages["/api/tags"] = ("application/json", json.dumps(tags))
    chaos.fault("status", code=404, error="model 'scripted' not found")
    chaos.script(("done", "ok"))
    tether.env["TETHER_OLLAMA_FALLBACK"] = "1"
    out = tether.run("say ok", "--max-steps", "2")
    assert out["status"] == "COMPLETED", out
    assert out["model"] == "e2e/scripted:big"
    assert chaos.requests[-1]["model"] == "scripted:big"
    assert "using `scripted:big`" in out["stderr"]
