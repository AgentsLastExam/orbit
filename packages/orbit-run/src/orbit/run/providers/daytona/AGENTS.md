# Daytona Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#daytona). This file
records the problems peculiar to Daytona and what we decided.

## Daytona's domain allowlist terminates TLS

**Problem.** Daytona's `domainAllowList` sends allowed traffic through a proxy that
terminates TLS and re-signs it with Daytona's own CA. Daytona names that CA in
`SSL_CERT_FILE` and similar variables, which curl, Python and Node read, but browsers keep
their own trust stores, so a desktop Task's browser refused every allowed host. Daytona also
reads the allowed traffic in plaintext, takes at most 100 domain names, and lets plain HTTP
and other ports of an allowed host through.

**Decision.** `allowlist` and `blocklist` seal with `networkBlockAll`, as `block` does. The
agent reaches the listed hosts through the Host's egress proxy, which the SSH tunnel carries
into the sandbox and guestd's [relay](../README.md#egress-relay) fronts, as on Docker. TLS
stays end to end and a list means the same on every Provider; the cost is that allowed
traffic passes through the Host's connection. Trusting Daytona's CA in each browser was
rejected: it depends on tools in the image, differs per browser, and leaves Daytona reading
the traffic.

## `networkBlockAll` accepts connections it passes nothing on

**Problem.** Under `networkBlockAll` a runner still accepts TCP connections to ports 80 and
443 of any address, a GPU runner also to 53, and passes nothing on them. A test that checked
a bare connect reported a sealed sandbox open.

**Decision.** Nothing that carries data leaves, so the Provider changes nothing. Whether the
network is open is judged by a completed TLS handshake with a public host, in `_set_egress`
and in every test.

## A sandbox that runs out of its memory

**Problem.** A sandbox whose processes exhaust its memory dies with no reason given:
guestd's session ends, Daytona records the sandbox `stopped` with no `errorReason` and
destroys it by itself within seconds, refusing a delete meanwhile with `409`. Nothing
outside the sandbox says why, and `dmesg` inside it prints nothing.

**Background.** The sandbox has its own cgroup v2 namespace, whose `memory.max` is the
Task's memory and whose `memory.events` counts `oom` and `oom_kill`. One process allocating
past the limit is killed alone; many processes, or a tmpfs written full, end the whole
sandbox within seconds, Daytona's daemon (PID 1) included. A watcher waiting on
`memory.events` with `POLLPRI` saw `oom` 0.2 to 0.8 s before guestd's session ended; one
reading every 2 s missed it.

**Decision.** A watcher in the sandbox follows `memory.events` over an SSH session of its
own. A lost guestd session waits up to 10 s for the watcher's session to end too, and is
reported as `MemoryExhaustedError` when either count is above zero. A `409` for a sandbox
Daytona is already destroying counts as a successful delete.
- Both counts: Daytona's host can kill processes too, which counts only `oom_kill`, so the
  message gives both and `oom` 0 points at the host.
- The watcher shares the sandbox's memory and root can kill it; that can only hide an
  exhaustion behind a lost session, never invent one.
- Orbit does not raise the agent's `oom_score_adj` to protect the daemon: that kept the
  sandbox alive, but a sandbox the agent's memory ends is the agent's result either way.

## `/dev/shm` is 64 MiB

