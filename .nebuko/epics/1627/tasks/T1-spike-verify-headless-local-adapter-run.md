# T1 — Spike: verify headless local-adapter run and Harbor agent API

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Run `nebuko --adapter local --run-dir <dir>` end to end in a temp git repo with a stub or real LLM and no GitHub token. List what fails. Check the human-gate behaviour, and whether ensure_pr needs `gh`. Check the current Harbor agent interface (installed-agent class, install and run hooks) and pin a version. Write the findings and the document for `ENGINE_ADAPTER`, `ENGINE_RUN_DIR` and `--target-issue` in docs/bench-harbor.md. Acceptance: the doc exists with the findings. Gaps found are listed as follow-up notes.
