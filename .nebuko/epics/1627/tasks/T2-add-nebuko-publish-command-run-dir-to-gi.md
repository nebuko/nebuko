# T2 — Add `nebuko publish` command (run dir to GitHub issue)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add the `nebuko publish --run-dir D --repo R` command (contract: architecture.md 5a(b)). It replays a finished run dir into a GitHub issue: title `[bench] <dataset>/<task_id>`, task as body, one comment per journal entry in order, a close summary, `artifacts/solution.patch` as a collapsed `<details>` comment, then closes the issue. v1 opens no PR. `published.json` (`{"repo","issue_number","posted":N}`, no token) in the run dir makes a re-run resume without duplicate comments. Token: `NEBUKO_PUBLISH_TOKEN` (one repo, issues only) or ambient `gh` auth; never written to the run dir, logs or error messages. Decide and document how a patch over the comment size limit is handled (split or truncate with a note). Acceptance: tests with a faked `gh` cover ordering, resume without duplicates, the large patch case, and that the token never appears in the run dir, logs or errors; the github and local adapters are unchanged.
