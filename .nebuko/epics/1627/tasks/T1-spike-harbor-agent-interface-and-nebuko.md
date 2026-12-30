# T1 — Spike: Harbor agent interface and Nebuko network/gh touch points

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Problem: we need to know the Harbor agent interface and version, and every place a Nebuko run touches the network or `gh`.

Acceptance criteria:
- A spike note lists the pinned Harbor version and agent interface.
- The note lists all network and `gh` calls in a run.
- The note names the engine hooks the `bench` workflow must use.
