"""MCP server over stdio (`tether mcp`), built on the optional official `mcp` SDK.

Install with `pip install 'tether-sdk[mcp]'`. Core Tether never imports this module.
Results are the same JSON as `--json`.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server import lowlevel
from mcp.server.stdio import stdio_server

from tether import __version__, api
from tether.harness import Harness
from tether.sandbox import (
    SandboxPolicy,
    SandboxUnavailableError,
    parse_allow_outside,
    parse_limits,
    parse_web_allow,
)
from tether.store import SQLiteStore
from tether.worktree import WorktreeError

_ID = {"type": "string", "description": "Session id (ses_...)"}


def _tool(name: str, desc: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "name": name,
        "description": desc,
        "input_schema": {"type": "object", "properties": props, "required": required},
    }


TOOLS: list[dict[str, Any]] = [
    _tool(
        "tether_run",
        "Delegate a goal to a cheap/local model. wait=false returns the id at once.",
        {
            "goal": {"type": "string"},
            "model": {"type": "string", "description": "e.g. ollama/qwen3.5:9b"},
            "skill": {"type": "string"},
            "tools": {"type": "string", "description": "comma list, e.g. web,bash"},
            "verify": {"type": "array", "items": {"type": "string"}},
            "max_steps": {"type": "integer"},
            "max_tokens": {"type": "integer"},
            "context_tokens": {"type": "integer"},
            "fold_after": {"type": "integer"},
            "sandbox": {"type": "string", "enum": ["workspace-write", "read-only"]},
            "no_network": {"type": "boolean"},
            "web_allow": {
                "type": "string",
                "description": "comma list of domains the web tool may reach, e.g. python.org",
            },
            "allow": {
                "type": "array",
                "items": {"type": "string"},
                "description": "command prefixes run outside the jail",
            },
            "allow_unsandboxed": {
                "type": "boolean",
                "description": "run write sessions without bwrap",
            },
            "limits": {
                "type": "object",
                "additionalProperties": {"type": "integer", "minimum": 1},
                "description": 'opt-in rlimits for bash, e.g. {"cpu": 60, "mem": 2048}; '
                "keys cpu (s), mem (MB), procs, fsize (MB); Linux only",
            },
            "output_schema": {"type": "object", "description": "JSON Schema for the deliverable"},
            "params": {
                "type": "object",
                "description": 'Model request params, e.g. {"temperature": 0, "think": false}',
            },
            "monitor": {
                "type": "string",
                "description": "opt-in model judging repetition: continue, note or escalate",
            },
            "worktree": {"type": "boolean", "description": "run in a git worktree; commit at stop"},
            "worktree_from": {"type": "string", "description": "base ref for the worktree"},
            "workspace": {
                "type": "string",
                "description": "absolute dir in the server workspace; default: server workspace",
            },
            "wait": {"type": "boolean", "description": "default true"},
        },
        ["goal"],
    ),
    _tool("tether_status", "Session status, steps, tokens, failure kind.", {"id": _ID}, ["id"]),
    _tool(
        "tether_wait",
        "Block until sessions finish or need input; returns compact digests.",
        {"ids": {"type": "array", "items": {"type": "string"}}, "timeout": {"type": "number"}},
        ["ids"],
    ),
    _tool(
        "tether_read",
        "Read a session: full result (default), digest, or steps.",
        {"id": _ID, "mode": {"type": "string", "enum": ["full", "digest", "steps"]}},
        ["id"],
    ),
    _tool(
        "tether_send",
        "Answer a WAITING_INPUT session or give a follow-up. wait=true runs inline. "
        "`approve` grants a pending [APPROVAL NEEDED].",
        {"id": _ID, "message": {"type": "string"}, "wait": {"type": "boolean"}},
        ["id", "message"],
    ),
    _tool("tether_list", "Recent sessions.", {"limit": {"type": "integer"}}, []),
    _tool(
        "tether_stats",
        "Per-model pass rate, tokens, friction.",
        {"model": {"type": "string"}, "skill": {"type": "string"}},
        [],
    ),
    _tool(
        "tether_query",
        "BM25 snippets from a session's deliverable and observations.",
        {"id": _ID, "query": {"type": "string"}, "top": {"type": "integer"}},
        ["id", "query"],
    ),
]


class ToolError(Exception):
    pass


class TetherMCP:
    def __init__(
        self, db_path: str | Path | None, workspace: Path, permit_widen: bool = False
    ) -> None:
        self.db_path = db_path
        self.workspace = workspace.resolve()
        self.permit_widen = permit_widen
        self.store = SQLiteStore(db_path=db_path)

    def _session(self, sid: str) -> Any:
        rec = self.store.get_session(sid)
        if rec is None:
            raise ToolError(f"session `{sid}` not found")
        return rec

    def _resolve_workspace(self, raw: Any) -> Path:
        if raw is None or raw == "":
            return self.workspace
        if not isinstance(raw, str):
            raise ToolError(
                "workspace must be a string path (an existing absolute directory); "
                "pass an absolute path or omit `workspace`."
            )
        p = Path(raw)
        if not p.is_absolute() or not p.is_dir():
            raise ToolError(
                f"workspace `{raw}` must be an existing absolute directory; "
                "pass an absolute path or omit `workspace`."
            )
        p = p.resolve()
        if not p.is_relative_to(self.workspace):
            raise ToolError(
                f"workspace `{raw}` is outside the server workspace `{self.workspace}`; "
                "use a path inside it or omit `workspace`."
            )
        return p

    async def call(self, name: str, a: dict[str, Any]) -> Any:
        if name == "tether_run":
            return await self._run(a)
        if name == "tether_status":
            return api.session_dict(self._session(a["id"]), include_result=False)
        if name == "tether_wait":
            return await self._wait(a["ids"], float(a.get("timeout") or 120.0))
        if name == "tether_read":
            rec = self._session(a["id"])
            mode = a.get("mode") or "full"
            if mode == "steps":
                return api.events(self.store, rec.id)
            if mode == "digest":
                return api.digest_dict(self.store, rec)
            return api.session_dict(rec)
        if name == "tether_send":
            harness = Harness(db_path=self.db_path)
            try:
                rec = await harness.send(a["id"], a["message"], headless=not a.get("wait"))
            except ValueError as exc:
                raise ToolError(str(exc)) from exc
            return api.session_dict(rec)
        if name == "tether_list":
            recs = self.store.list_sessions(limit=int(a.get("limit") or 20))
            return [api.session_dict(r, include_result=False) for r in recs]
        if name == "tether_stats":
            return api.stats_dict(self.store, model=a.get("model"), skill=a.get("skill"), limit=100)
        if name == "tether_query":
            hits = self.store.search_chunks(
                a["query"], session_ids=[a["id"]], top_k=int(a.get("top") or 3)
            )
            return [
                {"source": f"{h.source_type}:{h.source_id}#{h.chunk_index}", "text": h.content}
                for h in hits
            ]
        raise ToolError(f"unknown tool `{name}`")

    async def _run(self, a: dict[str, Any]) -> Any:
        # Sandbox is rooted at the server's workspace or a narrower dir inside it (`workspace`).
        root = self._resolve_workspace(a.get("workspace"))
        if (a.get("allow") or a.get("allow_unsandboxed")) and not self.permit_widen:
            raise ToolError(
                "`allow` and `allow_unsandboxed` widen the sandbox; this server refuses them. "
                "Start it with `tether mcp --permit-widen` to allow them, "
                "or remove them from the call."
            )
        try:
            sandbox = SandboxPolicy(
                profile=a.get("sandbox") or "workspace-write",
                workspace_root=root,
                network=not a.get("no_network"),
                web_allow=parse_web_allow(a.get("web_allow")),
                allow_unsandboxed=bool(a.get("allow_unsandboxed")),
                allow_outside=parse_allow_outside(a.get("allow")),
                limits=parse_limits(a.get("limits")),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        try:
            harness = Harness(
                model=a.get("model"),
                skill=a.get("skill"),
                tools=a.get("tools"),
                verify=a.get("verify"),
                sandbox=sandbox,
                db_path=self.db_path,
                max_steps=None if a.get("max_steps") is None else int(a["max_steps"]),
                max_tokens=a.get("max_tokens"),
                output_schema=a.get("output_schema"),
                params=a.get("params"),
                monitor=a.get("monitor"),
                max_context_tokens=a.get("context_tokens"),
                fold_observations_after=a.get("fold_after"),
                worktree=bool(a.get("worktree")),
                worktree_from=a.get("worktree_from"),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        try:
            if a.get("wait", True):
                return api.session_dict(await harness.run(a["goal"]))
            return {"v": api.SCHEMA_VERSION, "id": harness.spawn(a["goal"])}
        except (WorktreeError, SandboxUnavailableError) as exc:
            raise ToolError(str(exc)) from exc

    async def _wait(self, ids: list[str], timeout: float) -> Any:
        done = ("COMPLETED", "FAILED", "WAITING_INPUT")
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            recs = [self._session(i) for i in ids]
            if any(r.status == "WAITING_INPUT" for r in recs) or all(
                r.status in done for r in recs
            ):
                break
            if loop.time() >= end:
                break
            await asyncio.sleep(0.2)
        return [api.digest_dict(self.store, r) for r in recs]


def build_server(
    db_path: str | Path | None, workspace: Path, permit_widen: bool = False
) -> lowlevel.Server:
    impl = TetherMCP(db_path, workspace, permit_widen)

    async def list_tools(ctx: Any, params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[types.Tool(**t) for t in TOOLS])

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        try:
            data = await impl.call(params.name, params.arguments or {})
            text, err = json.dumps(data), False
        except ToolError as exc:
            text, err = str(exc), True
        except Exception as exc:  # provider/IO failure must not kill the server
            text, err = f"{type(exc).__name__}: {exc}", True
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=text)], is_error=err
        )

    return lowlevel.Server(
        "tether", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool
    )


async def serve(
    db_path: str | Path | None = None, workspace: Path | None = None, permit_widen: bool = False
) -> None:
    server = build_server(db_path, workspace or Path.cwd(), permit_widen)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
