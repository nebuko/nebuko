# T3 — Add bench.yaml workflow without human gates

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add defaults/workflows/bench.yaml: dev→review loop with bounded rounds, no human_gate, and an automatic close summary step. Acceptance: it passes `nebuko lint`, and a test shows that no step is gated.
