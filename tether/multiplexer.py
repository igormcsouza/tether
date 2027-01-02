"""Virtual CLI Multiplexer (`act(cmd, stdin)`) with 9B quirk normalization and JIT --help."""

from __future__ import annotations

import ast
import re
import shlex
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from tether.decorator import ToolSpec, build_tool_spec
from tether.sandbox import SandboxViolationError

_SYNTAX_ERROR_MARKERS = (
    "\nUsage:",
    "expects an integer",
    "invalid line range",
    "URL must start with",
)


@dataclass(slots=True)
class DispatchResult:
    output: str
    is_done: bool = False
    is_waiting_input: bool = False
    final_result: str | None = None
    is_error: bool = False
    error_kind: str | None = None


def _classify_tool_error(output: str) -> str:
    """Classify a tool Error: response as syntax_error (JIT --help / bad args) vs runtime_error."""
    if any(marker in output for marker in _SYNTAX_ERROR_MARKERS):
        return "syntax_error"
    return "runtime_error"


def _strip_fences(s: str) -> str:
    """Strip wrapping markdown code fences or inline backticks."""
    if s.startswith("```") and s.endswith("```"):
        lines = s.splitlines()
        if len(lines) >= 2:
            s = "\n".join(lines[1:-1]).strip()
    if len(s) >= 2 and s.startswith("`") and s.endswith("`") and "`" not in s[1:-1]:
        s = s[1:-1].strip()
    return s


def _strip_prompt(s: str) -> str:
    """Strip a leading shell prompt marker (`$ ` or `> `)."""
    return s[2:].strip() if s.startswith(("$ ", "> ")) else s


def _strip_tether_prefix(s: str) -> str:
    """Strip a redundant leading `tether ` (the model typed `tether web search ...`)."""
    return s[len("tether ") :].strip() if s.startswith("tether ") else s


_SED_QUOTED_PATH_RE = re.compile(r"sed -n (['\"])([0-9]+(?:,[0-9]+)?p) ([\w./][\w./-]*)\1")


def _sed_path_in_quotes(s: str) -> str:
    """Move the path out of the quotes of `sed -n 'a,bp file'`; any other command is unchanged."""
    m = _SED_QUOTED_PATH_RE.fullmatch(s)
    if m is None:
        return s
    return f"sed -n '{m[2]}' {m[3]}"


NORMALIZERS: list[Callable[[str], str]] = [
    _strip_fences,
    _strip_prompt,
    _strip_tether_prefix,
    _sed_path_in_quotes,
]


def register_normalizer(fn: Callable[[str], str]) -> Callable[[str], str]:
    """Append a command-quirk normalizer (`str -> str`) that runs after the built-in ones.

    Use it to teach Tether a model's habit once for every model, e.g. stripping a vendor
    prefix. It must be deterministic and return its input unchanged when it does not apply.
    """
    NORMALIZERS.append(fn)
    return fn


def normalize_cmd(raw_cmd: str) -> str:
    """Normalize common small-model CLI syntax quirks deterministically."""
    s = raw_cmd.strip()
    for fn in NORMALIZERS:
        s = fn(s)
    return s


_QUOTED = r"""'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*\""""
_FLAG_RE = re.compile(rf"--(\w+)\s+({_QUOTED}|\S+)", re.DOTALL)
_EDIT_CONTENT_RE = re.compile(  # the same flags with the verb typed first (#428)
    rf"edit\s+(write|create|append)\s+({_QUOTED}|(?!--)\S+)"
    rf"\s+--(?:content|text)\s+({_QUOTED}|\S+)"
)


def _edit_flags(s: str) -> str:
    """`edit --file 'p' --content 'c'` (native call as flags) -> `edit write p` + heredoc.

    Also `edit write|create|append p --content 'c'` (`--text`), which would otherwise write the
    flag itself into the file.
    """
    if m := _EDIT_CONTENT_RE.fullmatch(s):
        verb = "write" if m[1] == "create" else m[1]
        return f"edit {verb} {m[2]}\n<<'TETHER_EOF'\n{_unquote(m[3])}\nTETHER_EOF"
    if not s.startswith("edit --"):
        return s
    flags = {k: _unquote(v) for k, v in _FLAG_RE.findall(s)}
    path = flags.get("file") or flags.get("path")
    content = flags.get("content") or flags.get("text")
    action = (flags.get("action") or flags.get("mode") or flags.get("method") or "").lower()
    known = {"file", "path", "content", "text", "action", "mode", "method"}
    if not path or action not in ("", "write", "create", "view", "read") or set(flags) - known:
        return s  # e.g. --line_start: edit.py's own verb inference handles it
    if content is not None and action in ("", "write", "create"):
        return f"edit write {shlex.quote(path)}\n<<'TETHER_EOF'\n{content}\nTETHER_EOF"
    return f"edit view {shlex.quote(path)}"


