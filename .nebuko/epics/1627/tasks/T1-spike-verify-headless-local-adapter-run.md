# T1 — Spike: verify headless local-adapter run and Harbor agent API

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Run `nebuko run workflow --name <wf> --adapter local --run-dir <dir>` end to end in a temp git repo with a stub or real LLM and no GitHub token. List what fails. Check human-gate behaviour. Find every network and `gh` touch point (fetch, pull, push, `gh` in ensure_pr and elsewhere) that `--offline` must disable. Confirm: (1) where adapter.artifact_dir() resolves (contract expects <run-dir>/artifacts/); (2) the exact run dir file names (`<run_sequence>_<step>.md`, `latest_answer.md`, `journal.md`) and that journal.md splits into one entry per engine comment (needed by `publish`); (3) how the dataset/task id reaches the run dir path. Check the current Harbor agent interface (installed-agent class, install and run hooks) and pin a version. Document ENGINE_ADAPTER, ENGINE_RUN_DIR and --target-issue plus findings in docs/bench-harbor.md. Acceptance: the doc exists with the findings; gaps are listed as follow-up notes.
