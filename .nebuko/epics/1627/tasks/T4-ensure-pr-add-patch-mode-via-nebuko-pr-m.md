# T4 — ensure_pr: add patch mode via NEBUKO_PR_MODE

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

In ensure_pr.py add `NEBUKO_PR_MODE=patch|pr`; default stays `pr` (current behaviour unchanged when unset). `patch` mode writes the diff via adapter.write_artifact("solution.patch", text), landing at <run-dir>/artifacts/solution.patch (contract: architecture.md 5a(a)). Format: UTF-8 unified diff from `git diff --binary <base>` including new files; also write <run-dir>/artifacts/base_commit.txt (one line, the base sha). No push and no `gh` call in patch mode. Acceptance: tests cover both modes; in patch mode `gh` is never invoked; the patch contains no secret from the environment.
