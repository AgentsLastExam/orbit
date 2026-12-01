# Docker Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md). This file records the
problems peculiar to it and what we decided.

## A GNOME desktop's browsers under `allowlist`

**Problem.** On the container base's GNOME desktop, Chrome and Firefox reached no
allowlisted host. Started from the desktop they went direct; started from an agent's
command, with proxy variables that carried the token, Chrome met
`ERR_PROXY_AUTH_UNSUPPORTED`.

**Background.** In a GNOME session Chromium and Firefox take their proxy from
`org.gnome.system.proxy`, not the environment, and Chromium drops credentials it finds in
proxy variables, as Python's urllib does when the password is empty.

**Decision.** The [allowlist relay](../README.md#egress-relay): the variables name the relay
with no token in them, so a client that cannot send credentials gets through, and
`gsettings` in the agent's desktop session points GNOME's settings at it too. guestd ends
with its run, so what it changed is kept in `/run/orbit/system-proxy.json`, in the
container's writable layer, where a commit keeps it with the settings it explains.

## A Host whose default runtime is not runc

**Problem.** `docker run` without `--runtime` starts a container under the daemon's
`default-runtime`. On a Host that makes another runtime the default, such as gVisor's
`runsc`, a `docker:runc` Sandbox and Orbit's helper containers would run under it unnoticed,
and the RunLock would name a leaf that did not start the Sandbox.

**Context.** The runtime a container ran under is in `docker inspect` as
`HostConfig.Runtime`, which the Provider already reads to record the allocation's runtime.
The helpers (the network helper in a Sandbox's namespace, the QEMU and Firecracker runners
with `/dev/kvm`, the VM builders) need devices and capabilities a sandboxing runtime may not
give.

**Solution.** Every Sandbox is started with `--runtime` naming the runtime its leaf starts
it under, `runc` included, and one for which `docker inspect` reports another is removed and
refused. Every
helper is started with `--runtime runc` (`orbit.run.HELPER_RUNTIME`).

**Decisions.**
- The check runs on every started container, not once in preflight: it observes what ran,
  as the RunLock records it, whatever the daemon was told.
- The preflight still finds the leaf's runtime, so a Run or a Node with a leaf whose runtime
  this Host lacks stops before any Sandbox starts: a runtime the daemon registers is among
  the names `docker info` lists, and a containerd shim's, such as Kata's, is a
  `containerd-shim-<name>-<version>` on the PATH Docker runs it from.
- Helpers always use runc, which Docker always registers, whichever leaf they serve.

## Container features under runc and Kata

**Problem.** Under runc, root in a Sandbox gets `EPERM` from `perf_event_open`, `bpf`,
`io_uring_setup`, `unshare` of a user or mount namespace and `mount` (measured with
`capprobe` in November 2026), so a Task that profiles, traces, mounts or nests namespaces
cannot run there.

**Context.** Docker's default seccomp filter and capability set deny those calls, and
lifting them for a runc container (`--security-opt seccomp=unconfined`,
`--cap-add SYS_ADMIN`) hands the Sandbox more of the Host's own kernel. Kata runs each
container in a microVM whose guest runs no seccomp filter, so all of them but `mount` pass
there without a flag; `mount` needs `CAP_SYS_ADMIN`, which Docker drops by default, and
that capability stays inside the guest.

**Solution.** `docker:runc` declares only `raw_sockets`, which every Docker container has.
`docker:kata` declares `perf`, `bpf`, `io_uring`, `raw_sockets`, `user_namespaces` and
`mount`, and adds `--cap-add SYS_ADMIN` only to a Sandbox that names `mount`.

**Decisions.**
- runc never widens its filter or capabilities for a feature: the cost lands on the kernel
  every other Sandbox and the Host share. A Task that needs one runs on another leaf.
- Kata grants `CAP_SYS_ADMIN` only on request, so a Sandbox has no privilege its Task did
  not name, even inside its own VM.

## A gVisor sandbox's packets bypass the namespace's netfilter

**Problem.** Under `runsc`, the network helper's iptables rules in a sandbox's namespace
never matched its packets, and a network connected after start never reached the sandbox, so
runc's internal network could not seal it.

**Background.** gVisor's netstack takes `eth0`'s address and routes when the sandbox boots
and sends and receives through a packet socket on `eth0`, below netfilter. tc's egress hook
on `eth0` sees every frame the Sentry sends; its ingress hook runs after the packet socket
has read a frame. netstack implements iptables, which a privileged `docker exec` may change.

**Decision.** The sandbox boots on a network of its own (below), sealed by tc filters on
`eth0`'s egress, and Orbit's chains in netstack, set by `orbit/run/iptables.py` through a
privileged `docker exec`, refuse at once what the seal drops, which would otherwise only
time out. Sealing changes the filters and then the chains; opening, the chains and then the
filters.
- The filters are the boundary; the chains only make it fail fast. The privileged exec runs
  the sandbox's own copy of the framework's Python, which root in the sandbox can replace
  and so hold every capability in the Sentry at Orbit's next change of egress.
- The filters that pass frames to the Host match the sandbox's own MAC and address and the
  bridge's MAC, and the ARP filter the sandbox's own ARP for the Host: one matching only
  the Host's address and port passed a packet with a forged source from a sandbox with raw
  sockets, and in a Kata VM, whose root writes any frame, a frame to another MAC and an
  ARP reply claiming another address too (measured, November 2026). Both runtimes share
  them (`tc.py`).
- Kata's filters toward the VM match the bridge's MAC and the Host's address, IP frames the
  sandbox's MAC too, which the guest takes from the veth; ARP's destination stays open,
  since the Host's requests are broadcast.
- Each filter is put with `tc filter replace`, the drops as flower filters with no key,
  which tc replaces in place where it cannot replace a matchall: sealing a sealed sandbox
  never takes its drop away first.
- The writer is a standard-library script rather than an iptables binary, which the image
  may lack. It replaces a table whole under the xtables lock and keeps every entry Orbit
  does not own, so a dockerd's rules in the sandbox survive.
- `REJECT` rather than removing the default route: it fails every sealed connection at once,
  another Host port included, where route removal left that port waiting for its timeout.
- `ORBIT_HOST` refuses the replies to connections the Host opens, and `FORWARD` jumps to the
  chains too, so the sandbox is confined as on the other runtimes.

## A Kata or gVisor sandbox's neighbours and DNS

**Problem.** On Docker's default bridge, a container with raw sockets wrote frames as the
Host, from the bridge's MAC and the Host's address, that reached a Kata or gVisor sandbox's
veth, 20 of 20, and a sealed Kata VM's filters passed them (November 2026). On any network
but the default bridge, a name lookup in either failed.

**Context.** A Linux bridge forwards a frame from any port whatever its source MAC, so in
a sandbox's namespace nothing tells such a frame from the Host's; gVisor's netstack reads a
frame on its packet socket before tc's ingress could drop it. Neither runtime sees a
network attached after it boots, so it cannot move from an internal network to one with a
route off the Host when its egress opens, as a runc sandbox does. Off the default bridge,
Docker names its embedded DNS server, `127.0.0.11`, which it serves through netfilter in
the sandbox's namespace, out of reach of a VM's guest and of netstack.

**Solution.** Every Kata or gVisor Sandbox, an `open` Task's included, boots on a bridge
network of its own, `orbit-net-<sandbox id>`, which no other container joins and which goes
with the Sandbox: frames another container writes as the Host never reach it (measured).
As the Sandbox starts, the Provider writes over its `/etc/resolv.conf` the one Docker gives
a container on the default bridge, which names the Host's upstream servers.

**Decisions.**
- Not internal: opening egress removes the seal, so the sandbox leaves through this
  network's NAT; while sealed, the filters drop everything but the Host's ports.
- No rules on the Host's bridge instead: dropping what the bridge forwards between its
  ports needs `NET_ADMIN` in the Host's namespace, or the rootless daemon's, and leaves
  state there that a crashed run does not remove; a network of its own needs only Docker.
- The filters still pin both directions to the sandbox's and the Host's addresses: root in
  the sandbox forges nothing toward the Host.
- `resolv.conf` is written in place by `docker exec` rather than bind-mounted: the file
  stays the container's own and writable, as Docker's is, with nothing to keep on the Host.
- The default bridge's `resolv.conf` is read once per Provider, by one helper however many
  sandboxes start at once: each helper is a container start, which a loaded daemon queues
  (80 s for one on a rootless daemon under a load of about 200, November 2026).
- The bridge's MAC, which the filters match, is read by a runc helper on the new network,
  which resolves the Host's address there and is removed before the sandbox starts, and is
  kept in a label for a reattaching run. A helper on `--network host` sees no bridge device
  under rootless Docker whose network namespace rootlesskit detaches (`--detach-netns`,
  `dockerd-rootless.sh`'s default; November 2026), and a helper on a running sandbox's
  network would be its neighbour.

## Sandbox networks and Docker's address pools

**Problem.** Every Kata or gVisor Sandbox, and every runc one that is not `open`, has a
bridge network of its own, which Docker took from its default address pools: `172.17.0.0/16`
to `172.31.0.0/16` and `192.168.0.0/16` in /20s, about 31 networks with the default
bridge's. A daemon running about 30 such Sandboxes at once, several Runs' and test suites'
together, started no more, and smaller pools needed `daemon.json` and a restart.

**Context.** `docker network create --subnet` takes any subnet. Docker refuses one that
overlaps another of its networks (`Pool overlaps with other one on this address space`) in
its own allocator, so two creations never both take it, but checks it against no route, as
it does a subnet from its pools: one overlapping the namespace's `10.0.2.0/24` was taken
(measured, Docker 29.9.3). A network's bridge is in the daemon's network namespace: the
Host's for a rootful daemon, rootlesskit's for a rootless one, which routes `10.0.2.0/24` to
slirp4netns or pasta, and, without `--detach-netns`, nothing of the Host's. Only the Host's
address, the helper that reads the bridge's MAC and then the sandbox ever hold an address on
it.

**Solution.** The Provider gives each network a /29 of `10.77.0.0/16` that no route in the
daemon's namespace overlaps, chosen at random, and tries another, up to 32, while Docker
reports an overlap ([`subnets.py`](subnets.py)).

**Decisions.**
- /29: the Host's address and five more, 8192 networks in the block. A /30 would hold the
  helper and the sandbox only if Docker gave the sandbox the address the helper let go.
- `10.77.0.0/16` lies outside Docker's default pools, so the networks Docker gives everyone
  else are untouched, and outside the defaults of rootlesskit (`10.0.2.0/24`), Podman
  (`10.88.0.0/16` and up), Kubernetes (`10.96.0.0/12`) and GCP's VPCs (`10.128.0.0/9`). A
  route inside it only takes the /29s it overlaps. One that holds it all, such as a VPN's
  `10.0.0.0/8`, leaves none, and creating a network says so; no Host so far routes it, so
  the block is no setting.
- Random choice and Docker's refusal rather than a lock: nothing to share between users and
  caches, nothing a crashed process holds, and Runs creating networks at once seldom pick
  the same /29 (with n networks, n in 8192 per try).
- The routes are read once per Provider by a runc helper on `--network host`, not in Orbit's
  own namespace: the helper runs where the daemon puts a container on the Host's network,
  wherever Orbit runs and wherever `DOCKER_HOST` points. Under `--detach-netns` that is the
  Host's namespace, and the bridges' then routes only rootlesskit's `10.0.2.0/24`, outside
  the block (measured). A route added after the read, such as a VPN's, is seen by the next
  Run.
- Only the IPv4 subnet is given, so a network has IPv6 only when the daemon gives it to
  every new network, as before.
- A creation may take 300 s, as a `docker run` may: a loaded rootless daemon given 150 at
  once answered six of them after 60 s, and finished them after their CLIs had given up;
  with 300 s it created all 150. A creation that times out or is cancelled removes its
  network.
- Destroying a sandbox removes its network even when removing its container failed or
  timed out, and logs a network Docker keeps by name: with 60 s limits, a loaded rootless
  daemon left 38 of 40 networks when the containers' removal timed out first, and nothing
  said so.

## A rootless daemon's Sandboxes and the Host's Gateway

**Problem.** Under rootless Docker with rootlesskit's default `--detach-netns` and
`--disable-host-loopback`, no Docker leaf's Sandbox reached the Gateway: a connection to the
bridge's address at the Gateway's port was refused.

**Background.** A rootless daemon's bridges are in a network namespace of rootlesskit's,
not the Host's, which leaves the Host through slirp4netns or pasta and which
`--disable-host-loopback` keeps from the Host's loopback. rootlesskit's port driver forwards
only from the Host into that namespace, never out of it. The Fleet's tunnel listens in the
Node's own namespace and meets the same wall.

**Decision.** [Docker runtimes](../README.md#docker-runtimes): the Provider listens in the
daemon's namespace, on every address, at each port of the Gateway and egress proxy its
Sandboxes reach, and relays each connection to that port on the Host's loopback
(`rootless.py`).
- A listener rather than another route out of the namespace: it needs no daemon setting,
  opens nothing more of the Host, and leaves the seal's filters, chains and rules as they
  are, since they name the Host's port.
- Made by a fresh Python, since only a process of one thread may join a user namespace, and
  handed back over a Unix socket: Orbit's process holds the listener and relays itself, so a
  crashed run leaves nothing in the daemon's namespace.
- An `asyncio.Protocol` relay rather than streams, which moved half as much under runc.
- One listener per port, held by each Sandbox that reaches it and closed with the last: a
  node agent serves Run after Run, each at ports of its own. The namespace is found again
  for each new listener, since a daemon that restarted under a long-lived node agent is
  another process.

## Container features under gVisor

**Problem.** On `runsc`, `--cap-add NET_RAW` gave no raw socket, and `--cap-add ALL` gave
no `perf_event_open`, `bpf` or `io_uring`.

**Background.** `runsc` removes `CAP_NET_RAW` from every container unless it runs with
`--net-raw`, and Docker gives a runtime arguments only from its registration. The Sentry
implements neither perf events, BPF nor io_uring.

**Decision.** The same `runsc` is registered three times, with the arguments its
[README](../../../../../../../images/runtimes/gvisor/README.md#install-on-a-host) shows:
`runsc`, `runsc-net-raw`, which adds `--net-raw`, and `runsc-nested` (below).
`docker:gvisor` gives `user_namespaces` and `fuse` with no grant, `mount` with
`CAP_SYS_ADMIN`, and `raw_sockets` by running the Sandbox under `runsc-net-raw`.
- A Sandbox that needs no raw socket runs under `runsc`, so it cannot craft packets; one
  that does can capture with a packet socket but not write one, since the feature promises
  what ping and packet capture need.
- Every registration has `--allow-flag-override`, so that a container's annotations set any
  flag, as a rootless daemon's Sandbox sets its overlay: whoever creates containers already
  holds the daemon's rights.
- `perf`, `bpf` and `io_uring` are not offered; a Task that needs one runs on Kata or
  Firecracker.

## A container engine in a gVisor sandbox

**Problem.** A distribution's Docker failed to start in a gVisor sandbox (`iptables: Failed
to initialize nft: Protocol not supported`), and once it started it could neither start a
container nor delete a file of an image.

**Background.** Debian's, Ubuntu's and Alpine's `iptables`, Docker 29 and Podman's netavark
set their rules through nf_tables, which gVisor's netstack implements only behind
`--TESTONLY-nftables`; its netlink then takes nf_tables messages from any process with
`CAP_NET_ADMIN` in a network namespace, which any process holds in one it creates. That
implementation shared connection state with iptables, which panicked the Sentry once Orbit
had set its chains, and misread two things the `iptables` 1.8.7 of Ubuntu 22.04 writes. A
container engine marks deletions in its overlay layers with whiteouts, which the sandbox's
root, the Host's overlayfs, refuses to create.

**Decision.** A Sandbox that asks for `nested_containers` runs under `runsc-nested`,
registered with `--TESTONLY-nftables` and without `--net-raw`, with `--cap-add NET_ADMIN`,
`SYS_ADMIN` and `SYS_RESOURCE`, and with a Docker volume of its own on each of
`/var/lib/docker`, `/var/lib/containerd` and `/var/lib/containers` (`gvisor.py`). Orbit's
gVisor closes netstack's gaps.
- nf_tables in the Sentry rather than iptables-legacy in the Sandbox: it holds for any
  distribution and for Docker however it is installed and started, where switching to
  iptables-legacy misses an init script that sets its own PATH, an engine set to nftables,
  and netavark.
- Only Sandboxes that ask for it reach nf_tables: its parser and interpreter are test-only
  code in the Sentry, which every process could otherwise drive. The price is a third
  registration on every Host.
- No `--net-raw` under `runsc-nested`: a dockerd 29.1.3 that may open a packet socket but
  not write one fails to start a container (`failed to advertise addresses`), so a Sandbox
  gets raw sockets or a container engine, not both. Ping still works through ICMP datagram
  sockets.
- `NET_ADMIN`, `SYS_ADMIN` and `SYS_RESOURCE` are what Docker's engines were measured to
  need, the last for the `ulimit -n` of Debian's init script; they stay in the Sentry and
  give nothing on the Host.
- Volumes rather than a tmpfs, which would charge every image layer to the Sandbox's memory.
  A snapshot keeps them as volumes, since an engine's whiteouts cannot be part of an image's
  layer ([Volumes](#volumes)).
- gVisor's own gaps are closed by commits in Orbit's fork that do what Linux does, so that a
  Task needs nothing for gVisor.
- Orbit's chains stay in iptables rather than move to nf_tables, whose gVisor implementation
  has no `REJECT`.
- Podman's own networks are not offered: gVisor refuses the recursive bind of a namespace
  file Podman makes, and its bridge plugin's hairpin mode and netavark 1.4 fail too.

## A Sandbox's swap

**Problem.** What a Task's process got of its memory depended on the Host: with Docker's
default swap allowance, one process of a 512 MiB runc Sandbox held 1008 MiB in one run and
504 MiB in another on a Host with 8 GiB of swap, and one of a 512 MiB gVisor Sandbox 1112 MiB
(November 2026).

**Context.** `--memory` alone sets the cgroup's `memory.max`, and Docker then lets the
container swap as much again (`--memory-swap` twice `--memory`), as far as the Host's free
swap, which every user of the Host shares, reaches. A VM's memory is its size, and Orbit's
Linux VMs have no swap.

**Solution.** Every Sandbox, on every Docker leaf, gets `--memory-swap` equal to `--memory`.

**Decisions.**
- No swap rather than an allowance of it: an allowance holds only as far as the Host's free
  swap at that moment, so a Task would still get different memory on different Hosts, or on
  one Host at different times.
- On every runtime: under Kata the flag only sets the guest container's `memory.swap.max` to
  0, where the microVM has no swap anyway, and leaves its size and its cgroup on the Host as
  they were (measured, Kata 4.3.1).

## A gVisor sandbox's memory and death

**Problem.** Under `runsc` an application got less memory than under runc for the same
`--memory`, and an allocation past the limit could end the whole sandbox, even with
`--oom-score-adj 500` and no swap. Its guestd session then ended with `urpc method
"containerManager.WaitPID" failed: EOF`, which said nothing of why.

**Background.** The runtime's
[Out of memory](../../../../../../../images/runtimes/gvisor/README.md#out-of-memory) has the
mechanism: a stub the Host's OOM killer takes frees nothing until the Sentry has torn its
process down, so the next charge takes another process, at times the Sentry. `docker wait`
returns once the container has stopped, which took up to 10.5 s after the session ended on
a loaded rootless daemon.

**Decision.** Orbit's runtime keeps a sandbox's memory below its cgroup's limit and kills in
the Sentry, one process at a time, as a guest kernel would, and a watcher
reports those kills ([below](#a-sandbox-that-runs-out-of-its-memory)). The Provider adds the
Sentry's memory to `--memory` (`gvisor.memory_mb`), passes `--oom-score-adj 500` for the
Host's OOM killer, which still acts on memory the Sentry does not see, and, on every Docker
leaf, waits on a container whose guestd session ended unasked and reports from its state why
the sandbox died.
- A change to the Sentry, not swap: swap only delays the same loss until it fills, and makes
  a Task's memory depend on the Host ([A Sandbox's swap](#a-sandboxs-swap)).
- The Sentry kills rather than releases a stub's memory faster after the Host's kill: the
  Sentry itself allocates while it handles the death, and that charge takes the next
  process.
- The watcher runs from the Sandbox's start, since any kill since then counts, at
  `oom_score_adj` -1000, which the Sentry grants, so that it outlives the kills it reports.
  It reads the count every second, since the Sentry announces no change of it, for about
  5 MiB and 0.07% of a core.
- The Sentry's allowance puts runc's share in the middle of gVisor's, measured beside the
  framework's processes alone, since a desktop's memory varies too much between runs. The
  Sentry's own memory makes one process's share vary by up to 48 MiB, so the parity test
  allows 32 MiB either way.
- `--oom-score-adj 500` for every gVisor sandbox, rootful or rootless: it ranks every stub
  above the Sentry and the gofer wherever the shim's value is below it.
- `docker wait` with a 30 s deadline, outside the timeout of the call whose session ended,
  so that a short timeout never leaves a death unexplained.
- Only an end of the stream Orbit did not cause, of a session guestd answered on: Orbit
  closes a session before it destroys, keeps or snapshots the Sandbox.

## A sandbox that runs out of its memory

**Problem.** A Sandbox whose processes used up its memory, and died of it, ended its episode
as an environment error, which is retried: an agent could fill memory to turn a failing
episode into a fresh one. Docker records none of the OOM kills of Kata's guest kernel, nor
of gVisor's Sentry.

**Context.** Measured with the container base (November 2026; at 1024 MiB with Linux 7.0,
Docker 29.1.3 and Kata 4.3.1; at 512 MiB, no swap, with Linux 6.12, rootless Docker 29.9.3
and Orbit's runsc 0.1.2):
- One process allocating past the limit is killed alone on every leaf, and the Sandbox
  lives.
- 400 forked 16 MiB processes end the whole sandbox under runc (the OOM killer reached
  supervisord: exit 137); under Kata the guest, and under gVisor the Sentry, kills them one
  by one and the sandbox lives. A tmpfs mounted with `mount` and written full ends a Kata
  sandbox, and in a gVisor one every process the Sentry may choose, guestd among them;
  `/dev/shm`, then 64 MiB under runc and gVisor and half the VM under Kata, filled without
  harm; it now holds half the Task's memory ([The size of `/dev/shm`](#the-size-of-devshm)).
- Docker's `OOMKilled` turns true at the first OOM kill of any process of the container,
  one `docker exec` started included, and stays true while the container runs on and after
  it stops, by `docker kill` too; under runc and runsc, with rootful Docker 29.1.3 and
  rootless Docker 29.9.3 (Linux 5.15 and 6.12) alike. It counts kills for a limit around the
  container as well: under a systemd slice whose `MemoryMax` (768 MiB) was below the
  container's `--memory` (2048 MiB), standing in for the Host, the container counted `oom 0`
  while the OOM killer ended its processes, and Docker reported `OOMKilled`.
- The Sentry's kills are no OOM kill of the container's cgroup on the Host: its
  `memory.events` and Docker's `OOMKilled` count none of them, and the Sentry counts them
  in `memory.oom_control` in the sandbox.
- Under Kata `OOMKilled` stays false although the container's cgroup in the guest counted
  `oom_kill 1`. In the guest the microVM runs out before the container's cgroup does
  (`global_oom`, `CONSTRAINT_NONE`), so its `oom` stays 0 while `oom_kill` counts every
  kill.
- A Kata hypervisor killed from outside, as the Host's OOM killer would, left the container
  exited (255) within 5 s but its `docker exec` sessions open, so a command waited out its
  timeout, which in an episode is the agent's final `timeout`.

**Solution.** The container's state, which the Provider reads once a guestd session ended
unasked (above), says whether the Host's kernel killed in it: `OOMKilled`. Under Kata,
whose guest kernel kills, and gVisor, whose Sentry does, a watcher in the sandbox
([`memory.py`](../memory.py)) writes that kernel's count to a `docker exec` session at every
change: the container's `memory.events` in the guest, where any `oom_kill` or `oom` counts,
or the Sentry's `memory.oom_control`, where any `oom_kill` does. A loss after such a kill
raises `MemoryExhaustedError`, whose message gives Docker's record, the watcher's count or
both. Under Kata the Sandbox also waits on its container and ends guestd's sessions once it
stops.

**Decisions.**
- Docker's record, read once when the Sandbox is lost, rather than the container's cgroup
  watched while it lives: it costs no thread per Sandbox, and it outlives the container,
  whose cgroup goes with it. It does not say whose limit was reached, which Orbit does not
  need: a loss to the Host's memory ends the Episode as one to the Sandbox's does.
- Under gVisor both: the Sentry's kills reach neither Docker nor the Host's cgroup, and the
  Host's OOM killer still acts on memory the Sentry does not see, such as its own heap,
  which only Docker records.
- Any OOM kill since the Sandbox started counts, as `OOMKilled` keeps it: a Sandbox that
  survived one, as a small container base whose desktop the OOM killer took while it
  started can, and was lost later is lost to memory.
- A loss after an OOM kill is a memory death whatever the exit code: the Sentry ended once
  with 139, and what killed the main process followed from the memory.
- Under Kata every kill in the guest counts, since the microVM's memory is the Task's, and
  under gVisor every kill of the Sentry's, which kills only for the sandbox's own limit. The
  watcher is in the sandbox, where root could end it; that only hides an exhaustion behind a
  lost session, as root ending guestd does. A hypervisor the Host's OOM killer ends leaves
  no record in the guest, and its loss stays a lost guest.
- A stop by Orbit, by its GPU watchdog or its storage watch
  ([Writable storage](#writable-storage)), is reported as what Orbit stopped the Sandbox
  for, without reading its state or its watcher: an earlier OOM kill of one process, after
  which the Sandbox went on, leaves `OOMKilled` set or a count raised, which would make
  Orbit's stop a loss to memory.

## The size of `/dev/shm`

**Problem.** PyTorch's DataLoader with 8 workers, which pass batches to the main process
through `/dev/shm`, died at its first batch with a bus error in a worker, where a Linux VM
of the same memory ran it.

**Context.** Docker gives every container a 64 MiB `/dev/shm` (`size=65536k`), whatever its
`--memory`. Without `--ipc=shareable`, runsc mounts Docker's as a tmpfs of the Sentry of the
size Docker gave (`--shm-size 512m` gave `size=524288k`; Orbit's runsc 0.1.0, by `docker
run`). Kata's guest mounts its own `/dev/shm` without a size, half the microVM, and ignores
`--shm-size` (Kata 4.3.1). A tmpfs's pages are charged to the cgroup of whoever writes them,
so `--memory` holds them as it holds a process's. Linux sizes a tmpfs at half its memory by
default.

**Solution.** Every Sandbox gets `--shm-size` of half its Task's `memory_mb`
([`memory.shm_mb`](../memory.py)). Measured with the container base at 2048 MiB (rootful
Docker 29.1.3, Linux 7.0, Kata 4.3.1, November 2026):

| | runc | Kata |
|---|---|---|
| `/dev/shm` | 1024 MiB, `size=1048576k` | 1049 MiB, half the 2195 MiB microVM |
| Written until a write failed with `ENOSPC` | 1024 MiB | 1048 MiB |
| Then one process allocating | held 608 MiB, killed alone; the Sandbox answered | held 592 MiB, killed alone; the Sandbox answered |
| Then 400 processes of 16 MiB | the Sandbox died, `MemoryExhaustedError`, as with `/dev/shm` empty | the guest killed them one by one; the Sandbox lived |

The DataLoader above, on CPU with 8 CPUs under runc, failed at 64 MiB and ran at 2320
samples/s in a 16 GiB Sandbox (8 GiB of `/dev/shm`) and 2745 in a 4 GiB one (2 GiB).

Under gVisor, a Sandbox's IPC namespace is shareable (`--ipc=shareable`): Docker then mounts
its `/dev/shm` as a tmpfs on the Host, which runsc reaches through its gofer, rather than a
private namespace's tmpfs in the Sentry. What it holds is the container's memory either way,
and a POSIX semaphore there works between processes under Orbit's runsc.

**Decisions.**
- Half the memory, not a fixed size: what `/dev/shm` holds is the Sandbox's memory either
  way, and half is what a Linux machine of that memory gives, so a Task has the same room in
  a container as in a VM. A fixed size would be too small for a large Task or most of a small
  one's memory.
- Half the Task's `memory_mb`, not of `--memory`, which under gVisor adds the Sentry's
  allowance.
- Passed under Kata too, which ignores it, so that every runtime starts from one argument
  list.
- Under gVisor, a tmpfs on the Host rather than the Sentry's: a DataLoader passed about
  twice as many samples per second through it.

## A runc Sandbox counted the Host's CPUs

**Problem.** A runc Sandbox's `--cpus` is a CFS quota, which leaves every count of CPUs a
program reads at the Host's. In Sandboxes of 4 CPUs on a shared 128-CPU Host, PyTorch's
default of 64 threads ran a small training 58 times slower than 4 threads, and a Task's
default process pool would have started 128 workers in 15 GB (November 2026).

**Context.** Programs count CPUs from one of four sources. The quota reaches only the
cgroup's, which Go from 1.25, libuv (Node's `os.availableParallelism()`), Java and Rust
read. The affinity mask is read by `nproc`, OpenMP and so PyTorch and OpenBLAS, Python
3.13's `os.process_cpu_count()` and its pools, and Go before 1.25; the kernel's list of
online CPUs by glibc's online count, so Python's `os.cpu_count()` before 3.13 and
`multiprocessing`, and by hwloc; `/proc/cpuinfo` and `/proc/stat` by scripts and Node's
`os.cpus()`. A `--cpuset-cpus` of 4 made the mask's readers count 4 and left the online
list's at 128 (Docker 26.1.5, Linux 6.12, Python 3.12 and 3.13, PyTorch 2.15 for CPU).
gVisor counted 4 everywhere, and a Kata VM of 4 its 5 vCPUs.

**Solution.** The variables OpenMP, Python and Go read before the mask, on every runtime,
and under runc an online list of the Sandbox's own over the kernel's ([cpus](cpus.py),
[README](../README.md#docker-cpu-count)).

Pinning was measured against the quota: a Sandbox of 4 CPUs ran the same work as 4
independent threads, as 1000 OpenMP regions of 4 threads, and as PyTorch matrix products on
4 threads, in seconds. On a Host of 128 CPUs (two sockets of 32 cores of two threads, Docker
26.1.5), beside other work started for it, the cpuset four CPUs of four cores, medians of
three:

| Other work on the Host | Threads: quota; cpuset | OpenMP: quota; cpuset | PyTorch: quota; cpuset |
|---|---|---|---|
| None (load about 8) | 4.74; 4.77 | 4.78; 4.82 | 4.61; 4.45 |
| 64 busy threads, unpinned | 4.77; 6.36 | 4.81; 4.81 | 6.04; 6.03 |
| 128, unpinned | 4.82; 5.14 | 5.14; 18.35 | 6.95; 25.01 |
| 192, unpinned | 5.10; 5.30 | 6.08; 25.83 | 7.23; 36.38 |
| 4 pinned to the cpuset's CPUs | 4.75; 11.80 | 4.80; 19.44 | 4.56; 29.40 |
| 4 pinned to their other threads | 4.75; 4.74 | 4.77; 4.76 | 4.44; 5.94 |

On a shared Host of 112 CPUs (two sockets of 28 cores of two threads, Docker 29.1.3) under
its own load of 43 to 80 from other users, the cpuset either on the first free cores or on
the idlest CPUs, sampled just before; medians, with the slowest:

| | Quota | First cores | Idlest CPUs |
|---|---|---|---|
| One Sandbox, 8 runs: threads | 4.83 (5.00) | 5.61 (7.12) | 4.86 (6.66) |
| OpenMP | 4.90 (5.54) | 5.11 (7.53) | 4.94 (5.74) |
| PyTorch | 5.56 (6.01) | 8.73 (11.66) | 7.41 (8.62) |
| 8 Sandboxes at once on disjoint CPUs, the slowest of 5 runs: OpenMP | 5.49 (5.55) | 10.56 (11.39) | 9.88 (14.80) |
| PyTorch | 9.44 (10.22) | 16.99 (18.06) | 18.39 (21.07) |

**Decisions.**
- Never pinned, not even to CPUs no other Sandbox holds: a pinned thread cannot leave a CPU
  other work comes to, so work that waits on its slowest thread ran up to five times slower
  on a busy Host, and nothing Orbit chooses at start knows the load to come. The affinity
  mask, which only pinning narrows, stays the Host's.
- Only the online list, not `/proc/cpuinfo` or `/proc/stat`: `/proc/stat`'s times are live,
  and `top` and `ps` read them, and LLVM's OpenMP builds its topology from `/proc/cpuinfo`;
  few defaults count either. Nor LXCFS, a FUSE daemon root runs on the Host.
- The list names CPUs `0` to `cpus - 1` though the Sandbox runs on any. In glibc,
  libstdc++, GNU and LLVM OpenMP, jemalloc, tcmalloc, Go, libuv, oneTBB, OpenBLAS,
  PyTorch's cpuinfo, folly, Abseil, Rust, HotSpot and CPython, read in November 2026,
  nothing indexed by the CPU a thread runs on is sized by the online count. libgomp, LLVM's
  and Intel's OpenMP, jemalloc, tcmalloc, PyTorch, NumPy and a process pool ran on CPUs 100
  to 127 of a Sandbox that listed 4; jemalloc's opt-in per-CPU arenas turned themselves off
  with a warning.
- The variables go in the container's environment on every start rather than in an image:
  a snapshot commits them, and a Sandbox of another size booted from it must count its own.
  They replace an image's own values, and the Task's `[environment].env` applies on top of
  them to the commands it runs, as on every command, with no rule of Orbit's between them.
  `GOMAXPROCS` because Go 1.24 set it to 128; Go 1.25 reads the quota itself.
- One rule for every runtime: the variables on every Sandbox, the list only where the
  Sandbox sees the Host's online CPUs. Under gVisor they name what its kernel counts; under
  Kata they hold OpenMP and Python 3.13 to `cpus` where the VM has a vCPU more.
- The list's directory is readable by anyone: it is the first entry of Orbit's cache the
  Docker daemon itself reads, which a root daemon on a root-squashed share reads as nobody.
- `sudo` resets the environment, so a process it starts counts OpenMP's and Python 3.13's
  threads by the mask; the list holds for it. sudo's rule stays Orbit's grant of elevation
  alone.

## guestd's replies under gVisor

**Problem.** A screenshot of 1.1 MB never arrived from a gVisor sandbox whose image set
`PYTHONUNBUFFERED=1`.

**Background.** guestd runs on the framework's Python but inherits the image's environment
through `docker exec`. Under `runsc` a write to a pipe outside the sandbox returns at most
64 KiB, and a text stream over an unbuffered file drops the rest of each write.

**Decision.** On every Provider, guestd writes each reply until the last byte is taken and
starts with `-I`, which ignores the image's `PYTHON*` variables and user site, in the root
directory: no root process of guestd's starts in a directory, or with variables, the agent
may have chosen.

## Sharing a GPU by memory

**Problem.** A Task that needs a few GiB of device memory took a whole 80 GB H100, and on a
Host whose GPUs other users' jobs share, a GPU an Orbit Sandbox took could still be full:
its exclusive flock said nothing of what others use.

**Context.** The Host's `nvidia-smi` reports each GPU's `memory.free` and, to an
unprivileged user, every user's compute processes by Host PID (driver 570, November 2026); a
PID's cgroup names its container. Under runc each CUDA process is a row; under gVisor the
whole sandbox is one, its Sentry, whose memory is nvproxy's count. Other tenants allocate up
front, grow in steps and start or stop in larger ones (the README's admission has the
measures). Under rootful Docker Orbit's user cannot signal a container's processes. Orbit's
runsc limits a sandbox's device memory on each GPU by an annotation; nothing
limits a runc container's.

**Solution.** [GPU memory](../README.md#gpu-memory): `gpu_memory_mb` shares a GPU among the
Sandboxes that name it, admitted by headroom plus a margin under one lock until the Sandbox
has started, limited by the annotation under gVisor, and, under either runtime, watched
every 5 s by the leaf's watchdog. Past its share, a runc Sandbox loses its largest process
on that GPU and its episode goes on; a gVisor Sandbox is stopped, and its episode ends in an
environment error.

**Decisions.**
- One lock for the Host's GPUs rather than one per GPU: admitting a shared Sandbox reads
  every GPU's headroom, and the lock must cover the read and `docker run` both. It is named
  by the Docker daemon's ID in `/tmp`, not kept in Orbit's cache, so that every user and
  cache that admits through one daemon takes the same lock. The running containers' labels
  stay the record, so a crashed process holds nothing; what one daemon's Sandboxes reserved
  and do not use yet is invisible through another daemon.
- Every Sandbox gets both GPU labels, empty when unused: `docker run --label` overrides an
  image's label of the same name, so a Task image cannot pose as Orbit's record, and the
  labels need no defensive parsing.
- Headroom subtracts only what Orbit's Sandboxes reserved and do not use yet: what they use
  is already missing from `memory.free`, and counting it twice would refuse Sandboxes that
  fit.
- Among the GPUs that can take a Sandbox, the one with the most headroom does: spreading
  keeps Sandboxes away from GPUs other tenants keep busy, and from the growth of their jobs.
  The price is that a Sandbox that takes its GPU whole can be refused where packing the
  shared ones would have left a GPU empty; `[sandbox.docker] gpus` pins the GPUs a leaf may
  take, for a Host that wants some kept for whole-GPU Sandboxes.
- The margin, 4096 MiB by default, covers other tenants' jobs, which grow after they start:
  one on a shared Host of eight H100s grew by 4.2 GB within 10 s. It protects against
  growth, not arrivals: admission is a snapshot, and a tenant that starts later can fill the
  GPU anyway. A refusal is a capacity miss: "not now", which
  a Fleet Node answers so that the Sandbox may come back to it, not "never here".
- Under runc the watchdog kills one process, the largest on that GPU, so the memory others
  were admitted with comes back at once, and the episode goes on, as after the OOM killer
  took a process past a memory limit. Going past a share is the Sandbox's own doing: ending
  its episode as an environment error let an agent turn a failing episode into a rerun or
  an unscored one, and gave runc and gVisor different outcomes for the same thing.
- The kill runs in a helper container that joins the Sandbox's PID namespace, never in the
  Sandbox: an agent with `sudo` can replace the Sandbox's own Python, and so could make a
  kill run there a silent no-op. The watchdog re-checks the PID's container and start time
  on the Host and the helper the start time again in that namespace, so a reused PID is
  never killed; the process's name may change and does not count. A runc Sandbox cannot
  nest a PID namespace, so `NSpid`'s last field is its PID there.
- The kill is logged in the context of the Sandbox's latest command when the watchdog
  found the overrun, so it lands in its episode's execution trace, in the phase that ran
  it, rather than in the trace of whichever episode started the one watchdog task, or in
  the next phase, which may have begun by the time the helper's container is removed.
- Under gVisor the watchdog stops the whole Sandbox and its episode ends in an environment
  error: the Sentry is its one process, and memory past the limit means nvproxy's accounting
  failed, which is Orbit's failure, not the agent's.
- One watchdog task per Docker leaf of a process, which ends when it watches nothing,
  rather than one per Sandbox: each look reads the whole Host once.
- Polling, every 5 s: NVML has no event for memory use. A Sandbox's rows are compared with
  its share as they are: a share holds every CUDA context, and the driver's own memory for
  a context is in no row. The watchdog acts on several Sandboxes at once, and warns once per
  streak of failed looks rather than at every look.
- Managed memory is seen by neither the limit nor the watchdog (it appears in no process's
  row); admission sees it as memory no longer free.

## Writable storage

**Problem.** A Task's `storage_mb` is a disk in the Sandbox: `df` shows it, a write past it
fails with ENOSPC and the episode goes on. Docker gives a container no writable layer of a
fixed size.

**Decision.** Each Sandbox gets a disk in the volume `orbit-disk-<sandbox id>`, which one
script makes and sizes between `docker create` and `docker start` ([`disk.py`](disk.py))
and, under a rootful daemon, lays over its writable layer. Its volumes are on the same disk,
so `/` and every volume share one limit.
- Under a rootful daemon the disk is a sparse ext4 image on a loop device with direct I/O:
  buffered, the Sandbox's page cache is charged twice.
- Under a rootless daemon a `docker:gvisor` Sandbox's disk is a directory served by
  [ptq](../../../../../../../images/runtimes/gvisor/README.md#ptq), mounted in rootlesskit's
  namespaces where the daemon sees it, and its root and volumes are gVisor's own overlays
  whose file stores are on it
  ([Volumes of a rootless gVisor Sandbox](#volumes-of-a-rootless-gvisor-sandbox)).
- ptq moves into the container's cgroup once it starts: left in its own, it held the page
  cache of the Sandbox's files outside the Sandbox's limit. It then ends with the container,
  and nothing of it is bound over the container's layer, so Docker's removal never meets a
  dead FUSE mount.
- A Host with less than `HOST_RESERVE_MB` free refuses a new Sandbox, since its disk is
  sparse.
- Unmounting waits up to 30 minutes rather than going to the background: Linux 6.12's
  `inode_switch_wbs` worker can hold every unmount on the Host that long, and a background
  unmount would need a job that outlives Orbit.
- The disk records its layer before it is bound, so one a script died laying is unmounted,
  and one never laid is removed directly: removing a mounted disk's volume would delete its
  files.
- A commit counts what the disk holds over what it held once laid: what came from the image
  is the image's.
- Under a rootless daemon `docker:runc` is measured ([`storage.py`](storage.py)) by a helper
  that mounts its layer and volumes read-only, as often as its room left asks: on Linux 6.12 an
  overlay over a FUSE upper breaks `npm ci` and creates files about 5x slower, so a runc root
  gets no FUSE disk; revisit on Linux 6.14+.

## ptq's security

**Problem.** ptq serves a Sandbox's files from a directory of the Host as the daemon's
account, so a request it resolved wrongly would reach the Host's files.

**Decision.** ptq runs only in an unprivileged user namespace, whose limits on it the
[runtime's README](../../../../../../../images/runtimes/gvisor/README.md#ptq) lists, and its
directory changes only through its mount. Its patch of libfuse's `passthrough_hp`,
[`ptq.patch`](../../../../../../../images/runtimes/gvisor/ptq.patch), resolves each
request's one name, never `/`, `.` or `..`, against a descriptor inside the directory, where
upstream resolved an `O_TMPFILE`'s `/` from the Host's root; its header lists the rest.

## A Sandbox booted from a snapshot was held to its own writes alone

**Problem.** A container booted from a snapshot could write `storage_mb` over what the
snapshot held.

**Decision.** A commit labels the image `orbit.written` with what the Sandbox wrote, to its
layer and its volumes alike, plus what its own snapshot held, and a Sandbox booted from it
has that much less room.

## A Sandbox's layer took a minute to measure under fuse-overlayfs

**Problem.** `docker container inspect --size` took over a minute under fuse-overlayfs, so
snapshots failed and the storage watch never measured.

**Decision.** A meter container counts the blocks of the writable layer's upper directory
and the volumes with `du`, for the watch and a commit alike, and Docker's own count only
where a driver keeps no upper directory.

## A commit cut short could leave a snapshot no record names

**Problem.** A `docker commit` cancelled with its episode is killed with its CLI. Had the
daemon written the image by then, an `orbit-snapshot:<sandbox id>` image would be left that
no result or RunLock names.

**Background.** The daemon gives up a commit whose client is gone, and a commit of a
container removed meanwhile fails.

**Decision.** The Sandbox remembers that it was committing until the commit returns.
Destroying it, which every exit path does, then removes the container first, which fails any
commit still in the daemon, and then `orbit-snapshot:<sandbox id>` if the daemon had
finished it; a snapshot that was handed back is left to its owner. Nothing waits for the
daemon's commit: once the container is gone, only an image the daemon finished can remain.

## Volumes

**Problem.** A volume must reach every Sandbox its snapshot serves without a copy, no
Sandbox's writes may reach another's, and a commit keeps no volume.

**Decisions.**
- Each path is a stack of volume layers: a snapshot keeps the top one where it is, and a
  Sandbox booted from it mounts an overlay view of the stack under an empty layer of its
  own, which costs no time or disk however large the volume. A stack is copied into one
  layer before it reaches 60, as an overlay's options must fit in one page.
- A disk stays while a snapshot or a view stacks a layer of it, holding those layers alone:
  copying a layer off its disk cost a snapshot its size in time and in the Host's disk.
- Removing a Sandbox removes its layers that no snapshot, view or container uses, and each
  disk once it holds none.
- An engine's storage is copied rather than viewed: its own layers need whiteouts, which a
  view hides.
- A path is a volume only if it is a directory in the image with no link on its way: a link
  would mount it elsewhere than the image means.

## Volumes of a rootless gVisor Sandbox

**Problem.** A kernel overlay view whose upper was on the Sandbox's ptq disk held a
descriptor in ptq for every file it reached, and on Linux 6.12 a clone or `npm ci` in it
could fail or leave a damaged tree.

**Decision.** Every volume but an engine's storage is overlaid by gVisor itself
(`--overlay2=all`, limited to the volumes by Orbit's annotation), its file store on the
Sandbox's disk beside the root's, over the volume Docker fills or over a read-only view of
its layers. A snapshot exports each overlay's upper layer (Orbit's `runsc tar rootfs-upper
--mount`) into a layer of its own.
- gVisor's overlay rather than a kernel overlay over FUSE: ptq then serves a few file stores
  per Sandbox, not every file of a view, and nothing races in the Host's overlayfs.
- Orbit's gVisor reserves disk space in 4 MiB blocks: one `fallocate` per block keeps small
  files as fast as without reservations.
- An engine's storage is not overlaid: an inner engine needs a filesystem it can overlay and
  whiteout in itself.
- An upper layer is applied by the cluster's `worker.apply_upper`, as root in rootlesskit's
  namespaces, which see the Host's files, so it follows no link, gives a hard link no
  attributes and takes each entry only in a directory the archive named before it: tarfile's
  extraction followed an agent's hard link to its own symbolic link out of the volume.

## Snapshots of a rootless gVisor Sandbox's root

**Problem.** Under a rootless daemon a `docker:gvisor` Sandbox's root is gVisor's own
overlay, so `docker commit` keeps none of its files.

**Decision.** A snapshot stops the Sandbox's processes and pauses it, so that it keeps no
running state such as an X server's lock, and streams the overlay's upper layer
(`runsc tar rootfs-upper`) through a pipe, since an archive written in the Sandbox would be
charged to its memory. The applier above writes it into the writable layer of a
never-started container of the Sandbox's image, whose commit reads its whiteouts as
deletions; a chain past `MAX_LAYER_DEPTH` is flattened from a container of that commit for
the same reason. `orbit.written` is measured on the disk before the container stops, as ptq
ends with it.

## A gVisor sandbox at its pids limit exited whole

**Problem.** Started with `--pids-limit` alone, a gVisor sandbox whose processes reached the
limit ended entirely, with status 2 and none of its output kept, where under runc a fork
fails and the sandbox goes on.

**Background.** runsc applies the container's pids limit to its cgroup on the Host alone,
which counts the Sentry's, the gofer's and the stubs' tasks rather than the sandbox's; at
that limit the Sentry's Go runtime can start no thread and exits. The Sentry has a pids
controller of its own, at `/sys/fs/cgroup/pids` in the sandbox, unlimited from the start; a
limit written to its `pids.max` fails the next fork with `EAGAIN`, give or take a few dozen
tasks.

**Decision.** Once guestd answers, the Provider writes the Sandbox's limit to the Sentry's
`pids.max` as root (`gvisor.hold_tasks`), and starts the container with `--pids-limit`
three times that plus 1,024 (`gvisor.pids_limit`), so that the Sentry's is reached first;
the cluster Provider writes the same limit. Setting it from outside rather than patching
runsc to take the container's needs no new build on every Host. Root in the sandbox can
raise it; the Host's limit still holds.
