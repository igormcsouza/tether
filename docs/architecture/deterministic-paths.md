# Deterministic paths

*For: contributors changing the harness loop, notes or stall guard. After this page you know which code path fires on which trigger, what the model is shown, and which end-to-end scenario locks it.*

Rule 3 and Rule 5 of [`AGENTS.md`](https://github.com/igormcsouza/tether/blob/main/AGENTS.md) list the behaviour the harness decides without the model: it ends sessions, appends notes to observations and stops repeats. Each row below is one such path. Each one has a scripted end-to-end scenario, so a change to the path shows up as a failing test rather than as a benchmark that moved. Scripted scenarios need no model: the proxy plays the model and the assertions read what tether sent and recorded.

Some paths are locked by an older scenario that this table points to. A path whose scenario is marked `xfail` is a known product bug, linked to its issue in the test's reason.

| path | trigger | what the model sees | test |
|---|---|---|---|
| explore nudge | 12 quiet steps (reads, lookups) with no change (AD-20) | `[NUDGE] No file changes in 12 steps. ...` on the 12th tool output, rule `tell:explore` | `e2e/test_paths_notes.py::test_explore_nudge_after_twelve_reads_with_bash` (also `e2e/test_limits.py`) |
| explore nudge, no edit tool | same, with only `mem` on (#127) | `[NUDGE] 12 lookups and no answer yet. Call done ...` | `e2e/test_paths_notes.py::test_explore_nudge_without_bash_or_edit_asks_for_the_answer` |
| green nudge | first passing test run after a change (#177) | `[NUDGE] Tests pass after your last change. ...`, rule `tell:green` | `e2e/test_paths_notes.py::test_green_run_after_a_change_asks_for_done` |
| failing test source | a recognised test command fails (#173) | `[failing test source]` with the failing test's body, at most 1,500 chars | `e2e/test_paths_notes.py::test_failing_test_run_appends_the_failing_test_source` |
| unchanged comment rewrite | `edit write` changes only comments or spacing (#173) | `[NUDGE] m.py: only comments or spacing changed, the code is the same.` | `e2e/test_notes.py` |
| unchanged identical rewrite | `edit write` writes the same bytes (#173) | `[NUDGE] m.py unchanged: what you wrote is what was there.` | `e2e/test_paths_notes.py::test_identical_rewrite_is_named_as_unchanged` |
| bash `cd` to a missing directory | `cd <missing> && cmd` (#79) | `[`cd <dir>` skipped: no such directory; commands run in the workspace]` then the output of `cmd` | `e2e/test_paths_notes.py::test_bash_cd_to_a_missing_directory_runs_in_the_workspace` |
| `[REVERTED]` unparsable `.py` | a bash command leaves a workspace `.py` unparsable (F5) | `[REVERTED]` line quoting the parser's line, old bytes restored | `e2e/test_revert_quotes_line.py` |
| `[HINT]` cannot import name | `cannot import name X from m`, `m.py` in the workspace (AD-52) | one `[HINT]` line naming where `X` is defined | `e2e/test_import_hint.py` |
| `done` with stdin | `done` with stdin text (Rule 3) | nothing (the session ends) | `e2e/test_paths_finish.py::test_done_with_stdin_completes_with_that_text` |
| bare `done` | `done` with no answer and no stdin (#169) | nothing; the result is `Done.` | `e2e/test_paths_finish.py::test_bare_done_completes_with_done` |
| verify gate fails | a `--verify` gate exits non-zero after `done` (Rule 3) | `[VERIFICATION GATE FAILED: ...] ... Fix the reported issues before calling done again.`, event `gate_fail` | `e2e/test_paths_finish.py::test_failing_gate_is_named_in_the_next_turn_and_sent_back` |
| three gate failures | 3 consecutive gate failures | session `FAILED`, `failure.kind` `gate` | `e2e/test_paths_finish.py::test_three_consecutive_gate_failures_fail_the_session` |
| gate precheck and gate error | an empty, unparsable or missing gate program, or exit 124/126/127 (#82) | session `FAILED` as `gate_error` before any model call | `e2e/test_lifecycle.py::test_broken_gate_fails_at_once_as_gate_error` (also `e2e/test_gate_precheck.py`) |
| finished by the harness, gates | a change, every gate passes, then only repeats (#163) | session `COMPLETED`, result `Finished by the harness` | `e2e/test_paths_finish.py::test_stall_after_a_change_with_passing_gate_is_finished_by_the_harness` |
| finished by the harness, implicit gate | a change, the model's own green test run, then stalls (#177) | session `COMPLETED`, result `Finished by the harness` | `e2e/test_paths_finish.py::test_stall_after_a_green_test_run_is_finished_by_the_implicit_gate` |
| prose reply | plain text of 80+ characters with no `act` (#173) | `nudge` event, then the next turn; not a completion | `e2e/test_paths_finish.py::test_plain_reply_of_80_chars_gets_a_nudge_not_a_completion` |
| never confirmed reply | out of steps, the final-answer call gives no answer, last prose reply kept (#173) | result has `The model's last reply, never confirmed with \`done\`:` and the reply | `e2e/test_paths_finish.py::test_out_of_steps_keeps_the_last_prose_reply_marked_unconfirmed` |
| `done --ask` | `done --ask` with a question (#169) | nothing; session `WAITING_INPUT`, exit 2, result is the question; `send` resumes | `e2e/test_paths_finish.py::test_done_ask_pauses_with_the_question_and_send_resumes` (also `e2e/test_lifecycle.py`) |
| identical repeat | the same command with the same input as the last one (AD-21) | `[LOOP] `cmd` ran again ...`, the command is not run; event `loop_stall` | `e2e/test_paths_stuck.py::test_identical_repeat_is_skipped_and_named_as_a_loop` |
| cycle | a 2- to 4-command cycle with no change (AD-21) | `[LOOP] You keep repeating ... and nothing changes.`; event `cycle_stall` | `e2e/test_paths_stuck.py::test_two_command_cycle_is_named_as_a_cycle` |
| read range | 7 reads of one file in a row, no edit (AD-21) | `[LOOP] 7 reads of `a.txt` in a row and no edit.` | `e2e/test_paths_stuck.py::test_seven_reads_of_one_file_in_a_row_are_named` |
| wrap-up, re-reading | 4 stall warnings, no change (#92) | one `[WRAP UP] You keep re-reading. ...`, rule `tell:wrapup` | `e2e/test_paths_stuck.py::test_four_warnings_without_a_change_wrap_up_as_a_re_read` |
| wrap-up, repeating | 4 stall warnings after a change (AD-56) | one `[WRAP UP] You keep repeating a command. ...`; the next turn is sent without tools | `e2e/test_paths_stuck.py::test_four_warnings_after_a_change_wrap_up_as_a_repeat` (also `e2e/test_quirks.py`) |
| final answer | the steps run out without `done` (H1) | a `[FINAL ANSWER]` user turn; the call has no tools (ollama); a command in its reply is not run | `e2e/test_paths_stuck.py::test_out_of_steps_asks_for_a_final_answer_without_tools` (also `e2e/test_final_answer.py`) |
| restart and hand-back | the same check fails 3 times with an edit between (AD-21) | a `restart` turn; after 2 restarts, `WAITING_INPUT` with a `[STUCK` result | `e2e/test_paths_stuck.py::test_third_failing_check_restarts_and_the_third_restart_hands_back` (also `e2e/test_restart.py`, `e2e/test_restart_to_best.py`) |
| token budget | `--max-tokens` is reached (Rule 3) | `[TOKEN BUDGET] used N of M tokens`; session `WAITING_INPUT` | `e2e/test_token_budget.py` |

## Adding a path

A new path needs a row here, a scripted scenario in `e2e/` that asserts on the recorded turns, and a line in the release notes. A notice gets a fixed `[TAG] what happened. what to do` form (AD-64) and a character cap, so this table stays the single list of what the model is told without asking it.
