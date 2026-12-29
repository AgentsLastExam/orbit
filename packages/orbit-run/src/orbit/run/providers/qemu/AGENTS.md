# QEMU Provider: problems and decisions

How this Provider works is in the Providers [README](README.md#qemu). This file records
the problems peculiar to it and what we decided.

## Windows programs under `allowlist` take their proxy from WinINet

**Problem.** Under `allowlist` a Windows GUI Task reached none of its hosts: Chrome showed
`DNS_PROBE_FINISHED_NO_INTERNET`.

**Background.** Chrome, Edge and PowerShell 5.1's `Invoke-WebRequest` read the account's
WinINet settings, not `HTTPS_PROXY`. Pointed at the egress proxy, Chrome fails with
`ERR_PROXY_AUTH_UNSUPPORTED`: the proxy's 407 carries no challenge, WinINet settings hold no
credentials, and Chrome ignores credentials in manual proxy settings. Windows guestd runs
elevated as the agent's own account, in its session.

**Decision.** The [allowlist relay](../README.md#egress-relay): `guestd/egress.py` points
the default connection's WinINet settings at it with `InternetSetOptionW` and announces the
change, so a browser already running switches too. It reads the flags in their UI form,
since the plain flags lose automatic detection once detection has failed, as it does
offline, and written back would turn it off for good.
- A relay, not a Basic challenge from the proxy: a browser answers a challenge by asking
  whoever sits at the screen, which no unattended episode can do.
- What guestd changed is kept in `%ProgramData%\Orbit`, which only SYSTEM and
  Administrators may write, so a guestd the service restarts still gives the settings back.

## `curl.exe` fails its revocation check under `allowlist`

**Problem.** Windows' own `curl.exe` honors the proxy variables, yet every HTTPS request
fails with `CRYPT_E_REVOCATION_OFFLINE`: schannel fetches revocation lists and OCSP answers
over plain HTTP, which the CONNECT-only proxy does not carry.

**Decision.** Left to Tasks, which pass `--ssl-revoke-best-effort`: letting plain HTTP to
revocation endpoints through would widen every allowlist.

## A Linux build layer keeps the space its build freed

**Problem.** An overlay keeps every cluster the guest wrote after the file there is deleted,
so a Linux Task layer carried everything its `build.sh` wrote and removed.

**Decision.** `save_image` trims each filesystem of the stopped overlay offline in the VM
builder (`virt-sparsify --in-place`), as an NTFS layer's free clusters are discarded: it
needs nothing in the Task's base, and the method is part of a Linux build's builder
identity.

## A VM that runs out of its memory

This holds for Firecracker too, whose microVM boots in a runner as QEMU's VM does
([`runner.py`](../runner.py)).

**Problem.** In a Linux VM one process allocating past the Task's memory took guestd down
with it, and a VM that its processes, or a tmpfs, filled ended with nothing to say why: an
environment error, which is retried.

**Background.** The guest kernel's OOM killer ended only the allocator, but the commands
guestd starts are in its systemd unit, whose default `OOMPolicy=stop` then stopped guestd
too. The VM's whole memory is the Task's, so every OOM kill in it is the Sandbox's own, and
the kernel writes each to the serial console, which is the runner's log. A hypervisor killed
from outside, as the Host's OOM killer would, leaves no line there. Windows has no OOM
killer: an allocation past its commit limit fails in that process alone, and guestd goes on.

**Decision.** guestd's unit sets `OOMPolicy=continue`. When guestd's connection is lost, the
runner's transport ([`runner.py`](../runner.py)) reads the console since the guest booted
and raises `MemoryExhaustedError` if the kernel's OOM killer acted there.
- The console, not guestd: guestd may be the process killed, and a VM that ran out may
  never answer again.
- Any OOM kill since boot counts, for a cgroup's limit in the VM as well as for the VM's
  memory: guestd may die of the pressure rather than the kill. Root in the guest can write
  to the console or quiet it, which only hides an exhaustion behind a lost guest, as root
  ending guestd does.
- No evidence is sought on Windows: none was seen to lose its guest to memory.

## Volumes in a VM

**Problem.** A volume must be its own mount from the agent's first moment, as a container's
is, before the desktop session opens files in it, and a separate verifier of another image
must see it as the solver's snapshot keeps it, without a copy through the Host.

**Background.** guestd answers only after the display manager has started. Windows has no
union file system, and keeps offline a disk whose signature matches one online until it is
brought online with a new one.

**Decision.** On Linux, a boot unit ordered before guestd, the display manager and logins
mounts each volume as an overlay of the disk's own directory, under a layer on the same
disk; on Windows a volume stays a directory. A verifier that views a snapshot's volumes gets
the snapshot's disk hot-plugged once its guest is up ([Volumes in a
VM](README.md#volumes-in-a-vm)).
- A boot unit rather than guestd: guestd starts after the session would have opened the
  directory.
- The viewed disk is attached after boot, not at it: a copy of a bootable disk of the same
  image has the same partition identifiers, and Windows' boot manager booted the verifier
  from the copy. A Linux guest that finds its root by UUID or label is open to the same.
- A layer on the disk rather than a disk per volume: the snapshot keeps it with no file of
  its own, and `storage_mb` counts it.
- Windows keeps the directory rather than a mounted volume: a mount point there would need
  the image's content copied at every start, and Windows lets its owner remove a mount
  point, so it would not keep the path either.

## A VM's disk is made for what its image holds

**Decision.** Before boot the Provider makes a sparse overlay of `storage.disk_mb`: what the
root of the disk it boots from held as that was saved (`used_mb` in its layer record; a
base, without one, counts its whole size) and the room, `storage_mb` less what a snapshot
holds (`written_mb`), never smaller than that disk. The guest extends its root only where it
is short, and Orbit's reserve holds what the agent may not use. Sized by what is held, an
image's own free space, such as a build's 64 GiB, is counted once, and only the guest can
say what an image holds.

**Problem.** Rebasing a VM overlay copies clusters from the preceding snapshot, even if the
guest has deleted the files they held. Charging only growth between boot and save also kept
the deleted data in the next guest's quota.

**Decision.** After a rebase, trim the private overlay with the offline build tools before
recording its identity. Apply the guest's signed change in disk use to the inherited charge,
with a floor of zero. A smaller disk budget must cover the snapshot before a VM starts.

## A Host's disk that fills pauses its VMs

**Decision.** A Host whose filesystem has less than `HOST_RESERVE_MB` free refuses a new
Sandbox (`storage.check_host_room`): overlays are sparse, and the runner's QEMU pauses a VM
whose writes find the Host full (`paused (io-error)`), which Orbit sees as a lost guest.
