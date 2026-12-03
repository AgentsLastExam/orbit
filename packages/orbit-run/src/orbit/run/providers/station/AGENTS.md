# Station Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#station). This file
records what a Station, a machine the user keeps, forced on it, as measured on Ubuntu 22.04
and 24.04, Debian 12 and Fedora 45, with and without a desktop ([Linux](#linux)). Every
teardown step exists because a residue was measured without it; keep them all.

## Every Station

### A Lane is a fresh account, never a reset one

**Problem.** Lanes kept between Sandboxes and reset to a baseline leave whatever the reset
missed to the next agent, and a reset cannot know everything an agent touched.

**Decision.** Each Sandbox gets a new account with a random name, removed with everything it
owns when the Sandbox goes. Its uid is not handed out again before what its Lane left is
swept, so nothing one Lane left is a later one's.

### Lanes share the machine's network

**Problem.** Nothing seals one account's network apart from another's, and every Lane's
loopback is the machine's, so a tunnel at `127.0.0.1:7412` could serve one Lane at a time.

**Decision.** Only `open` Tasks run on a Station. Each Lane's Gateway listens at port 7412
of the Lane's own loopback address, `127.79.x.y`, which a kept Lane keeps for a later Run.
Another Lane reaching it gets nothing without the episode's token.

### Runs that share a machine

**Problem.** Several Runs may use one machine, and a Run can end without saying so.

**Decision.** Each Run registers a token and holds a shared lock on it in an SSH session for
as long as it runs; a token nobody holds, older than five minutes, is a Run that ended. A
Run's start and end remove such Runs' Lanes that were not kept.

### The framework stays installed

**Problem.** Installing at every Run's start and removing at its end cost each Run the
upload and the record, and a Run of another engine could not use a machine whose framework
was in use.

**Decision.** The framework stays between Runs. Each engine's is a version of its own below
`/opt/orbit-station`, which its Runs and Lanes record; a version none of them uses goes when
a Run begins. `orbit station uninstall` removes everything and puts the first install's
record back, refused while a Run or a Lane, kept ones included, uses the machine. What
system services write for Lanes after them is swept once no Lane is open, at each Run's end
and next start ([Linux](#what-the-sweep-restores)).

### Sandboxes queue on the machine

**Problem.** A Sandbox that gave up after a fixed wait failed its episode on a busy machine,
and Runs sharing a machine polled for room, so many small requests could keep a large one
waiting for ever.

**Decision.** As a Fleet's queued Sandbox and an Orchard's busy worker do, a request waits
for as long as it takes, in a first-come-first-served queue on the machine: a file per
request in the framework's state, created under the machine lock and held by the request's
own SSH session (`stationctl create`), so a request whose session or Run ended drops out
and never blocks the queue. Only the head may open a Lane. A request that can never fit the
machine is refused at selection; each wait is logged with its reason.

### Memory is measured

**Problem.** A fixed per-Lane overhead let Lanes open on a machine whose own programs
already used its memory, and overstated a small desktop. Swap is not memory a Task may count
on: the Host's swap never adds to a Task's memory, as Docker's `--memory-swap` equal to
`--memory` keeps it.

**Decision.** What a new Lane may have is the machine's physical memory less what its
programs outside Lanes use now and what the open Lanes hold, each its Task's memory and its
desktop's cost; with no Lane open, a Lane that fits the machine always opens, so a machine
that is already swapping still runs one. A desktop's cost is measured once a Lane's desktop
is drawn and before its agent starts, the most measured kept in the machine's state, the
system's default until then. CPUs are held by what Lanes declare.

### The disk

**Problem.** Lanes write to the machine's own filesystems, which nothing divides between
them; a quota needs the filesystem's support and its owner's setup.

**Decision.** `storage_mb` is not held. A Task whose `storage_mb` is more than the free
space of the Lanes' homes is refused; the allocation records that free space.

## Linux

### A Lane's uid

**Decision.** A Linux Lane's uid comes from systemd's dynamic-user range (61184 to 65519),
which `useradd` never hands out and journald logs into the system journal rather than a
per-uid file. Uids go round the range, skipping accounts and the Lanes not yet swept, since
a framework that stays installed outlives the range's 4,336 uids.

### A Lane's home is its own

**Problem.** Debian 12's `useradd` makes a home every account may read: one Lane listed
another's.

**Decision.** A Lane's home is made `0700` with its account.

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
AccountsService, faillock, linger, coredumps); and sudo's mail to root about its refused
`sudo`, which Debian 12's exim keeps queued, frozen, for good.

**Decision.** `stationctl teardown` expires and locks the account, `cgroup.kill`s its slice,
kills every process of its uid until none is left, then removes IPC, mounts, scheduled work
and its mail still queued (exim, Postfix), the login record, the account, every file its
uid or gid owns on a local filesystem (by descriptor, never following a link; a directory
holding another's file is left and reported), and the named records. Exim's paniclog lines
about that mail stay, as logs do, and Debian's daily exim run mails root about them.

### What the sweep restores

**Problem.** Some changes are not one Lane's: `useradd` and `userdel` rewrite `/etc/passwd-`
and the other backup copies; `systemctl set-property --runtime` creates
`/run/systemd/system.control`; at's job counter and the sparse `/var/log/lastlog` grow; the
desktop wakes system services over the system bus as root, outside the slice (measured:
`upower`, and `colord`, which created `/var/lib/colord`, `/var/cache/colord` and
`/etc/colord`); a Lane's crash leaves apport's lock (`/run/apport.lock`, Ubuntu 24.04)
though apport ignores a crash in another mount namespace; a Lane's crash reports start
whoopsie, which makes an id and whose path unit fails past its start limit. Deleting a
journal file journald has open makes it rotate every journal.

**Decision.** The record holds the account files' digests and backups, the loaded units and
their states, the names in the system's state directories, the counters and its time; it is
taken at the first install and again whenever a Run begins with no Lane open, so it is the
machine as its owner left it. Once no Lane is open the sweep stops the units a Lane's uid
woke (from the system bus's own log) and removes only what they created since, restarts
units that were active then and have failed since (one its owner stopped stays stopped),
restores the counters and backups when the account files themselves are back to their
recorded content, stops services a socket started since the record and slices made since
that hold nothing (measured on Fedora 45: `sssd-kcm`, which Kerberos clients reach, kept a
Lane's credential cache in `/var/lib/sss`; a Lane's crash left `systemd-coredump`'s slice)
and removes what their account made since, removes apport's and exim's locks where there
were none and nothing holds them,
deletes every Lane's per-uid journal file once (measured: journald keeps none for the
dynamic-user range), and reports anything else new without touching it.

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

### X11 where the machine has none

**Problem.** A server or a fresh cloud VM has no X session, often no `Xvfb`, and on Fedora
no `dbus-daemon`; Cua Driver needs `libX11`, `libXi` and `libxkbcommon`. Distributions' Xvfb
runs `xkbcomp` from a directory fixed at its build, so it cannot run from another.

**Decision.** On x86-64 the framework brings its own X11, from the framework image
`orbit-station-x11`, which CI publishes with the engine's version like `orbit-multinode-ssh`
and which Docker builds where it is not published yet: Xvfb built to run `xkbcomp` from its
`PATH`, xkbcomp, the XKB data, the window manager JWM with core fonts alone, dbus-daemon
without security modules, and the libraries all of these and Cua Driver need, built on
Ubuntu 22.04 so any glibc from 2.35 runs them. Pinned upstream downloads, as the framework's
Python and Cua Driver are, exist for none of these as a tree that runs from any directory.
Each piece the machine has is its own: a Lane runs the machine's desktop where it has one,
and JWM, with no menu, otherwise, where the agent starts programs from its shell. Cua Driver
takes the framework's libraries only where the machine lacks one of its own, since the
programs it starts inherit them.

### Memory and CPUs

**Problem.** A Lane's agent shares the machine's memory with its desktop and with the user's
own programs.

**Decision.** The Lane's slice holds `MemoryMax` of the Task's memory plus the desktop's
cost (512 MiB until measured: a full XFCE session took 0.40 to 0.48 GiB idle), `CPUQuota` of
its CPUs, `TasksMax` of `SANDBOX_PIDS_LIMIT`, and `MemorySwapMax=0`; guestd's scope has
`OOMPolicy=continue` where systemd gives a scope an OOM policy, as `init.scope` shows (253
on, and Debian 12's 252, which stopped a Lane's scope at its first OOM kill without it);
249, Ubuntu 22.04's, refuses the property and leaves a scope running. Measured: a process
past the limit was killed alone and the desktop, the Driver and guestd went on; four busy
loops were held to one CPU of a one-CPU Lane. Admission counts physical memory alone
(`MemTotal`, `MemAvailable`), and a Lane's use as its slice's memory less its file cache,
which `MemAvailable` counts as free too. guestd runs in the slice, so a watcher outside it
reads the slice's `memory.events`, as on Daytona, and a guestd lost after an OOM kill is
reported as one. What the desktop wakes over the system bus runs outside the slice and is
not limited.
