# T2 — Add `mirror` platform adapter (local authoritative, GitHub mirrored best-effort)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add src/nebuko/adapters/mirror.py. It delegates ALL PlatformAdapter methods to LocalAdapter. Mirrored methods (see architecture.md 5a(b)): `post` only, plus closing the mirror issue when a posted body carries the workflow-terminal marker. Labels, reactions, state, history and delete_issue_comments are NOT mirrored. One issue per task, titled `[bench] <dataset>/<task_id>`, created on first post. The mirror issue number is stored in `<run-dir>/mirror.json` as {"repo","issue_number","created_at"}; the file never holds a token; if creation fails the file stays absent and is retried on the next post. Config: NEBUKO_MIRROR_REPO, NEBUKO_MIRROR_TOKEN (documented as fine-grained: one repo, Issues read/write only). Mirror errors are logged without secrets and swallowed. Register `mirror` in build_adapter and the `--adapter` choices in run_loop.main. Acceptance: tests show history/state come only from the local side; mirror failures never raise; the token never appears in the run dir, logs or error messages; the github and local adapters are unchanged.
