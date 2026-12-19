# T4 — Add `--offline` flag and patch artifact to ensure_pr

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add a required-for-bench `--offline` flag (`NEBUKO_OFFLINE=1`) to the run command. It disables every remote operation (fetch, pull, push, `gh`; touch points listed by T1) and implies patch mode. In patch mode `ensure_pr` writes the diff via adapter.write_artifact("solution.patch", text), landing at <run-dir>/artifacts/solution.patch (contract: architecture.md 5a(a)). Format: UTF-8 unified diff from `git diff --binary <base>` including new files; also write <run-dir>/artifacts/base_commit.txt (one line, the base sha). Without `--offline` the current behaviour is unchanged. Acceptance: tests cover both modes; with `--offline` neither `gh` nor any network git command is invoked; the patch contains no secret from the environment.
