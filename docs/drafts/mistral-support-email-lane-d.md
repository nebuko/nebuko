# Draft email — Mistral support: does the `nebuko-personal` (Lane D) pattern fit Mistral's terms for a personal Vibe subscription?

Send to: Mistral support (via https://docs.mistral.ai or the in-product chat /
support@mistral.ai). Adapt the bracketed parts before sending.

---

**Subject:** Terms question — using a personal Vibe subscription from a
third-party coding agent via the user's own private GitHub repo ("Lane D"
pattern)

Hello Mistral team,

I'm [your name], a [Vibe Pro / Vibe Team] subscriber ([account email]). I use
an open-source GitHub-Actions coding agent called **Nebuko**
(github.com/nebuko/nebuko) on my own repositories, and I'd like written
confirmation of whether the setup below is permitted under my plan's terms.

## The setup I want to use (same pattern Anthropic permits for Claude Code)

1. I keep a **private GitHub repository owned by my own account**
   (`<my-login>/nebuko-personal`). It contains **one secret**, my own Mistral
   credential, and only I (the repo owner) can access it — GitHub repo
   permissions are a real ACL, not a convention.
2. Nebuko's GitHub App bridges events: when I write `/nebuko run ...` in an
   issue of one of my other repos, the App dispatches a `repository_dispatch`
   event **only to my own personal repo**, carrying a short-lived (1h)
   installation token scoped to that repo. The dispatched payload records me
   as the actor.
3. The personal repo's workflow **asserts the payload actor == repository
   owner** before anything runs, then calls Nebuko's reusable workflow with
   the secret from step 1. The run is a single job, capped at 30 minutes /
   6 steps, all started by my own human comment.
4. **Nebuko itself never collects, stores, or sees the credential.** The
   secret lives only in my own repo's secret store (GitHub is the custodian),
   exactly like Anthropic's own `claude-code-action` writing
   `CLAUDE_CODE_OAUTH_TOKEN` as a repository secret.
5. Every run is billed to **my own** subscription: no other user can trigger
   it (owner assert + repo ACL), and no one else's usage is ever routed
   through my account. Scheduled/bot/actor-less triggers are refused outright.

In short: one human, one private repo they own, their own credential, their
own runs — the "Lane D" pattern described for third-party agents in the
Claude Code ecosystem (ADR-0017 in github.com/nebuko/nebuko).

## The concrete question

Mistral's Vibe CLI authenticates with a **Mistral account sign-in (OIDC)**
whose tokens are stored in the OS keyring and only sent to first-party Mistral
origins. To use my **Vibe plan allowance** from Nebuko I see two candidate
shapes, and I'd like to know which (if any) you permit:

- **(a)** A `vibe` backend inside Nebuko that drives the **unmodified official
  `vibe` binary** (e.g. `vibe --prompt ... --output json`, or the documented
  app-server/ACP interfaces) inside the Lane-D job, with the sign-in performed
  by the binary itself. All model traffic would then go through the official
  Vibe client, on the user's own machine-equivalent runner, billed to the
  triggerer's plan.
- **(b)** A documented way to mint a short-lived token from my subscription
  that a third-party harness may present to `api.mistral.ai` (analogous to
  Anthropic's `claude setup-token`), stored only in my own private repo
  secret.

If neither is permitted, please confirm that the **console API key**
(`MISTRAL_API_KEY`, usage-billed against the plan's **API allowance**) is the
intended path for third-party tools — your billing docs state that "usage made
through non-Mistral products, such as third-party coding tools and harnesses,
counts toward the API monthly usage", which we read as the sanctioned route.

## What we will NOT do

To be explicit: we will not extract or replay OIDC tokens, impersonate the
`vibe` client (its client_id / user-agent), scrape session cookies, or call
`api.mistral.ai` directly with subscription credentials from a third-party
client. We only want a shape you explicitly allow.

Could you confirm in writing whether (a), (b), or only the API-key route is
permitted for a personal Vibe subscription used this way? A short written
answer we can reference (like the one Anthropic provided for the equivalent
Claude Code pattern) would let us document it safely.

Thank you,
[Your name] — [GitHub login] — [account email] — [plan: Vibe Pro/Team]
