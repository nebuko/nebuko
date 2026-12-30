## 5a. Interface contract
- Publish: `nebuko publish --run-dir D --repo R`; token `NEBUKO_PUBLISH_TOKEN`, else ambient `gh` auth; resume state in `D/published.json` (JSON list of posted files).
- Run: `nebuko run workflow --name bench --adapter local --run-dir D --offline`.
- T1→T2: spike note `<epic>/tasks/spike.md` (markdown) lists network and `gh` touch points; T2 reads the `gh` call list to implement publish.
- T1→T3: spike note names the engine hooks the `bench` workflow must use; T3 reads the hook names from it.
- T3→T4: workflow file `defaults/workflows/bench.yaml` (name `bench`); T4 runs it with `--offline`.
- T4→T5: CLI flags `--adapter local --run-dir D --offline` and artifact `D/artifacts/solution.patch` (unified diff); T5 invokes them and returns the patch to Harbor.
- T2→T6: `nebuko publish --run-dir D --repo R` and `D/published.json`; T6 invokes it with a faked `gh` on PATH.
- T5→T6: shim entry point `nebuko.bench.harbor_agent.NebukoAgent` (class path); T6 drives it on a fixture task.