def _unquote(token: str) -> str:
    if token[:1] in "'\"":
        try:
            return str(ast.literal_eval(token))
        except (ValueError, SyntaxError):  # e.g. a stray `\x`: keep the text as typed
            return token[1:-1]
    return token


NORMALIZERS.append(_edit_flags)

# `echo "done"` alone is the model calling `done` through the shell (AD-58): qwen3.5:9b typed it
# 5 times in one session after its check passed, through every echo nudge, until out of steps
_ECHO_DONE_RE = re.compile(r"""(?:bash\s+)?echo\s+(["']?)done[.!]?\1""", re.IGNORECASE)


def _echo_done(s: str) -> str:
    return "done" if _ECHO_DONE_RE.fullmatch(s) else s


NORMALIZERS.append(_echo_done)

_DONE_STDIN_RE = re.compile(rf"done(\s+--ask)?\s+--stdin\s+({_QUOTED}|\S+)\s*", re.DOTALL)


def _done_stdin_flag(s: str) -> str:
    """`done --stdin 'answer'` -> `done` + heredoc: the answer must not begin with `--stdin`."""
    m = _DONE_STDIN_RE.fullmatch(s)
    if not m:
        return s
    return f"done{m.group(1) or ''}\n<<'TETHER_EOF'\n{_unquote(m.group(2))}\nTETHER_EOF"


NORMALIZERS.append(_done_stdin_flag)

_SHELL_WRAP_RE = re.compile(
    r"(?:(?:/bin/)?(?:ba)?sh\s+)?-[a-z]*c\s+(?:(?P<q>['\"])(?P<body>.*)(?P=q)|(?P<raw>\S.*))",
    re.DOTALL,
)
_DQ_ESCAPES = re.compile(r'\\(["$`\\])')


def _unwrap_shell(s: str) -> str:
    """`bash -lc 'ls'` / `sh -c "ls"` -> `bash ls` (models trained on shell tools wrap commands)."""
    m = _SHELL_WRAP_RE.fullmatch(s)
    if not m:
        return s
    body = m.group("raw") or m.group("body")
    if m.group("q") == '"':
        body = _DQ_ESCAPES.sub(r"\1", body)
    return f"bash {body}"


NORMALIZERS.append(_unwrap_shell)


_SHELL_BUILTINS = frozenset(
    "cd echo export set unset source test type read printf pwd exit true false alias wait".split()
    # keywords and builtins with no PATH entry: `for f in *.py; do ...` was `unknown command`
    + "for while until if case select function time eval exec trap declare local let [ [[ {".split()
)


def _looks_like_shell(word: str) -> bool:
    """True for a program on PATH, a shell builtin, a path or `VAR=value`; typos stay unknown."""
    return bool(shutil.which(word)) or word in _SHELL_BUILTINS or "/" in word or "=" in word


_APPLY_PATCH_RE = re.compile(
    r"(?:^|\n)\s*(?:bash\s+)?apply_patch\b[^\n]*\n(?P<patch>\s*\*\*\* Begin Patch.*)", re.DOTALL
)
_ACT_CALL_RE = re.compile(
    r"""(?:bash\s+)?act\(\s*(?:cmd\s*=\s*)?(["'])(?P<cmd>.*?)\1\s*"""
    r"""(?:,\s*stdin\s*=\s*(["'])(?P<stdin>.*)\3\s*)?\)""",
    re.DOTALL,
)
_HEREDOC_RE = re.compile(r"[ \t]*<<-?[ \t]*(['\"]?)(\w+)\1[ \t]*\n(.*?)\n?\2[ \t]*$", re.DOTALL)


# `edit ..., stdin="..."` or `done, stdin="..."` typed inside cmd (#317); a real stdin argument
# still wins. Never bash: `python -c "f(x, stdin=1)"` is legitimate.
# The command may be quoted as an act() argument: `"done", stdin="..."` (qwen3.5:9b, no tools)
_STDIN_TAIL_RE = re.compile(
    rf"""(?P<q>["']?)(?P<c>(?:edit|done)\b.*?)(?P=q)\s*,\s*stdin\s*=\s*(?P<s>{_QUOTED})\s*""",
    re.DOTALL,
)


def split_heredoc(cmd: str) -> tuple[str, str | None]:
    """Split a trailing shell heredoc off `cmd` into stdin (models write `edit ... <<'EOF'`)."""
    m = _HEREDOC_RE.search(cmd)
    return (cmd[: m.start()].strip(), m.group(3)) if m else (cmd, None)


