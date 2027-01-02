"""Unit tests for tether/multiplexer.py (act command normalization, routing, and error handling)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tether import Harness, SandboxPolicy, tool
from tether.multiplexer import Multiplexer, normalize_cmd, split_cli
from tether.tools.bash import make_bash_tool


async def test_multiplexer_normalization_and_dispatch() -> None:
    """Verify command normalization, help routing, unknown commands, and exception handling."""
    assert normalize_cmd("```bash\nweb search ai\n```") == "web search ai"
    assert normalize_cmd("`web search ai`") == "web search ai"
    assert normalize_cmd("$ web search ai") == "web search ai"
    assert normalize_cmd("> web search ai") == "web search ai"
    assert normalize_cmd("tether web search ai") == "web search ai"
    assert split_cli('web search "unclosed quote') == ["web", "search", "unclosed", "quote"]

    mux = Multiplexer()
    mux.register(lambda a: a)

    @tool(name="sample-cmd", description="Sample command")
    def sample_cmd(arg: str) -> str:
        return arg

    mux.register(sample_cmd)

    assert (await mux.execute("   ")).is_error
    assert (await mux.execute('""')).is_error
    res_quote_only = await mux.execute('"')
    assert res_quote_only.is_error and "empty command" in res_quote_only.output

    assert "Available commands:" in (await mux.execute("help")).output
    assert "Usage:" in (await mux.execute("help sample-cmd")).output
    assert (await mux.execute("unknown-cmd")).is_error

    @tool(name="boom")
    def boom() -> str:
        raise RuntimeError("kaboom")

    mux.register(boom)
    assert "Error: boom failed: kaboom" in (await mux.execute("boom")).output


async def test_literal_newline_stdin_normalized(tmp_path: Path) -> None:
    """Escaped one-line stdin is unescaped for edit write/replace and done only."""
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["edit", "bash"], sandbox=sandbox)
    mux = harness.build_multiplexer("ses_nl", ["edit", "bash"], sandbox, "ollama/qwen3.5:9b")

    await mux.execute("edit write a.txt", stdin="l1\\nl2\\tx")
    assert (tmp_path / "a.txt").read_text() == "l1\nl2\tx"

    await mux.execute("edit replace a.txt --lines 1:1", stdin="r1\\nr2")
    assert (tmp_path / "a.txt").read_text().startswith("r1\nr2\n")

    done = await mux.execute("done", stdin="# T\\n\\nbody")
    assert done.final_result == "# T\n\nbody"

    # real newlines untouched, even if a literal \n also appears
    await mux.execute("edit write b.txt", stdin="a\\nb\nc")
    assert (tmp_path / "b.txt").read_text() == "a\\nb\nc"

    # legit single line without \n untouched
    await mux.execute("edit write c.txt", stdin="C:\\temp")
    assert (tmp_path / "c.txt").read_text() == "C:\\temp"

    # bash stdin untouched
    out = await mux.execute("bash cat", stdin="x\\ny")
    assert "x\\ny" in out.output


async def test_bash_preserves_quotes_and_shell_syntax(tmp_path: Path) -> None:
    """bash receives the raw command text, so quotes, pipes and && survive (#37)."""
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["bash"], sandbox=sandbox)
    mux = harness.build_multiplexer("ses_q", ["bash"], sandbox, "ollama/qwen3.5:9b")
    (tmp_path / "f").write_text("a b\n")
    (tmp_path / "app.py").write_text("def f():\n    return list(x)\n    return 1\n")

    await mux.execute("bash sed -i 's/a b/c d/' f")
    assert (tmp_path / "f").read_text() == "c d\n"

    out = await mux.execute('bash grep -n "return list(" app.py')
    assert "2:    return list(x)" in out.output and "return 1" not in out.output

    assert "2" in (await mux.execute('bash python3 -c "print(1+1)"')).output
    assert "2" in (await mux.execute("bash echo a b | wc -w")).output
    assert "x" in (await mux.execute("bash true && echo x")).output
    assert "hi there" in (await mux.execute("bash echo hi there")).output
    assert "IN" in (await mux.execute("bash tr a-z A-Z", stdin="in")).output
    assert "Usage: bash" in (await mux.execute("bash --help")).output
    assert "Usage: bash" in (await mux.execute("bash -h")).output
    assert "missing" in (await mux.execute("bash")).output


