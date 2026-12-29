# Orchard Provider: problems and decisions

How this Provider works is in the Providers [README](README.md#orchard), its sealing in
[Restricted networking](README.md#restricted-networking). This file records the problems
peculiar to it and what we decided.

## A macOS VM's network needs a filter outside the guest

**Problem.** Tart's default network, Virtualization.framework's NAT, has no per-VM filter
on the Mac, so a macOS Task could only be `open`.

**Background.** Tart's Softnet filters a VM's frames on the Mac, outside the guest, and
enforces its MAC and IPv4 identity; Softnet 0.25.0 matches protocols and ports, and Orchard
0.57.0's worker, with Tart 2.34.0 or later, changes a running VM's rules in place. Softnet
needs root on the Mac and macOS 26 or later, and sets the Mac's DHCP lease time to 600
seconds for every VM.

**Decision.** Restricted VMs boot on Softnet with every IPv4 address allowed, and sealing
and opening replace its rules (`set_softnet_policy`); provisioning refuses a restricted Task
on a Mac without Softnet.
- Softnet rather than `pf` on the Mac: `pf` rules keyed on a VM's address miss a guest root
  that changes or spoofs it, and nothing proves vmnet's bridge passes every frame through
  `pf`. Guest firewalls were ruled out, since the agent may be root.
- Softnet is set-user-ID, as Tart documents, not run through a sudoers rule as the framer
  is: Tart starts it by name from the worker's PATH. Any local account may run it, and it is
  one file per Mac, so every checkout on a Mac must pin the same release.
- The Provider declares `block`, `allowlist` and `blocklist` only where setup's Softnet is
  the worker's, so a Fleet does not place them on a Mac without it.

## A policy change strands Orchard's SSH connection

**Problem.** After a Softnet change, the next exec into the VM hung.

**Background.** The controller carries every exec session of a VM over one pooled SSH
connection, and Softnet clears its flow table when the rules change, so that connection's
packets are dropped without either end being told. In a macOS 26 guest `pgrep` and `pkill`
do not see `sshd-session` processes, though `ps` lists them.

**Decision.** Before a change, both guest sessions close and `end_exec_connection` stops the
`admin` account's `sshd-session` processes from inside, found with `ps`, while the old rules
still carry the close; the next session opens a new connection. The command waits 30 s
after it signals them, so an exit means the connection survived, and the change fails rather
than strand the next session.

## A worker may restart the VM instead of changing its rules

**Problem.** Orchard's worker stops and starts a VM when an in-place change fails, which
would hand the agent a fresh VM with none of the framework's processes, and Orchard records
no such restart.

**Decision.** A change fails when the VM's `running` condition reads false while it waits
for the worker, or when the guest's `kern.bootsessionuuid` differs afterwards.

## Softnet forgets idle connections

**Problem.** Softnet drops a connection the VM sent nothing on for five minutes, as a long
model call through the Gateway can be.

**Decision.** The in-VM Gateway relay, and guestd's egress relay toward the proxy, turn on
TCP keepalive after a minute of silence. Orchard's SSH connection into the VM needs none: a
sealed command silent for 400 seconds completed, and the next one ran at once.

## The macOS system proxy

**Problem.** Safari, Chrome and other CFNetwork clients take their proxy from the network
services' settings, which are the whole system's; `networksetup` sets them as root but
cannot remove a web proxy's server, only turn the proxy off.

**Decision.** guestd points every enabled network service's web and secure web proxies at
the relay and restores, by service, what still names it: a service turned off meanwhile is
left off, and a proxy the account never set comes back off, with the relay's address left
in it, unused. A proxy that required authentication comes back without it, since
`networksetup` sets one without credentials.

## A macOS VM's disk

**Problem.** macOS never grows its APFS container into a larger disk by itself, and a boot
holds up to 2.8 GB more by ready than framing measured.

**Decision.** Framing grows the image's disk and container once for the default
`storage_mb` and measures what the image holds; a VM's disk adds its `storage_mb`, the
reserve and 8 GiB, grows at start only beyond that, and fails if short at ready. The sparse
excess goes to the reserve, which guestd holds open, since APFS frees a closed file's
preallocated blocks. A snapshot records the MiB still in use over the image in
`/opt/orbit/storage.json`. A private APFS clone can delete inherited files, so its next save
applies both increases and decreases in usage, down to zero.

## macOS downloads updates by itself

**Problem.** macOS downloads updates and system data in the background, which took a VM's
disk and changed its system.

**Decision.** Framing writes `AutomaticDownload`, `ConfigDataInstall` and
`CriticalUpdateInstall` false in `/Library/Preferences/com.apple.SoftwareUpdate`: only they
stop the downloads. Checks for updates cannot be turned off: `softwareupdate --schedule off`
changes nothing, and macOS deletes the `AutomaticCheckEnabled` preference as a legacy
default.

## A macOS VM that runs out of its memory

**Problem.** Orbit cannot tell a macOS Sandbox lost to memory from one lost otherwise.

**Background.** Measured on a 16 GB Mac with a 4096 MiB VM (November 2026): macOS swaps to
the guest's own disk, so one process ran to 13.7 to 18.4 GiB before macOS killed it, and the
VM answered at once. Processes past both memory and free disk froze the guest: guestd, a new
SSH session and Tart's guest agent stopped answering while Orchard reported the VM running,
and the Host itself reached memory pressure after five minutes. Nothing outside the guest
records why: Orchard's VM log and the worker's log are empty, and Tart keeps no console.

**Decision.** None: a lost macOS Sandbox stays an environment error, which is retried, and
the shared conformance test of such a loss is skipped for Orchard. Pressure readings are no
evidence: a watcher in the guest saw high pressure and shrinking disk for 30 s before the
freeze, but pressure is no exhausted limit, and the readings stop with the guest.
