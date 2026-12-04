"""Opt-in monitor (#412): a second model judges one detector firing and returns a verdict.

Off unless the caller names a model (`Harness(monitor=)`, `tether run --monitor`). It runs only when
a deterministic detector fires, never for a normal step, and it can only add one note or hand the
session back; the agent's prefix, tools, budgets and gates are never changed by it.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from tether.providers.base import ModelProvider, answer_only_kwargs

MONITOR_NOTE_CHARS = 200
MONITOR_DIGEST_CHARS = 6000
MONITOR_MAX_CALLS = 6  # per session: a runaway detector cannot make the monitor the main model
MONITOR_TIMEOUT_S = (
    90  # per call: a thinking monitor takes 1-60 s; retries must not stall the agent
)
MONITOR_MAX_TIMEOUTS = 2  # per session: after this many deadlines the monitor stops being asked
VERDICTS = ("continue", "note", "escalate")
MONITOR_SYSTEM = (
    "You watch an AI agent working on a goal. A deterministic detector just fired: the agent "
    "repeated a command, read one file many times, or changed no file for many steps. Decide one "
    "verdict. continue: the repetition is expected (polling a job, reading many files for a "
    "plan). note: one short line telling the agent what to do next, at most 200 characters. "
    "escalate: it cannot finish without a human (missing access, impossible or ambiguous goal). "
    'Reply only with JSON: {"verdict": "continue|note|escalate", "note": "..."}'
)


@dataclass
class Verdict:
    verdict: str
    note: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    timed_out: bool = False


def build_digest(
    goal: str, fact: str, commands: list[str], last_output: str, changed: list[str]
) -> str:
    """The short view the monitor judges: the detector's fact first, then goal, recent commands,
    files changed and the tail of the last output, at most MONITOR_DIGEST_CHARS."""
    heads = [((c.strip().splitlines() or [""])[0])[:80] for c in commands[-8:]]
    lines = [
        f"Detector: {fact}",
        f"Goal: {goal[:1500]}",
        "Recent commands:",
        *(f"- {h}" for h in heads),
        f"Files changed: {', '.join(changed) if changed else 'none'}",
        "Last output (tail):",
        last_output[-1500:],
    ]
    return "\n".join(lines)[:MONITOR_DIGEST_CHARS]


def parse_verdict(text: str) -> tuple[str, str]:
    """(verdict, note) from the first JSON object in `text`; anything unusable is `continue`."""
    decoder = json.JSONDecoder()
    obj: Any = None
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, i)
        except ValueError:
            continue
        break
    if not isinstance(obj, dict):
        return "continue", ""
    verdict = str(obj.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        return "continue", ""
    lines = str(obj.get("note") or "").strip().splitlines()
    note = lines[0].strip()[:MONITOR_NOTE_CHARS] if lines else ""
    if verdict == "note" and not note:
        return "continue", ""
    if verdict == "escalate" and not note:
        note = "the monitor asked for help"
    return verdict, note


async def judge(
    provider: ModelProvider, digest: str, timeout: float = MONITOR_TIMEOUT_S
) -> Verdict:
    """One answer-only call. Fail open: a provider error or a missed deadline is `continue`, never a
    crash or a stall of the agent."""
    try:
        resp = await asyncio.wait_for(
            provider.generate(
                [
                    {"role": "system", "content": MONITOR_SYSTEM},
                    {"role": "user", "content": digest},
                ],
                [],
                **answer_only_kwargs(provider),
            ),
            timeout,
        )
    except TimeoutError:
        return Verdict("continue", timed_out=True)
    except Exception:
        return Verdict("continue")
    text = resp.content or ""
    if not text.strip() and resp.action is not None:
        text = resp.action.stdin or resp.action.cmd
    verdict, note = parse_verdict(text)
    return Verdict(verdict, note, resp.prompt_tokens, resp.completion_tokens)
