# T5 — Harbor agent shim package (integrations/harbor)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T3, T4

Add integrations/harbor/ with a NebukoAgent class for the Harbor interface confirmed in T1. It installs Nebuko, writes the instruction into trigger.json, runs `nebuko --adapter mirror --run-dir D` with workflow bench, NEBUKO_PR_MODE=patch and the LLM and GH env passed through, then copies latest_answer.md, logs and the patch to Harbor's log dir. Acceptance: unit tests with a faked environment cover command construction and artifact collection.
