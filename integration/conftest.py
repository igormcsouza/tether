"""integration fixtures: the real CLI, real processes, the scripted proxy in place of the model.

No model and no ollama here: every scenario scripts the replies (`chaos.script`, `chaos.route`,
`chaos.fault`). Runs in CI on every push (`uv run pytest integration -q`).
"""

from __future__ import annotations

from integration.kit import chaos, tether  # noqa: F401  (pytest picks these up as fixtures)
