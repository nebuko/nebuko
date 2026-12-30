# T3 — Add bench.yaml workflow without human gates

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add defaults/workflows/bench.yaml: the default chain without its human gate, i.e. analyze → context → plan → implement → review, with a bounded implement↔review loop, no human_gate on any step, and an automatic close summary posted at the end. Acceptance: it passes `nebuko lint`, and a test proves no step is gated and the step order matches the chain above.
