# T5 — Harbor agent shim

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T4

Add `nebuko.bench.harbor_agent.NebukoAgent` that runs the offline `bench` workflow for a Harbor trial and returns the patch.

Acceptance criteria:
- No token, preflight or per-trial cap.
- Invokes the T4 command and reads `artifacts/solution.patch`.
- Unit tests with a stubbed run.
