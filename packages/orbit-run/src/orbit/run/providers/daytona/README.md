# Daytona

[All Providers](../README.md)

Daytona's sandboxes are built for a different trust model than Orbit's, so `daytona/`
works around several of its defaults to hold the same contract; why is in
[`daytona/AGENTS.md`](AGENTS.md), and operating it in
[`docs/guides/daytona.md`](../../../../../../../docs/guides/daytona.md).

Orbit allows up to 45 minutes per start for Daytona to build a cold snapshot and start the
sandbox. A reported build or start failure ends the wait immediately. This wait is outside
the agent's time budget.

| Daytona | What the Provider does |
|---|---|
| Builds sandboxes only from registries registered with the organization, pulling with the oldest entry's credentials for a URL; push credentials expire hourly; a Dockerfile whose build failed fails every later sandbox built from it | `daytona/image.py` adds one layer (`USER root`, and `iptables` if absent), pushes it by digest to Daytona's own registry, and keeps one organization registry entry, `orbit-transient`, holding the current credentials. The sandbox is built `FROM` that digest by a Dockerfile that also names the publication, so an image published again after a failed pull is built afresh |
| Replaces the image's entrypoint and command with its own daemon, which runs every command as the image's final `USER` | Runs guestd as root, from that layer, and starts the image's entrypoint and command itself, detached, as the image's `USER` with its `ENV` and working directory, then waits for the desktop as Docker does |
| Its daemon listens inside the sandbox and runs commands for anyone, as root | `iptables` owner rules reject every other account's connections to it, IPv4 and IPv6; a probe as an agent that may not elevate must fail on every local address, or the sandbox is destroyed. An agent that may elevate is not probed: the daemon gives root nothing it lacks |
| Accepts no connection from the sandbox outward | guestd runs over SSH exec sessions, one of which carries `guestd/tunnel.py` and the [Gateway](../README.md#gateway-address) |
| Switches `networkBlockAll` at runtime (Tier 3 or 4 only), asynchronously | `block`, `allowlist` and `blocklist` all seal with `networkBlockAll`; a list reaches its hosts through the tunneled proxy and the [relay](../README.md#egress-relay), as on Docker, never Daytona's own allowlist. Every switch waits until a TLS handshake with a public host behaves as the setting says, since under `networkBlockAll` a runner still accepts connections to some ports and passes nothing on them |
| On a GPU runner, names a proxy of its own in every process's environment | guestd starts without the runner's proxy variables, unless the image or Task sets them |
| Serves GPUs, optionally as spot capacity it may reclaim | Asks for the Task's models ([GPU models](../README.md#gpu-models)), never spot, and runs `ldconfig` before it reads them ([GPU driver capabilities](../README.md#gpu-driver-capabilities)); another count or model, or a GPU the agent cannot open, destroys the sandbox |
| Rate-limits creates, and creates a sandbox even when the caller is cancelled mid-request | A create answered 429 is retried, honoring `Retry-After`, for up to five minutes, and no other failed create is repeated. Every way out of a start deletes what Daytona made; a create whose reply was lost is found by its unique name |
| Gives every sandbox a 64 MiB `/dev/shm` | Mounts a tmpfs of half the sandbox's memory over it as root, before anything else in the sandbox runs ([Memory](../README.md#memory)) |
| Shares an organization between tools | Labels live under `orbit.run.*`, and listing and destroying act only on those. Every sandbox has a lifetime (`ttlMinutes`) of `lifetime_hours`, or `retained_lifetime_hours` once kept, so one a crashed run leaves behind is deleted by Daytona |
