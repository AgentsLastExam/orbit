# Station Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#station). This file
records what a Station, a machine the user keeps, forced on it, as measured on Ubuntu 24.04
with XFCE ([Linux](#linux)) and on Windows Server 2022 with the Remote Desktop Session Host
role ([Windows](#windows)). Every teardown step exists because a residue was measured
without it; keep them all.

## Every Station

### A Lane is a fresh account, never a reset one

**Problem.** Lanes kept between Sandboxes and reset to a baseline leave whatever the reset
missed to the next agent, and a reset cannot know everything an agent touched.

**Decision.** Each Sandbox gets a new account with a random name, removed with everything it
owns when the Sandbox goes. Its uid, or SID on Windows, is never reused while the framework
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

## Windows

### The engine's paths are the machine's

**Problem.** Every Windows Sandbox has the framework's Python and Cua Driver at
`C:\ProgramData\Orbit`, which the agent's desktop tools and the episode name, its stages
below that, and Tasks write their result to `C:\logs\verifier`. Windows has no mount
namespace to give each Lane its own copies.

**Decision.** The framework lives at those paths, and each Lane stages in a root of its own
below it, which only SYSTEM and Administrators enter. Verification holds the machine's one
slot from emptying `C:\logs\verifier` until its result is read, and a Task that shows its
agent the stage that validates, at `C:\validation` for every Lane at once, is refused. The
framework's own commands in a Lane run with its profile, temporary and Python user
directories in the Lane's own, so a shared verifier's library and Task scripts' caches go
with the Lane rather than into SYSTEM's profile.

### A launcher service holds each Lane

**Problem.** guestd must run as SYSTEM in the Lane's desktop session (SYSTEM's token moved
there, which only SYSTEM may do), Cua Driver as the Lane (`WTSQueryUserToken`, SYSTEM only),
and both in job objects some process holds for as long as the Lane lives; an administrator's
SSH session ends with each command.

**Decision.** `stationctl.py`'s `service` mode is the service `OrbitStation`, LocalSystem
and demand start, reached over `\\.\pipe\orbit-station` by SYSTEM and Administrators alone;
it only starts, stops and serves Lanes' processes. Everything else, accounts, teardown and
the record, runs in the administrator's elevated session with the backup and restore
privileges. A service was measured to behave as a SYSTEM scheduled task did and is what
Windows offers for such a process; neither leaves anything once deleted.

### The desktop comes from the Host

**Problem.** A Windows Lane's desktop is a Remote Desktop session; Windows has no way to
start one for an account from the machine itself.

**Decision.** The Host signs each Lane in with FreeRDP 3 in an Xvfb of its own, in a
container on the Host's network, through the Lane's SSH session, which forwards port 3389:
nothing on the machine is opened to the network. The password, fresh for each Lane, reaches
the client on its input from a file only the Host's account reads. The session was drawn 10
to 15 s after the client started. The client reconnects after a dropped connection; a kept
Lane's session stays signed in, disconnected, and a later Run's client reconnects to it.

### An agent's commands stay its own and in its job

**Problem.** guestd as SYSTEM would hand the agent SYSTEM's environment, and
`CreateProcessWithTokenW` starts the agent's commands from the Secondary Logon service,
outside the Lane's job, and leaves that service running. Cua Driver answers only the account
it serves, and pipe names are the machine's.

**Decision.** guestd gives the agent's commands the Lane's own environment under the
request's, and starts them with `CreateProcessAsUserW`, which keeps them in its job, each
console program with a console of its own (measured: one attached to guestd's, SYSTEM's,
failed to read its own console buffer); the Task's variables and the Gateway travel with
each command. Its Driver client runs as the Lane. Each Lane's Driver serves on a pipe named
for it, which a file in the Lane's profile names for its agent's tools.

### Memory and CPUs

**Problem.** Windows has no per-account memory limit.

**Decision.** guestd's job holds the Task's memory plus 512 MiB (0.3 to 0.5 GiB measured
idle) and a hard cap of the Task's share of the CPUs, and the session's `explorer.exe` joins
it, so programs started from the desktop are held too: measured, an allocation past the
limit failed and guestd went on. Programs that Task Scheduler, WMI or another broker starts
for the Lane, and a login of its own over SSH with a key it trusts, run outside the job;
teardown ends them with every other process of its SID.

### Teardown and the Run's end

**Problem.** `DeleteProfileW` leaves much of a deleted account behind, each item measured:
keys and values named by its SID (BAM, Group Policy, Store, StateRepository, IdentityCRL,
UserManager, LogonUI's session data, AppX repair, SystemProtectedUserData), 24 hidden
firewall rules of its AppContainers, LogonUI's selected account, its account picture,
Windows Error Reporting's records of its processes Windows ended (some in a sign-in's first
second, before its session names its account), the per-session keys and the four devices
each Remote Desktop session makes, the desktop window manager's activity id of each session
number, the last sign-out's time, the display adapter key the first session since boot
makes, the lock screen's cached images, `PcaSvc` switched to automatic start, and `wlidsvc`,
which a sign-in starts, writing IdentityCRL entries about three minutes after the account is
gone. The Run's Python cannot remove its own directory while it runs.

**Decision.** Teardown ends the jobs, deletes the Lane's stored credentials as itself,
disables and signs the account out, ends its processes, waits for its hive to unload, then
removes each of these, Windows Error Reporting's records by the processes the launcher saw
of its SID ten times a second; a step that fails is reported and the next one runs. The
Run's end puts back what the record says, stops `wlidsvc` where it was not running, sweeps
the IdentityCRL entries of every torn-down Lane again, and leaves the empty framework
directory for the Host, which removes it once `stationctl` has ended. What Windows keeps on
its own stays, among it what its updaters install at a Lane's sign-in (measured: Edge
Update's logon task installed a newer WebView2 runtime and its firewall rules), as the
[guide](../../../../../../../docs/guides/station.md#what-stays) lists.

### Files reach the machine as a tar stream

**Problem.** A Windows SSH server need not serve SFTP (GCE's does not), and an encoded
PowerShell command line hides what runs.

**Decision.** The Host sends files as one tar stream on an SSH session's input, which
Windows' own `tar.exe` unpacks in the administrator's home, and PowerShell runs a script
with `-File`, which deletes itself as it starts. Every `stationctl` command line is checked
to hold nothing `cmd.exe`, the SSH server's shell, would read.
