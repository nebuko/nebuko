## 5a. Interface contract
- `build_adapter("mirror", run_dir=..., repo=..., issue=None)` returns a `PlatformAdapter`. `--adapter` gains the `mirror` choice.
- Env: `NEBUKO_MIRROR_REPO`, `NEBUKO_PR_MODE=patch|pr`.
- Harbor agent: class `NebukoAgent` with `name()`, an install step and a run command (exact base class set in T1).