async def test_disabled_builtin_vs_unknown_command() -> None:
    mux = Multiplexer()

    @tool(name="ping")
    def ping() -> str:
        return "pong"

    mux.register(ping)
    disabled = await mux.execute("mem recall obs_3")
    assert disabled.is_error and disabled.error_kind == "unknown_cmd"
    assert disabled.output.startswith("Error: `mem` is disabled.")
    assert "Enabled tools: ping." in disabled.output and "--tools" in disabled.output
    assert "tools=[...]" in disabled.output and "`tools:`" in disabled.output
    unknown = await mux.execute("frobnicate now")
    assert unknown.output.startswith("Error: unknown command `frobnicate`.")
    assert "Enabled tools: ping." in unknown.output and "disabled" not in unknown.output
    assert (await mux.execute("ping")).output == "pong"


async def test_heredoc_in_cmd_becomes_stdin(tmp_path: Path) -> None:
    """`edit write f <<'EOF'` works like stdin; bash keeps its own heredoc."""
    from tether.multiplexer import split_heredoc

    assert split_heredoc("edit write f <<'EOF'\nhi\nEOF") == ("edit write f", "hi")
    assert split_heredoc("done") == ("done", None)
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["edit", "bash"], sandbox=sandbox)
    mux = harness.build_multiplexer("ses_hd", ["edit", "bash"], sandbox, "ollama/qwen3.5:9b")
    out = await mux.execute("edit write f.txt <<'EOF'\nhello\nEOF")
    assert not out.is_error and (tmp_path / "f.txt").read_text().strip() == "hello"
    out = await mux.execute("bash cat <<'EOF'\nkeep\nEOF")
    assert "keep" in out.output


@pytest.mark.parametrize(
    ("cmd", "want"),
    [
        ("edit write hello.txt ok", "ok\n"),
        ("edit write a.py print('x  y')", "print('x  y')\n"),
        ("edit write n.md 'two words'", "two words\n"),
        ("edit write m.md line1\\nline2", "line1\nline2\n"),
    ],
)
async def test_edit_write_inline_content_is_stdin(tmp_path: Path, cmd: str, want: str) -> None:
    """`edit write <path> <text>` with no stdin writes the text as typed (spacing kept)."""
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["edit"], sandbox=sandbox)
    mux = harness.build_multiplexer("ses_iw", ["edit"], sandbox, "ollama/qwen3.5:9b")
    out = await mux.execute(cmd)
    assert not out.is_error, out.output
    path = cmd.split()[2]
    assert (tmp_path / path).read_text() == want
    # stdin still wins over trailing words, and a bare write still asks for stdin
    await mux.execute("edit write s.txt ignored", stdin="real")
    assert (tmp_path / "s.txt").read_text() == "real"
    assert (await mux.execute("edit write e.txt")).output.startswith("Error: `edit write` requires")


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("bash -lc 'ls -R | head'", "bash ls -R | head"),
        ('bash -c "echo \\$PWD && ls"', "bash echo $PWD && ls"),
        ("sh -c 'pwd'", "bash pwd"),
        ('/bin/bash -lc "echo \\"x\\""', 'bash echo "x"'),
        ("-lc 'ls'", "bash ls"),
        ("bash -c ls -la", "bash ls -la"),
        ("bash ls -la", "bash ls -la"),
        ("bash -x script.sh", "bash -x script.sh"),
        ("edit view a.py", "edit view a.py"),
    ],
)
def test_normalize_unwraps_shell_wrappers(raw: str, want: str) -> None:
    assert normalize_cmd(raw) == want


async def test_bare_shell_command_runs_through_bash_tool(tmp_path: Path) -> None:
    mux = Multiplexer()
    mux.register(make_bash_tool(SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)))
    (tmp_path / "a.txt").write_text("hi")
    assert "a.txt" in (await mux.execute("ls")).output
    assert "a.txt" in (await mux.execute("bash -lc 'ls'")).output
    disabled = await mux.execute("mem search x")
    assert disabled.is_error and disabled.error_kind == "unknown_cmd"
    typo = await mux.execute("lss -la")
    assert (
        typo.is_error and "unknown command `lss`" in typo.output and "bash lss -la" in typo.output
    )
    assert (await mux.execute("FOO=1 sh -c 'echo $FOO'")).output.strip() == "1"
    assert (await mux.execute("echo hi")).output.strip() == "hi"


