# Progressive Skills

*For: people packaging a repeatable job. After this page you can write a skill with its own model, tools, gates and instructions.*

Skills let you package domain-specific instructions, preferred model defaults, enabled built-in tools, and custom `@tool` Python functions into a self-contained unit.

Tether searches for skills in:

1. `./skills/` (workspace skills)
2. `~/.tether/skills/` (user-global skills)

## Skill Structure

A skill can be either a single Markdown file (`skills/<name>.md`) or a directory (`skills/<name>/SKILL.md`) with an optional companion `skills/<name>/tools.py`:

```text
skills/
└── analyst/
    ├── SKILL.md
    └── tools.py
```

### `SKILL.md`

```markdown
---
name: analyst
description: Financial ratio and margin analysis
model: ollama/qwen3.5:9b
tools: [web, mem, calc-margin]
---
You are a quantitative financial analyst.
1. Use `calc-margin` to verify gross and operating margins.
2. Pin verified metrics with `mem pin` before synthesizing your report.
```

### The run's posture

A skill can also set how the run is sized. These four optional keys are read from the frontmatter:

| Key | Meaning | Default when absent |
|-----|---------|---------------------|
| `max_steps` | Step budget of the session | 15 |
| `context_tokens` | Context token budget | 32768 (or the `providers.yaml` entry) |
| `fold_after` | Fold observations older than N turns | automatic folding (#205) |
| `params` | Mapping of request-body parameters for the model | none |
| `monitor` | Model id of the opt-in monitor that judges stall firings ([monitor](../../concepts/monitor.md)) | off |
| `fold_rules` | Per command prefix fold rules (`prefix`, `keep_live`, `fold_after`, `fold_first`) | none |

Precedence, highest first: a value you pass explicitly (`--max-steps`, `--context-tokens`, `--fold-after`, `--param`, or the `Harness(...)` and MCP arguments) > the skill's frontmatter > the model's entry in `providers.yaml` > the default. `params` merge key by key, and your keys win. `monitor` has no `providers.yaml` entry, so it falls back to off; `fold_rules` is the explicit list, else the skill's, else the `providers.yaml` entry. A value that is not a positive integer (or a `params` that is not a mapping) fails when the skill loads.

```yaml
---
name: reviewer
tools: [bash, edit]
max_steps: 30
context_tokens: 16384
params:
  temperature: 0.2
---
```

### Companion `tools.py`

Any `@tool`-decorated function in `skills/<name>/tools.py` is loaded with the skill, and is registered into the session's multiplexer **only if its name is also listed in the skill's `tools:`** (see [below](#tools-py-and-the-tools-list)):

```python
from tether import tool


@tool(name="calc-margin", description="Compute profit margin percentage")
def calc_margin(revenue: float, cost: float) -> str:
    """Calculate profit margin percentage from revenue and cost."""
    return f"{((revenue - cost) / revenue) * 100:.2f}%"
```

Small models rarely quote arguments, so extra unquoted words join into the last `str` parameter (`yt-search arquitetura em camadas` with `def yt_search(query: str, limit: int = 3)` gives `query="arquitetura em camadas"`; set `limit` with `--limit 2`). A `*args: str` parameter receives the words as separate positional arguments.

## Using a Skill

=== "CLI"

    ```sh
    tether run --skill analyst "Evaluate Q3 revenue of $420M against cost of $115M"
    ```

=== "Python SDK"

    ```python
    from tether import Harness

    harness = Harness(skill="analyst")
    
    # Or load dynamically mid-session if the `skill` tool is enabled:
    # act(cmd="skill list")
    # act(cmd="skill load analyst")
    ```

## Example: course builder

The [course-builder example](https://github.com/igormcsouza/tether/tree/main/examples/course) has three skills, each with its own model, tools and gate:

```markdown
---
name: searcher
description: Picks one real YouTube video for every topic of the plan
model: ollama/qwen3.5:9b
tools: [yt-todo, yt-candidates, yt-save]
verify:
  - 'python3 checks.py videos'
---
```

| Skill | `tools:` | `verify:` |
|---|---|---|
| `planner` | `edit` | `python3 checks.py plan` |
| `searcher` | `yt-todo`, `yt-candidates`, `yt-save` (from its `tools.py`) | `python3 checks.py videos` |
| `writer` | `edit`, `course-source`, `course-build` (from its `tools.py`) | `python3 checks.py course` |

### <a id="tools-py-and-the-tools-list"></a>`tools.py` and the `tools:` list

Defining a tool in `tools.py` is not enough: name it in the skill `tools:` as well, or the model gets `unknown command` ([#24](https://github.com/igormcsouza/tether/issues/24)). A skill's own custom tools are opt-in like built-in ones, so list them in `tools:`. Loading a skill whose `tools.py` defines an unlisted `@tool` emits a `UserWarning` naming it (costs no prompt tokens). See [Python SDK and Custom Tools](../advanced/sdk-and-custom-tools.md).

### Let the model decide, let code enforce hard requirements

The planner's goal states what the course must cover; the model designs the modules, topics and their order. Code checks only what is a hard requirement: `checks.py plan` demands 1 to 3 modules and at least one topic per module, nothing about content. Gates that police taste make small models loop.

## Built-in skills

Tether ships one skill, `swe`, so `tether run --skill swe "fix the failing test"` works with no setup. It is a role: it asks the model to work test-first (run the tests, read the failing one, make the smallest edit, re-run) and call `done` when they pass. Its frontmatter enables `bash` and `edit` and sets `max_steps: 30`; it sets no window or fold, so the defaults apply. It has no `verify`, because a role cannot know your test command.

To change it, put your own `swe` in `./skills/swe/SKILL.md` or `~/.tether/skills/swe/SKILL.md`. Built-in skills are searched last, so yours wins.

In benchmarks, `swe` is reported next to the default (no role), which stays the official number.

## Why it works this way

- **A skill is a setting, not code in the harness.** Instructions, a default model, the tools it turns on and its checks live in a file you can read, share and review. New behaviour comes through skills and `@tool`, not special cases in tether itself.
- **Skills never change the start of the prompt mid-session.** The skill text is added once when the session begins, so the cache keeps working ([a prefix that never changes](../../concepts/kv-cache-and-static-prefix.md)).
- **Learned rules are proposed, not applied.** `tether retro` writes at most two rules and shows a diff; you add `--apply`. Tether never edits instructions on its own.

## When it goes wrong

- **`unknown command` for a tool in the skill's `tools.py`.** Also list it in the skill's `tools:` (loading the skill warns about unlisted ones).
- **The skill is not found.** Skills are looked up in `./skills/` and `~/.tether/skills/`; a folder skill needs `SKILL.md` with front matter.
- **The skill's instructions are ignored.** Keep them short and concrete; a long list of rules costs tokens on every step.

See also [Troubleshooting](../../troubleshooting.md).
