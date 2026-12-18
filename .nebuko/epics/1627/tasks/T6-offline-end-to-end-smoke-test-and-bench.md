# T6 — Offline end-to-end smoke test and bench docs

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T5

Add a smoke test: fake Harbor environment, temp git repo, stub LLM. It runs the shim, checks that the answer, patch and usage.json are collected, and checks that a mirror failure does not fail the run. Finish docs/bench-harbor.md (setup, env vars, token scope, how to read the mirror issues, SWE-bench and Terminal-Bench examples). Acceptance: the full pytest command is green.