def unescape_literal_newlines(stdin: str | None) -> str | None:
    """Unescape literal `\\n`/`\\t` when a small model sent a whole payload on one line."""
    if stdin and "\n" not in stdin and "\\n" in stdin:
        return stdin.replace("\\n", "\n").replace("\\t", "\t")
    return stdin


def _as_edit(tokens: list[str], stdin: str | None) -> tuple[list[str], str | None] | None:
    """A plain shell file read/write as `edit`, for a session with `edit` and no `bash`.

    `cat p` -> `edit view p`; `echo t > p`, `printf t > p`, `cat > p` + heredoc -> `edit write p`
    (`>>`: `edit append p`).
    qwen3.5:9b spent 10 of 13 steps on `echo ok > hello.txt` and friends with only `edit` on.
    """
    if tokens[:1] == ["bash"]:
        tokens = tokens[1:]
    if len(tokens) == 2 and tokens[0] == "cat":
        return ["edit", "view", tokens[1]], stdin
    if len(tokens) < 3 or tokens[-2] not in (">", ">>"):
        return None
    verb, words, path = tokens[0], tokens[1:-2], tokens[-1]
    sub = "write" if tokens[-2] == ">" else "append"
    if verb == "cat" and not words and stdin is not None:
        return ["edit", sub, path], stdin
    if verb == "echo" and stdin is None:
        # `echo -e 'a\nb' > p` wrote a literal `-e a\nb` (gap hunt, web task); -n: no newline
        flags = ""
        while words and re.fullmatch(r"-[neE]+", words[0]):
            flags += words.pop(0)
        text = " ".join(words)
        if "e" in flags:
            text = text.replace("\\n", "\n").replace("\\t", "\t")
        return ["edit", sub, path], text + ("" if "n" in flags else "\n")
    if verb == "printf" and len(words) == 1 and stdin is None:
        return ["edit", sub, path], words[0].replace("\\n", "\n").replace("\\t", "\t")
    return None


def split_cli(cmd: str) -> list[str]:
    """Split a CLI command string using POSIX shlex with graceful fallback on unclosed quotes."""
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return [tok.strip("\"'") for tok in cmd.split() if tok.strip("\"'")]


