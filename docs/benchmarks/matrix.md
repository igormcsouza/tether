# Release matrix

*For: maintainers cutting a tether release, and people who want to know how a version performs on more than one model. After reading you can run the matrix for a release, and read the mean per version against the other versions.*

Every cut release is measured the same way, so the numbers can be compared across versions and across models. One run of one model is noisy: a single SWE-bench or Polyglot-Python run can move by several instances between identical builds. The release matrix therefore reports a **mean over three runs** for each model and suite, with the range next to it.

## The rule

After a version is cut, benchmark it with three models, on two suites, three runs each, and report the mean:

| | Model | Provider in `providers.yaml` | Why |
|---|---|---|---|
| local | `ollama/qwen3.5:9b` | `ollama` | the weakest model we support; the number we defend |
| hosted | Claude Haiku, `claude-softmedium/haiku` | `command` kind, `claude-softmedium` | a frontier model that finishes most tasks |
| hosted | Nemotron, `nvidia/nvidia/nemotron-3-ultra-550b-a55b` | `nvidia` (OpenAI-compatible) | a large open model through a hosted API |

The suites are **SWE-bench Verified** (a 50-instance subset, bash only, graded by the official harness; see [SWE-bench Verified](swebench.md)) and the **coding ladder** (24 tasks, one attempt each, `--single`). Both run the default configuration of the release. Polyglot-Python is no longer in the default suites: Haiku and Nemotron pass all 34 exercises on every run, so it cannot separate them. It stays selectable with `--suites polyglot`.

**Scheduling.** The local model owns the GPU, so its runs go one at a time. The hosted models run beside it: Haiku at once (three parallel cells), Nemotron as many as its rate limit allows (six parallel cells, the `rpm` cap in `providers.yaml` is shared across processes). The three model queues run together. The local queue is the longest: three SWE-bench runs (each a 50-instance subset, with grading) and three ladder runs on one GPU, so plan for more than one night.

**When.** Run it overnight on the cut release, while the next version is being developed. It is not a gate for the release itself.

## How to run it

```sh
python3 bench/matrix.py --version v0.4.0 --tether-bin .venv/bin/tether --out /data/matrix-v0.4.0 --dry-run
python3 bench/matrix.py --version v0.4.0 --tether-bin .venv/bin/tether --out /data/matrix-v0.4.0
python3 bench/matrix_report.py /data/matrix-v0.4.0 --version v0.4.0
python3 bench/matrix_report.py /data/matrix-v0.4.0 --version v0.4.0 --append
python3 bench/matrix_report.py --write-docs --version v0.4.0
```

- `--dry-run` prints every command and its queue, and starts nothing. Read it first.
- Results land in `<out>/swebench/<model>/` (`grade.py` writes `pass` into its `results.jsonl`) and `<out>/ladder/<model>/r<N>/`. Each cell's output is in `<out>/logs/`, and `<out>/matrix.log` records every command and its exit code.
- The matrix is **resumable**. A finished cell is skipped by the runner, so running the same command again only does the missing work after an interruption.
- `matrix_report.py` prints one row per model and suite: passes per run, the mean with the min and max, mean score, prompt tokens and wall time. It refuses to `--append` a run that has fewer records than its suite has (50, 34 or 24), a SWE-bench run that is not graded yet, and a version that is already recorded.
- `--append` adds one row per model and suite to `bench/history.jsonl`. Each row has the usual fields, plus `runs_per_model`, `passed_mean`, `passed_min`, `passed_max` and `suite`.

## The table

Each cell is the mean number of passes over the three runs, with the lowest and highest run in brackets: `23.3/34 (21-25)`. The first three columns are SWE-bench Verified (of 50); the next three are Polyglot-Python (of 34, measured before the SWE-bench suite); the last three are the coding ladder (of 24). `matrix_report.py` prints the published Haiku reference under its table, so the SWE-bench column reads against it. `pending` means the version has not been measured yet.

<!-- matrix:start -->
| version | qwen3.5:9b swebench | haiku swebench | nemotron swebench | qwen3.5:9b polyglot | haiku polyglot | nemotron polyglot | qwen3.5:9b ladder | haiku ladder | nemotron ladder |
|---|---|---|---|---|---|---|---|---|---|
| v0.4.0 | pending | pending | pending | 23.3/34 (21-25) | 34.0/34 (34-34) | 34.0/34 (34-34) | 16.3/24 (15-17) | 21.0/24 (21-21) | 17.7/24 (16-19) |
<!-- matrix:end -->

The table is regenerated from `bench/history.jsonl` by `python3 bench/matrix_report.py --write-docs`, so it never needs editing by hand.

## Reading it

- A change of one or two passes in a mean of three runs is inside the noise. Look at the range before you call a version better.
- The local model is the number a release is judged by (see [Polyglot-Python](polyglot.md)); the hosted columns show whether the harness helps a stronger model or only the weak one.
- The ladder, Polyglot and SWE-bench measure different things. The ladder shows where a model stops by kind of task; Polyglot shows how many exercises it finishes; SWE-bench shows how many real repository issues it fixes, with a published reference to compare with.

More: [the Coding Ladder](ladder/index.md), [`bench/README.md`](https://github.com/igormcsouza/tether/blob/main/bench/README.md).