def test_register_normalizer_runs_after_built_ins() -> None:
    from tether import register_normalizer
    from tether.multiplexer import NORMALIZERS

    @register_normalizer
    def drop_vendor(s: str) -> str:
        return s.removeprefix("vendor:")

    try:
        assert normalize_cmd("`vendor:ls -la`") == "ls -la"
        assert normalize_cmd("done") == "done"
    finally:
        NORMALIZERS.remove(drop_vendor)


@pytest.mark.parametrize(
    "cmd",
    [
        'act("done", stdin="all green")',
        "act('done', stdin='all green')",
        'bash act("done", stdin="all green")',
        'act(cmd="done", stdin="all green")',
    ],
)
async def test_act_call_text_in_cmd_is_unwrapped(tmp_path: Path, cmd: str) -> None:
    """A model that types the `act(...)` call as text still finishes (#169), never via bash."""
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["bash"], sandbox=sandbox)
    mux = harness.build_multiplexer("ses_act", ["bash"], sandbox, "ollama/qwen3.5:9b")
    res = await mux.execute(cmd)
    assert res.is_done and res.final_result == "all green"


async def test_act_call_text_without_stdin_and_other_commands(tmp_path: Path) -> None:
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["bash"], sandbox=sandbox)
    mux = harness.build_multiplexer("ses_act2", ["bash"], sandbox, "ollama/qwen3.5:9b")
    assert (await mux.execute('act("done")')).final_result == "Done."
    (tmp_path / "m.txt").write_text("x")
    assert "m.txt" in (await mux.execute('act("ls")')).output
    # text that merely contains act( is left alone
    assert "act(" in (await mux.execute("echo 'act(1)'")).output


def test_edit_written_as_flags_becomes_the_real_command() -> None:
    """qwen2.5-coder re-types its native `edit(file=, content=)` call as `edit --file 'p' ...`."""
    from tether.multiplexer import split_heredoc

    cmd = normalize_cmd("edit --file 'a.py' --action 'write' --content 'x = 1\\ny = \"2\"'")
    assert split_heredoc(cmd) == ("edit write a.py", 'x = 1\ny = "2"')
    cmd = normalize_cmd("edit --path 'a.py' --content 'z'")
    assert split_heredoc(cmd) == ("edit write a.py", "z")
    assert normalize_cmd("edit --file 'a.py' --mode 'view'") == "edit view a.py"
    assert normalize_cmd("edit --file 'a.py'") == "edit view a.py"
    # not rewritten: no file, an action we cannot honour, or an ordinary edit command
    assert normalize_cmd("edit --content 'z'") == "edit --content 'z'"
    assert normalize_cmd("edit --file 'a.py' --action 'append' --content 'z'").startswith(
        "edit --file"
    )
    assert normalize_cmd("edit write a.py") == "edit write a.py"
    assert normalize_cmd("edit --file 'a b.py' --content 'z'").startswith("edit write 'a b.py'")
    cmd = normalize_cmd(r"edit --file 'a.py' --content '\x'")  # not a valid python escape
    assert split_heredoc(cmd) == ("edit write a.py", "\\x")
    assert normalize_cmd("edit --path a.py --line_start 3").startswith(
        "edit --path"
    )  # edit.py's own


def test_done_with_a_stdin_flag_passes_the_text_as_stdin() -> None:
    """qwen2.5-coder writes `done --stdin 'answer'`; the answer must not start with `--stdin`."""
    from tether.multiplexer import split_heredoc

    assert split_heredoc(normalize_cmd("done --stdin 'all done\\nbye'")) == (
        "done",
        "all done\nbye",
    )
    assert split_heredoc(normalize_cmd('done --stdin "ok"')) == ("done", "ok")
    assert split_heredoc(normalize_cmd("done --ask --stdin 'which file?'")) == (
        "done --ask",
        "which file?",
    )
    assert split_heredoc(normalize_cmd("done --stdin plain")) == ("done", "plain")
    assert normalize_cmd("done 'x'") == "done 'x'"
    assert normalize_cmd("done") == "done"
    cmd = normalize_cmd("edit --file 'a.py' --method 'create' --content 'z'")
    assert split_heredoc(cmd) == ("edit write a.py", "z")


