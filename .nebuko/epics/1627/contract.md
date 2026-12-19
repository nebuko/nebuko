## 5a. Interface contract
**(a) T4→T5 patch artifact.**
- Written by `ensure_pr` in patch mode via `adapter.write_artifact("solution.patch", text)`. It lands at `<run-dir>/artifacts/solution.patch`. T1 confirms that `artifact_dir()` resolves there; if not, T1 records the real path and T4/T5 use it.
- Format: UTF-8 unified diff from `git diff --binary <base>` (working tree vs base commit, incl. new files via `git add -N`). Empty file means no change.
- Companion `<run-dir>/artifacts/base_commit.txt`: the base sha, one line.
- Patch mode makes no push and no `gh` call. Secrets are stripped from the file: none are ever put in it by Nebuko.
- T5 reads this path only, and copies it unchanged to Harbor's log dir.

**(b) T2 mirror.**
- Mirrored `PlatformAdapter` methods: `post` (every engine comment, same rendered body) and close: when a posted body carries the workflow-terminal marker, the mirror issue gets the final comment and is then closed. Labels, reactions, state, history and `delete_issue_comments` are NOT mirrored (delegated to local only).
- Mirror issue number lives in `<run-dir>/mirror.json`: `{"repo": "owner/name", "issue_number": N, "created_at": "ISO8601"}`. It holds no token. Missing file means create on first post. A creation failure leaves the file absent and is retried on the next post.
- Config: `NEBUKO_MIRROR_REPO`, `NEBUKO_MIRROR_TOKEN` (fine-grained, one repo, Issues read/write only; PR permission is separate and optional). Issue title `[bench] <dataset>/<task_id>`.

**(c) Shim outputs** in `<run-dir>`: `usage.json` (`{"turns":int,"cost_usd":float|null,"input_tokens":int,"output_tokens":int}`), `latest_answer.md`, `artifacts/solution.patch`. Env in: `NEBUKO_PR_MODE`, `NEBUKO_BENCH_MAX_TURNS`, `NEBUKO_BENCH_MAX_COST_USD`.

**(d) CLI.** `NebukoAgent` takes `workflow` (default `bench`) as an agent kwarg and CLI flag `--workflow <name>`, passed to the engine (mechanism confirmed in T1).
