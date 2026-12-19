## 5a. Interface contract
**(a) T4→T5 patch artifact.**
- Written by `ensure_pr` in patch mode (implied by `--offline`) via `adapter.write_artifact("solution.patch", text)`. It lands at `<run-dir>/artifacts/solution.patch`. T1 confirms that `artifact_dir()` resolves there; if not, T1 records the real path and T4/T5 use it.
- Format: UTF-8 unified diff from `git diff --binary <base>` (working tree vs base commit, incl. new files via `git add -N`). Empty file means no change.
- Companion `<run-dir>/artifacts/base_commit.txt`: the base sha, one line.
- Patch mode makes no push and no `gh` call. Secrets are stripped from the file: none are ever put in it by Nebuko.
- T5 reads this path only, and copies it unchanged to Harbor's log dir.

**(b) T2 `nebuko publish`.**
- `nebuko publish --run-dir D --repo R` replays a finished run dir into a GitHub issue after the run: task as body, one comment per journal entry in order, close summary, `solution.patch` as a collapsed `<details>` comment, then closes. No mirror adapter, no dual write. `published.json` (`{"repo","issue_number","posted":N}`, no token) makes a re-run resume without duplicates.
- Token: `NEBUKO_PUBLISH_TOKEN` (one repo, issues only) or ambient `gh` auth; never written to the run dir. Issue title `[bench] <dataset>/<task_id>`.

**(c) Outputs** in `<run-dir>`: no new format. Each agent output is `<run-dir>/<run_sequence>_<step_name>.md` (e.g. `6_implement.md`, then `7_implement.md` after a timeout), plus `latest_answer.md`, `journal.md` and `artifacts/solution.patch`. Run dir: `./.nebuko-bench/runs/<dataset>/<task_id>/` (root override `NEBUKO_BENCH_RUNS_DIR`), kept after the trial. Env in: `NEBUKO_OFFLINE`.

**(d) CLI.** No new run command: the shim calls `nebuko run workflow --name <workflow> --adapter local --run-dir D --offline` (workflow default `bench`). `nebuko publish` is the only new command.
