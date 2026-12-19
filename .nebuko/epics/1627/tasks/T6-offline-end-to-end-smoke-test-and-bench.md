# T6 — Offline end-to-end smoke test and bench docs

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T5

Add a smoke test: fake Harbor environment, temp git repo, stub LLM. It runs the shim, checks that the answer and patch are collected, then runs `nebuko publish` on the run dir with a faked `gh` and checks the issue (body, comments, patch comment, close) and the resume behaviour. Finish docs/bench-harbor.md (setup, env vars, run dir, `--offline`, `nebuko publish` and token scope, SWE-bench and Terminal-Bench examples, follow-ups). Acceptance: the full pytest command is green.
