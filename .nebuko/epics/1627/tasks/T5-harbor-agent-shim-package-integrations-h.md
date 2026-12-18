# T5 — Harbor agent shim package (integrations/harbor)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T3, T4

Add integrations/harbor/ with a NebukoAgent class for the Harbor interface confirmed in T1. It installs Nebuko, preflights the LLM API (fails with a clear message if unreachable, before starting), writes the instruction into trigger.json, runs `nebuko --adapter mirror --run-dir D` with the workflow named by `--workflow` (default `bench`), NEBUKO_PR_MODE=patch and LLM/mirror env passed through. It enforces a per-trial cap (NEBUKO_BENCH_MAX_TURNS / NEBUKO_BENCH_MAX_COST_USD) and writes <run-dir>/usage.json {turns, cost_usd, input_tokens, output_tokens}. It then copies latest_answer.md, logs, usage.json and the patch from <run-dir>/artifacts/solution.patch (T4 contract, 5a(a)) to Harbor's log dir. Acceptance: tests with a faked environment cover command construction, artifact collection, preflight failure, cap enforcement and usage.json; no secret is written to the run dir, logs or the copied patch; mirror failure does not fail the trial.
