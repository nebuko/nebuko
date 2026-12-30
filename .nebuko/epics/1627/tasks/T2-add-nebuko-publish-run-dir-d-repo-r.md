# T2 — Add `nebuko publish --run-dir D --repo R`

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Replay a recorded run dir to a GitHub issue: post `<run_sequence>_<step>.md` answers, the summary, and open the PR from `artifacts/solution.patch`.

Acceptance criteria:
- Token from `NEBUKO_PUBLISH_TOKEN`, else ambient `gh` auth.
- `published.json` makes publish resumable and idempotent.
- A patch over the comment size limit is truncated with a note.
- Unit tests with a faked `gh`.
