# Provider agent guide

Read [`README.md`](README.md) and `docs/specs/sandbox-image.md` before changing a backend.

- Implement the public Provider/Sandbox contracts; do not expose a backend's details to
  Harnesses or the episode protocol.
- Record what actually ran: resolved image, allocation, account, network and retention.
- Lifecycle operations must be idempotent enough for cancellation and failure cleanup.
- Never infer capability success; preflight and image checks return actionable failures.
- Keep each backend's behavior local unless an identical operation has the same failure
  semantics in every backend that shares it.
- Mark real-runtime tests with the backend's `needs_*` marker.
- A problem peculiar to one backend goes in that Provider package's own `AGENTS.md`, each
  decision as problem, background, solution and decision in a few sentences. The README
  says how the backend works now. Read both before changing that backend, and update them
  in the same change.

Run the matching conformance suite and backend integration tests before merging.
