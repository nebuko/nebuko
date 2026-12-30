# T4 — Add `--offline` run mode and patch artifact

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T3

`nebuko run workflow --name bench --adapter local --run-dir D --offline` runs with no network and no `gh` calls, implies patch mode, and writes `D/artifacts/solution.patch`, `latest_answer.md` and `journal.md`.

Acceptance criteria:
- Run dir default `./.nebuko-bench/runs/<dataset>/<task_id>/`, override `NEBUKO_BENCH_RUNS_DIR`.
- No PR is created in offline mode.
- Tests prove no network or `gh` call is made.
