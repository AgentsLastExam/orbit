# Station Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#station). This file
records what a Station, a machine the user keeps, forced on it, as measured on Ubuntu 24.04
with XFCE ([Linux](#linux)). Every teardown step exists because a residue was measured
without it; keep them all.

## Every Station

### A Lane is a fresh account, never a reset one

**Problem.** Lanes kept between Sandboxes and reset to a baseline leave whatever the reset
missed to the next agent, and a reset cannot know everything an agent touched.

**Decision.** Each Sandbox gets a new account with a random name, removed with everything it
owns when the Sandbox goes. Its uid is never reused while the framework
is installed, so nothing one Lane left is a later one's.

### Lanes share the machine's network

**Problem.** Nothing seals one account's network apart from another's, and every Lane's
loopback is the machine's, so a tunnel at `127.0.0.1:7412` could serve one Lane at a time.

**Decision.** Only `open` Tasks run on a Station. Each Lane's Gateway listens at port 7412
of the Lane's own loopback address, `127.79.x.y`, which a kept Lane keeps for a later Run.
Another Lane reaching it gets nothing without the episode's token.

### Runs that share a machine

**Problem.** Several Runs may use one machine, and a Run can end without saying so.

**Decision.** Each Run registers a token and holds a shared lock on it in an SSH session for
as long as it runs; a token nobody holds, older than five minutes, is a Run that ended. The
last Run to end removes such Runs' Lanes that were not kept, and uninstalls once no Run and
no Lane is left. A Run of another engine never replaces a framework in use.

### The disk

**Problem.** Lanes write to the machine's own filesystems, which nothing divides between
them; a quota needs the filesystem's support and its owner's setup.

**Decision.** `storage_mb` is not held. A Task whose `storage_mb` is more than the free
space of the Lanes' homes is refused; the allocation records that free space.

## Linux

### A Lane's uid

**Decision.** A Linux Lane's uid comes from systemd's dynamic-user range (61184 up), which
`useradd` never hands out and journald logs into the system journal rather than a per-uid
file.

### The account is expired at once

**Problem.** An agent with a shell reached `crontab`, `at`, a login of its own over SSH with
a key it added (which starts a logind user and its systemd user manager outside the Lane's
slice), lingering, and `sudo` through any grant the machine has.

**Decision.** `usermod --expiredate 1` at creation: PAM refuses the account in sshd, cron,
at, su and sudo; guestd only changes the uid, so the agent's commands still run. Measured: a
`NOPASSWD` sudoers grant is refused ("account validation failure") unless the machine also
sets `!pam_acct_mgmt`, so `[agent].sudo` is refused at selection rather than half-given.

### Teardown order

**Problem.** Each of these outlived a removed account in a measurement: processes forked
after a kill began; System V IPC (logind's `RemoveIPC` acts on logind users only, and a Lane
is none); the desktop's document portal (FUSE at `$XDG_RUNTIME_DIR/doc`), which keeps the
home from being removed; crontab and at spool files; the `lastlog` record; files in `/tmp`,
`/var/tmp`, `/dev/shm`, `/run/lock`, `/var/crash` (apport's reports of the Lane's crashes)
and `/var/metrics`; root-owned records named after it (`/var/lib/sudo/lectured`,
AccountsService, faillock, linger, coredumps).

**Decision.** `stationctl teardown` expires and locks the account, `cgroup.kill`s its slice,
kills every process of its uid until none is left, then removes IPC, mounts, scheduled work,
the login record, the account, every file its uid or gid owns on a local filesystem (by
descriptor, never following a link; a directory holding another's file is left and
reported), and the named records.

### What the Run's end restores

**Problem.** Some changes are not one Lane's: `useradd` and `userdel` rewrite `/etc/passwd-`
and the other backup copies; `systemctl set-property --runtime` creates
`/run/systemd/system.control`; at's job counter and the sparse `/var/log/lastlog` grow; the
desktop wakes system services over the system bus as root, outside the slice (measured:
`upower`, and `colord`, which created `/var/lib/colord`, `/var/cache/colord` and
`/etc/colord`); a Lane's crash leaves apport's lock (`/run/apport.lock`, Ubuntu 24.04)
though apport ignores a crash in another mount namespace; a Lane's crash reports start
whoopsie, which makes an id and whose path unit fails past its start limit. Deleting a
journal file journald has open makes it rotate every journal.

**Decision.** `install` records the account files' digests and backups, the loaded units and
their states, the names in the system's state directories, the counters and the install
time. `uninstall` stops the units a Lane's uid woke (from the system bus's own log) and
removes only what they created since, restarts units that were active, restores the counters
and backups when the account files themselves are back to their recorded content, removes
apport's lock where there was none and no apport holds it, deletes every Lane's per-uid
journal file once (measured: journald keeps none for the dynamic-user range), and reports
anything else new without touching it.

### The engine's fixed paths are per Lane

**Problem.** The episode writes `/opt/orbit` (the stages), `/logs/verifier` (Harbor's
verifier directory, which Tasks' scripts name) and `/opt/validation` on every Linux Sandbox,
and a shared verifier's library goes into the package directory of the machine's own Python
3.12 or, without one, the framework's. Measured: a Run left `orbit_verify` and
`fastjsonschema` in `/usr/local/lib/python3.12/dist-packages`, and Lanes running at once
would share and overwrite all of these.

**Decision.** Each Lane has one mount namespace, held by the unit `orbit-<id>-ns.service` in
its slice and entered by every guestd session (`nsenter`). There those three paths are bind
mounts of the Lane's own directories, and `/opt/orbit-python` and each Python package
directory the install found overlays whose upper directory is the Lane's. One namespace, not
one per session, since an overlay's upper directory serves one mount at a time. The install
makes missing mountpoints as empty directories and the uninstall removes them; the Lane's
directories go with the Lane.

### The Lane's Cua Driver is in its home

**Problem.** guestd's default socket, `/tmp/orbit-cua-driver.sock`, is any account's to
plant, and the agent's `cua-desktop` tools run under a CLI that may pass them only `HOME`
and `PATH` (Codex does).

**Decision.** guestd starts the Driver as the Lane at `~/.orbit/run/cua-driver.sock`, with
its log beside it, both named in guestd's environment and opened as the Lane. The tools find
a socket of their own account's there, and the Driver on `PATH`, which includes the
framework's `bin/`. Cross-Lane probes measured every other Lane's display (with its own
cookie and none), home and Driver socket refused.

### The desktop

**Problem.** Without a display manager, `light-locker` crashes at every session start (a
crash report each time), and a screen locker would lock a Lane nobody can unlock. A running
window manager is not a drawn desktop: the session was up after 5.5 to 6.3 s and drawn after
10.4 to 12.3 s.

**Decision.** Orbit starts `Xvfb` with a cookie only the Lane holds, a session bus of its
own, and the machine's first X session through `/etc/X11/Xsession`, as a display manager
would, with the known screen lockers hidden in the Lane's own autostart. The Sandbox is
ready once a capture shows more than one colour.

### Memory and CPUs

**Problem.** A Lane's agent shares the machine's memory with its desktop and with the user's
own programs.

**Decision.** The Lane's slice holds `MemoryMax` of the Task's memory plus 512 MiB for the
session (measured 0.40 to 0.48 GiB idle), `CPUQuota` of its CPUs, `TasksMax` of
`SANDBOX_PIDS_LIMIT`, no swap; guestd's scope has `OOMPolicy=continue`. Measured: a process
past the limit was killed alone and the desktop, the Driver and guestd went on; four busy
loops were held to one CPU of a one-CPU Lane. Admission adds the same overhead. guestd runs
in the slice, so a watcher outside it reads the slice's `memory.events`, as on Daytona, and
a guestd lost after an OOM kill is reported as one. What the desktop wakes over the system
bus runs outside the slice and is not limited.
