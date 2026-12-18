# T1 — Spike: verify headless local-adapter run and Harbor agent API

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Run `nebuko --adapter local --run-dir <dir>` end to end in a temp git repo with a stub or real LLM and no GitHub token. List what fails. Check human-gate behaviour and whether ensure_pr needs `gh`. Confirm: (1) where adapter.artifact_dir() resolves (contract expects <run-dir>/artifacts/); (2) how a workflow name reaches the engine (flag or env) for a `--workflow` option; (3) which counter can enforce a per-trial turn or cost cap. Check the current Harbor agent interface (installed-agent class, install and run hooks) and pin a version. Document ENGINE_ADAPTER, ENGINE_RUN_DIR and --target-issue plus findings in docs/bench-harbor.md. Acceptance: the doc exists with the findings; gaps are listed as follow-up notes.
