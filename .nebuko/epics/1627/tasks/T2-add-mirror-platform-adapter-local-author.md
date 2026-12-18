# T2 — Add `mirror` platform adapter (local authoritative, GitHub mirrored best-effort)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add src/nebuko/adapters/mirror.py. It delegates all PlatformAdapter methods to LocalAdapter. On `post` it also posts to a GitHub issue in NEBUKO_MIRROR_REPO, creating one issue per task (`[bench] <dataset>/<task_id>`) on first post. Mirror errors are logged and swallowed. Register `mirror` in build_adapter and the `--adapter` choices in run_loop.main. Acceptance: unit tests show that history and state come only from the local side, and that mirror failures do not raise. The `github` and `local` adapters are unchanged.
