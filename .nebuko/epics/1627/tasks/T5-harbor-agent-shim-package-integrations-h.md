# T5 — Harbor agent shim package (integrations/harbor)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T3, T4

Add integrations/harbor/ with a NebukoAgent class for the Harbor interface confirmed in T1. It installs Nebuko, writes the instruction into trigger.json, and runs `nebuko run workflow --name <workflow> --adapter local --run-dir D --offline` (workflow default `bench`, an agent kwarg) with the LLM env passed through. D is `./.nebuko-bench/runs/<dataset>/<task_id>/` (override root with `NEBUKO_BENCH_RUNS_DIR`) and stays in place after the trial. It then copies latest_answer.md, the `<run_sequence>_<step>.md` files, logs and `artifacts/solution.patch` to Harbor's log dir. The trial holds no GitHub token; the shim does no LLM preflight and no per-trial cap. Acceptance: tests with a faked environment cover command construction, run dir location and artifact collection; no secret is written to the run dir, logs or the copied patch.
