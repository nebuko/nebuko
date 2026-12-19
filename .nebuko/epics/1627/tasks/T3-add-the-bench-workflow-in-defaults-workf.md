# T3 — Add the `bench` workflow in defaults/workflows

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add `defaults/workflows/bench.yaml`, a workflow suited to benchmark tasks, using the hooks named in the spike.

Acceptance criteria:
- Workflow resolves by name `bench`.
- Existing workflows are unchanged.
- A resolution/lint test passes.