class Multiplexer:
    """Routes `act(cmd, stdin)` invocations across registered tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, item: ToolSpec | Callable[..., Any]) -> ToolSpec:
        if isinstance(item, ToolSpec):
            spec = item
        elif hasattr(item, "__tether_tool__"):
            spec = item.__tether_tool__
        else:
            spec = build_tool_spec(item)
        self._tools[spec.name] = spec
        return spec

    def get_tool(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools.keys())

    def toolbox_index(self) -> str:
        """Render the ultra-compact 1-line-per-tool directory for the system prompt."""
        lines = [spec.index_line() for spec in self._tools.values()]
        return "\n".join(lines)

    async def execute(self, cmd: str, stdin: str | None = None) -> DispatchResult:
        """Execute a virtual CLI command and return a DispatchResult."""
        clean_cmd = normalize_cmd(cmd)
        if not clean_cmd:
            avail = ", ".join(self._tools.keys())
            return DispatchResult(
                output=f"Error: empty command. Available tools: {avail}. Run `<tool> --help`.",
                is_error=True,
                error_kind="syntax_error",
            )

        if tail := _STDIN_TAIL_RE.fullmatch(clean_cmd):  # models type stdin into cmd (#317)
            clean_cmd = tail["c"].strip()
            stdin = _unquote(tail["s"]) if stdin is None else stdin
        call = _ACT_CALL_RE.fullmatch(clean_cmd)
        if call:  # the model typed the act() call as text (#169)
            clean_cmd = call["cmd"].strip()
            stdin = call["stdin"] if stdin is None else stdin

        patch = _APPLY_PATCH_RE.search(f"{clean_cmd}\n{stdin or ''}")
        if patch and "edit" in self._tools:  # patch text may sit in cmd, or in stdin of `bash`
            clean_cmd, stdin = "apply_patch", patch.group("patch")
        if stdin is None and not clean_cmd.startswith("bash"):
            clean_cmd, stdin = split_heredoc(clean_cmd)
        tokens = split_cli(clean_cmd)
        if not tokens:
            return DispatchResult(
                output="Error: empty command.",
                is_error=True,
                error_kind="syntax_error",
            )

        name = tokens[0]
        args = tokens[1:]
        tool, colon, verb = name.partition(":")
        if colon and tool in self._tools and re.fullmatch(r"[a-z][a-z_-]*", verb):
            # `web:search q` / `web:fetch u` (qwen3.5:9b, 5 steps in one web task)
            name, args = tool, [verb, *args]
            clean_cmd = shlex.join([name, *args])

        if name in ("help", "--help", "-h"):
            if args and args[0] in self._tools:
                return DispatchResult(output=self._tools[args[0]].help_text())
            return DispatchResult(
                output=f"Available commands:\n{self.toolbox_index()}\nRun `<cmd> --help` for usage."
            )

        if name == "apply_patch" and "edit" in self._tools:  # Codex-family models' native verb
            clean_cmd, name = f"edit {clean_cmd}", "edit"
            args = tokens
        spec = self._tools.get(name)
        if spec is None and "bash" in self._tools:
            from tether.tools import ALL_BUILTIN_TOOLS  # lazy: tools import this module

            if name not in ALL_BUILTIN_TOOLS and _looks_like_shell(name):
                # A bare shell command (`ls -la`): the sandboxed bash tool runs it, no retry step.
                name, spec = "bash", self._tools["bash"]
                clean_cmd = f"bash {clean_cmd}"
        if spec is None and "edit" in self._tools and "bash" not in self._tools:
            if as_edit := _as_edit(tokens, stdin):
                tokens, stdin = as_edit
                clean_cmd, name, args = shlex.join(tokens), "edit", tokens[1:]
                spec = self._tools["edit"]
        if spec is None:
            avail = ", ".join(self._tools.keys())
            hint = f" For shell commands use `bash {clean_cmd}`." if "bash" in self._tools else ""
            if "edit" in self._tools and "bash" not in self._tools:
                hint = " Files: `edit view <path>`, `edit write <path>` with the text in stdin."
            from tether.tools import ALL_BUILTIN_TOOLS  # lazy: tools import this module

            head = (
                f"`{name}` is disabled"
                if name in ALL_BUILTIN_TOOLS
                else f"unknown command `{name}`"
            )
            enable = "Enable more: --tools bash,edit (CLI), tools=[...] (SDK), `tools:` (skill)."
            if name not in ALL_BUILTIN_TOOLS and _looks_like_shell(name):
                # gap hunt (web task): told how the caller enables bash, qwen3.5:9b typed `curl`,
                # `grep`, `python3` and `echo` 8 times; it cannot enable a tool, so say so
                head = f"`{name}` is a shell command and this session has no shell"
                enable = "Use only the enabled tools."
                if "web" in self._tools and name in ("curl", "wget"):
                    hint = " To read a URL: `web fetch <url>` (JSON: `web fetch <url>#/key/path`)."
            return DispatchResult(
                output=f"Error: {head}. Enabled tools: {avail}. {enable}{hint}",
                is_error=True,
                error_kind="unknown_cmd",
            )

        if name == "bash":
            # shlex already stripped quotes; hand the shell the original text (#37).
            # `bash backup.sh` / `bash -x s.sh`: the script is the shell's argument, so keep `bash`
            # in front of it (the bare script had no exec bit: 127 / Permission denied).
            words = clean_cmd.split()
            script = (
                len(words) > 1
                and words[1] not in ("-h", "--help")
                and (words[1].endswith((".sh", ".bash")) or words[1].startswith("-"))
            )
            args = [clean_cmd] if script else clean_cmd.split(None, 1)[1:]

        if (
            name == "edit"
            and args[:1] in (["write"], ["append"])
            and len(args) > 2
            and stdin is None
        ):
            # `edit write f ok`: the words after the path are the content, spacing as typed.
            parts = clean_cmd.split(None, 3)
            if len(parts) == 4 and _unquote(parts[2]) == args[1]:
                text = parts[3]
                stdin = _unquote(text) if len(args) == 3 and text[:1] in "'\"" else text
                stdin, args = str(unescape_literal_newlines(stdin)) + "\n", args[:2]

        if name == "done" or (name == "edit" and args[:1] in (["write"], ["replace"])):
            stdin = unescape_literal_newlines(stdin)

        try:
            out = await spec.invoke(args, stdin=stdin)
        except SandboxViolationError as exc:
            return DispatchResult(output=str(exc), is_error=True, error_kind="sandbox_violation")
        except Exception as exc:
            # Honest failure: one line with first line of exception, plus hint to run --help
            first_line = (str(exc).splitlines() or ["unknown error"])[0][:200]
            return DispatchResult(
                output=f"Error: {name} failed: {first_line}\nInstead: run `{name} --help`",
                is_error=True,
                error_kind="runtime_error",
            )

        if name == "done" and not out.startswith("Error:") and not out.startswith("Usage:"):
            if "--ask" in args:
                return DispatchResult(output=out, is_waiting_input=True, final_result=out)
            return DispatchResult(output=out, is_done=True, final_result=out)

        is_err = out.startswith("Error:")
        return DispatchResult(
            output=out,
            is_error=is_err,
            error_kind=_classify_tool_error(out) if is_err else None,
        )
