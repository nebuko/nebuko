# T4 — ensure_pr: add patch mode via NEBUKO_PR_MODE

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

In ensure_pr.py add `NEBUKO_PR_MODE=patch|pr`. `patch` writes the diff to an artifact through the adapter and makes no push or `gh` call. `pr` keeps the current behaviour, which stays the default when the variable is unset. Acceptance: tests cover both modes. In patch mode, `gh` is never invoked.
