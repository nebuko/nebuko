# T6 — Smoke test: shim then publish

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T5

End-to-end test: run the shim on a fixture task, then `nebuko publish` with a faked `gh` on PATH.

Acceptance criteria:
- Asserts answer comments, summary and PR call.
- A second publish is a no-op (idempotent).
- Runs in the default pytest suite.