async def test_bash_keeps_bash_in_front_of_a_script(tmp_path: Path) -> None:
    """`bash backup.sh` runs the script through bash, even with no exec bit (#bash-script-arg)."""
    mux = Multiplexer()
    mux.register(make_bash_tool(SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)))
    (tmp_path / "backup.sh").write_text("echo BACKUP_MARKER\n")
    (tmp_path / "x.sh").write_text("echo X_MARKER\n")
    (tmp_path / "bad.sh").write_text("if then\n")
    assert "BACKUP_MARKER" in (await mux.execute("bash backup.sh")).output
    assert "X_MARKER" in (await mux.execute("bash ./x.sh")).output
    assert not (await mux.execute("bash -n x.sh")).is_error
    assert "syntax error" in (await mux.execute("bash -n bad.sh")).output
    (tmp_path / "marker.txt").write_text("x")
    assert "marker.txt" in (await mux.execute("bash ls -la")).output
    assert (await mux.execute("bash -c 'echo hi'")).output.strip() == "hi"


async def test_done_stdin_tail_inside_cmd_is_the_answer(tmp_path: Path) -> None:
    """`done, stdin="13"` typed into cmd delivers 13 (same recovery as edit, #317)."""
    mux = _bash_mux(tmp_path)
    assert (await mux.execute('done, stdin="13"')).final_result == "13"
    assert (await mux.execute("done, stdin='a\\nb'")).final_result == "a\nb"
    assert (await mux.execute('done, stdin="13"', stdin="real")).final_result == "real"
    # the command quoted as an act() argument, as qwen3.5:9b writes it with tools off (AD-56)
    assert (await mux.execute('"done", stdin="wrote a.md"')).final_result == "wrote a.md"


def test_stdin_tail_never_matches_bash(tmp_path: Path) -> None:
    """A python call with stdin= inside bash is legitimate and stays unchanged."""
    from tether.multiplexer import _STDIN_TAIL_RE

    assert _STDIN_TAIL_RE.fullmatch('bash python3 -c "f(x, stdin=1)"') is None
    assert _STDIN_TAIL_RE.fullmatch('done, stdin="13"') is not None


def _bash_mux(tmp_path: Path) -> Multiplexer:
    sandbox = SandboxPolicy(workspace_root=tmp_path, use_kernel_sandbox=False)
    harness = Harness(db_path=tmp_path / "t.db", tools=["bash"], sandbox=sandbox)
    return harness.build_multiplexer("ses_done", ["bash"], sandbox, "ollama/qwen3.5:9b")


async def test_echo_done_alone_is_done(tmp_path: Path) -> None:
    """AD-58: `echo "done"` alone is the model calling done through the shell."""
    mux = _bash_mux(tmp_path)
    for cmd in ('echo "done"', "echo done", "bash echo Done.", "echo 'done!'"):
        assert (await mux.execute(cmd)).final_result == "Done.", cmd
    for cmd in ('echo "done" > f', "echo done; ls", 'echo "not done"'):
        assert (await mux.execute(cmd)).final_result is None, cmd


def test_content_flag_after_the_edit_verb_becomes_stdin() -> None:
    """#428: `edit write p --content c` must not write the flag text into the file."""
    from tether.multiplexer import split_heredoc

    cmd = normalize_cmd("edit write a.py --content 'x = 1\\ny = 2'")
    assert split_heredoc(cmd) == ("edit write a.py", "x = 1\ny = 2")
    assert split_heredoc(normalize_cmd('edit create "a b.py" --text "z"')) == (
        'edit write "a b.py"',
        "z",
    )
    assert split_heredoc(normalize_cmd("edit append a.py --content z")) == ("edit append a.py", "z")
    # left alone: text that only mentions a flag, extra words, or another verb
    for cmd in (
        "edit write a.md use --content to set it",
        "edit write a.py --content 'x' --force",
        "edit replace a.py --content 'x'",
    ):
        assert normalize_cmd(cmd) == cmd