**Problem.** Every Daytona sandbox has a 64 MiB `/dev/shm` whatever its memory, where other
Linux Sandboxes get about half theirs ([Memory](../README.md#memory)). PyTorch's DataLoader
with 8 workers dies at its first batch in 64 MiB.

**Background.** Daytona's create request takes no size for it, and root cannot remount it:
the mount belongs to the namespace outside the sandbox's user namespace. Root can mount a
tmpfs of its own over it, whose pages are charged to the sandbox's cgroup.

**Decision.** The Provider mounts a tmpfs of `memory.shm_mb` over `/dev/shm` as root, before
the image's command or the agent runs; a retained sandbox keeps it. It calls `mount(2)` from
the framework's Python, since an image need not carry `mount`.

## The disk is whole GiB of what the sandbox writes

**Problem.** A sandbox of `storage_mb = 768` got a 1 GiB disk with 1018 MiB free once
ready, short of its room plus Orbit's 256 MiB reserve.

**Background.** Daytona's `disk` is whole GiB and counts only what the sandbox writes, not
its image.

**Decision.** `_disk_gib` asks for `storage_mb`, `RESERVE_MB` and `READY_MARGIN_MB` rounded
up to whole GiB, since the start writes a few MiB before Orbit checks the free space.

## A root agent and the daemon

**Problem.** Daytona's daemon is PID 1, runs as root, and listens without authentication on
2280, 22220, 22222 and 33333. The Provider rejects every other account's connections to it
with `iptables` owner rules, but root's cannot be rejected, so refusing every sandbox whose
agent could reach the daemon made Tasks whose agent runs as root, as Harbor Tasks do by
default, unable to run on Daytona.

**Background.** Probed as root (daemon 0.233.1): the daemon's API acts only inside the
sandbox, and nothing it keeps (PID 1's environment, `/etc/daytona`, `/root/.daytona`) holds
a token, key or password. It gives root nothing root lacks in the sandbox.

**Decision.** Every sandbox gets the rules. Only an agent that may not elevate is probed,
and its sandbox is destroyed if it reaches the daemon. An agent that may elevate, root among
them, is handed its sandbox: what it can change is what elevation always allows, which the
RunLock records as `sandbox.user` and `sandbox.sudo`.

## Agent programs download in the sandbox

**Problem.** Uploading an agent's program from the Host sends its whole build over the
Host's connection once per sandbox (137 MB for Codex, 93 MB for Claude Code), so a Run of
many episodes at once is bounded by the Host's upstream bandwidth.

**Decision.** `DaytonaSandbox.fetches_files` is true: the sandbox downloads each archive
itself and checks it by its digest. A native program installs faster that way (Codex in
5 s rather than 9.5 s); one of many npm packages installs a few seconds slower, bound by the
registry's response time, but that cost stays per sandbox while an upload's grows with every
episode the Host runs at once.

## Daytona pulls with the oldest registry entry for a URL

**Problem.** Every sandbox failed to build with `401 Unauthorized` on the manifest of the
image Orbit had pushed, though the Provider wrote fresh credentials into its registry entry,
`orbit-transient`, at every push.

**Background.** Daytona's runner keys registry credentials by URL, so a build pulls with the
oldest organization entry for the registry's URL, whatever its name or project. The
organization also held `ale-transient`, written by the engine before its rename to Orbit,
whose credentials had expired. Push credentials are stated to last an hour, and the registry
answers any refused pull with `401` on the manifest.

**Decision.** `_register` keeps `orbit-transient` current, creates it when missing, and
keeps `ale-transient` current too while it exists; it writes no other entry. `publish` mints
and registers fresh credentials before reusing an image pushed earlier, as before a push.
This is the one piece of compatibility with the engine before the rename.

## Daytona keeps a failed build

**Problem.** After one sandbox's build failed to pull its image, every later sandbox of the
same image failed within seconds with the same `401` for hours, even after the image was
pushed again and every registry entry held working credentials.

**Background.** Daytona keys a sandbox's build by a hash of its Dockerfile's text and fails
a sandbox at once with the stored reason while that build is in error, for four to six
hours. An image pushed again has the same digest, so a retry was built from the very text
that had failed.

**Decision.** Each publication's Dockerfile is `FROM` the digest followed by a comment with
a random name for the publication. The comment changes nothing in the image, and the
publication made after a failed pull has a new name, which Daytona builds afresh. The name
is per publication, not per sandbox, so that the sandboxes of one publication share
Daytona's build.
