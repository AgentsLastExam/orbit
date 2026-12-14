# Station Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#station). This file
records what a Station, a machine the user keeps, forced on it, as measured on Ubuntu 22.04
and 24.04, Debian 12 and Fedora 45, with and without a desktop ([Linux](#linux)), on
Windows Server 2022 with the Remote Desktop Session Host role and Windows 10 Pro
([Windows](#windows)), and on macOS 27.0 and 27.2 on Apple silicon ([macOS](#macos)). Every
teardown step exists because a residue was measured without it; keep them all.

## Every Station

### A Lane is a fresh account, but on a Mac

**Problem.** Lanes kept between Sandboxes and reset to a baseline leave whatever the reset
missed to the next agent, and a reset cannot know everything an agent touched.

**Decision.** On Linux and Windows each Sandbox gets a new account with a random name, removed
with everything it owns when the Sandbox goes. Its uid, or SID on Windows, is not handed out
again before what its Lane left is swept, so nothing one Lane left is a later one's. A Mac
keeps its Lane accounts and puts each back after its Sandbox, since making and deleting
accounts broke macOS ([macOS](#a-lane-account-is-kept-and-put-back)).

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
`/opt/orbit-station`, or `C:\ProgramData\Orbit` on Windows, which its Runs and Lanes record;
a version none of them uses goes when a Run begins. `orbit station uninstall` removes
everything and puts the first install's record back, refused while a Run or a Lane, kept
ones included, uses the machine. What system services write for Lanes after them is swept
once no Lane is open, at each Run's end and next start ([Linux](#what-the-sweep-restores),
[Windows](#teardown-the-sweep-and-the-uninstall),
[macOS](#teardown-the-sweep-and-the-uninstall-1)).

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

## Windows

### The engine's paths are the machine's

**Problem.** Every Windows Sandbox has the framework's Python and Cua Driver at
`C:\ProgramData\Orbit\python` and `cua-driver`, which the agent's desktop tools, its CLIs'
helpers and the episode name, its stages below `C:\ProgramData\Orbit`, and Tasks write their
result to `C:\logs\verifier`. Windows has no mount namespace to give each Lane its own copies.

**Decision.** Each version's Python and Cua Driver are its own, and those two paths are
junctions to the version of the latest Run to begin: what Orbit starts in a Lane runs from
its own version, and an older engine's agent tools meanwhile run on the newer Python and
Driver client. Each Lane stages in a root of its own below the machine's directory, which
only SYSTEM and Administrators enter. Verification holds the machine's one slot from
emptying `C:\logs\verifier` until its result is read, and a Task that shows its agent the
stage that validates, at `C:\validation` for every Lane at once, is refused. The framework's
own commands in a Lane run with its profile, temporary and Python user directories in the
Lane's own, so a shared verifier's library and Task scripts' caches go with the Lane rather
than into SYSTEM's profile.

### A launcher service holds each Lane

**Problem.** guestd must run as SYSTEM in the Lane's desktop session (SYSTEM's token moved
there, which only SYSTEM may do), Cua Driver as the Lane (`WTSQueryUserToken`, SYSTEM only),
and both in job objects some process holds for as long as the Lane lives; an administrator's
SSH session ends with each command.

**Decision.** `stationctl.py`'s `service` mode is each version's service
`OrbitStation-<version>`, LocalSystem and demand start, reached over
`\\.\pipe\orbit-station-<version>` by SYSTEM and Administrators alone, so a version's Lanes
live and go with its own; it only starts, stops and serves Lanes' processes. Everything
else, accounts, teardown and the record, runs in the administrator's elevated session with
the backup and restore privileges. A service was measured to behave as a SYSTEM scheduled
task did and is what Windows offers for such a process; neither leaves anything once
deleted.

### The desktop comes from the Host

**Problem.** A Windows Lane's desktop is a Remote Desktop session; Windows has no way to
start one for an account from the machine itself.

**Decision.** The Host signs each Lane in with FreeRDP 3 in an Xvfb of its own, in a
container on the Host's network, through the Lane's SSH session, which forwards port 3389:
nothing on the machine is opened to the network. The password, fresh for each Lane, reaches
the client on its input from a file only the Host's account reads. The session was drawn 10
to 15 s after the client started. The client reconnects after a dropped connection; a kept
Lane's session stays signed in, disconnected, and a later Run's client reconnects to it.

### Remote Desktop is the framework's to turn on

**Problem.** A Lane's desktop needs Remote Desktop, which a machine may have off, and turning
it on opens its port to the network wherever the machine's firewall rules allow it, as
Windows Server's built-in ones do (measured on Windows Server 2022, where installing the
Session Host role also turns it on). Windows 10 22H2, which had it off since it started,
started the service once it was turned on but never its listener: Local Session Manager
logged access denied (event 17) until the machine restarted.

**Decision.** The first install records Remote Desktop's setting and services, and each Run
turns it on where it is off; it stays on with the framework, and the uninstall puts back the
setting and stops the services that did not run. The firewall does not filter loopback, the
Lanes' SSH sessions' way in (measured: a connection through an SSH tunnel passed a rule that
blocked the port), so where Orbit turned Remote Desktop on, rules of its own block port 3389,
TCP and UDP, from the network. A Run whose listener does not open within a minute fails at
preflight, saying to restart the machine once.

### One Lane on a client edition

**Problem.** Windows 10 and 11 sign one account in at a time; Home has no Remote Desktop
server. A sign-in while another account's session is active asks, in the signing-in session,
whether to disconnect it, which nobody answers there (measured: the Lane was signed out after
30 s). Once Windows 10 disconnected a session, its SSH server answered no new connection for
about half a minute (measured).

**Decision.** `capacity` is one on a client edition, two on Windows Server without the
Session Host role, unlimited with it; Home is refused by name. On a client edition
`stationctl start` disconnects another account's active session, as the console's, before
the Host's client signs the Lane in, and runs in an SSH session connected before then. The
preflight's log names the console's account where one is signed in.

### Git Bash is the framework's

**Problem.** CLIs launch through Git Bash, which a Windows image has at Git for Windows' own
path; a machine need not have it, and without it the agent's install failed with "no agent
program builds for windows/?".

**Decision.** Each version brings Git for Windows' portable release, pinned by version and
digest; its minimal one, MinGit, has no Bash. It is a 7-Zip archive that unpacks itself,
which Python's library cannot read, so the machine unpacks it into the version (27 s on
Windows Server 2022). CLIs launch through its Git Bash, which the Lane's Sandbox names
(`Sandbox.git_bash`), and its `cmd` directory ends each Lane's own `Path`, as Git's installer
puts it on the machine's, whatever Git the machine has of its own.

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

**Decision.** guestd's job holds the Task's memory plus the desktop's cost and a hard cap of
the Task's share of the CPUs, and the session's `explorer.exe` joins it, so programs started
from the desktop are held too: measured, an allocation past the limit failed and guestd went
on. The job limits what its processes commit, so the page file never adds to a Lane's
memory: measured, memory a process held counted after it was paged out. The desktop's cost
is the commit of the Lane's processes, its session's included, once its desktop is drawn:
512 MiB until measured, 183 to 192 MiB on Windows Server 2022 and 439 to 489 MiB on Windows
10 Pro. Admission counts physical memory: what is in use (`GlobalMemoryStatusEx`) less the
private working sets of each Lane's processes and of every process in its sessions. Programs
that Task Scheduler, WMI or another broker starts for the Lane, and a login of its own over
SSH with a key it trusts, run outside the job; teardown ends them with every other process
of its SID.

### Teardown, the sweep and the uninstall

**Problem.** `DeleteProfileW` leaves much of a deleted account behind, each item measured:
keys and values named by its SID (BAM, Group Policy, Store, StateRepository, IdentityCRL,
UserManager, LogonUI's session data, AppX repair, SystemProtectedUserData, Edge Update's
default-browser record, and on Windows 10 Windows Search's index of its files, its apps'
deployment state and the record of the OneDrive its first sign-in installs), 24 hidden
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
of its SID ten times a second; a step that fails is reported and the next one runs. Once no
Lane is open, at each Run's end and the next one's start, the sweep puts back what the
record says of LogonUI, service start types, per-session values and devices and the lock
screen's cache, stops `wlidsvc` where it was not running, removes what it cached since the
record (on Windows 10 also for the console's account, while a Lane's sign-in had it running)
and again what Windows wrote by SID of Lanes torn down within ten minutes; a Run that begins
with no Lane open records the machine again. The uninstall also deletes every version's
launcher, puts back Remote Desktop and removes `C:\logs` where the machine had none, and
leaves the empty framework directory for the Host, which removes it once `stationctl` has
ended. What Windows keeps on its own stays, among it what its updaters install at a Lane's
sign-in (measured: Edge Update's logon task installed a newer WebView2 runtime and its
firewall rules), as the [guide](../../../../../../../docs/guides/station.md#what-stays)
lists.

### Files reach the machine as a tar stream

**Problem.** A Windows SSH server need not serve SFTP (GCE's does not), and an encoded
PowerShell command line hides what runs.

**Decision.** The Host sends files as one tar stream on an SSH session's input, which
Windows' own `tar.exe` unpacks in the administrator's home, and PowerShell runs a script
with `-File`, which deletes itself as it starts. Every `stationctl` command line is checked
to hold nothing `cmd.exe`, the SSH server's shell, would read.

## macOS

### A Lane is a login session of its own, which Screen Sharing opens

**Problem.** A Lane needs a desktop of its own beside the console's, without taking the
console's display, keyboard or mouse from its owner.

**Background.** Screen Sharing (RFB 3.889) lets a client signed in as an account other than
the console's select a separate session of that account, with its own virtual display,
clipboard and focus. Measured: the session stays drawn and driven with no client connected;
the first connection after `screensharingd` starts shows only black until it reconnects; one
made as it exits, ten seconds after its last viewer left, is never answered; on 27.2, in 3
of about 90 sign-ins, the new session's `ScreensharingAgent` refused the server's messages
("not the registered screensharingd") and the session showed nothing, while the account's
next session did; a first login took 58 to 79 s, and several at once loaded a 16 GB Mac past
a load of 250.

**Decision.** `guestd/screen.py`, as root on the Mac, signs the Lane in at `127.0.0.1:5900`,
connecting again where the server sends no version within 15 s and while it shows black, one
sign-in at a time (a lock in the framework's state).
Setup Assistant shows at an account's first login whatever its preferences say, and ending
it ends the login, so `screen.py` clicks through it at fixed offsets in points from the
screen's centre once its page has settled, in up to three rounds, and saves the last screen
where it fails. A Lane account's later sign-ins took 4 to 6 s, with no Setup Assistant. A
Lane whose session shows nothing is logged out, its account kept, and signed in once more.

### Screen Sharing is the framework's to turn on

**Problem.** Lanes need Screen Sharing on, and a machine whose owner never turned it on
should still serve them with nothing prepared but SSH.

**Background.** System Settings turns it on by enabling the job `com.apple.screensharing` in
launchd's record of system jobs, whose definition says `Disabled`. Measured on macOS 27 with
SIP on: root over SSH turned it off (`launchctl disable`, `bootout`) and on again
(`launchctl enable`, `bootstrap`), port 5900 served again at once, and a Lane signed in
through it; where it admits only some users, the group `com.apple.access_screensharing`
names them.

**Decision.** Each Run's beginning turns Screen Sharing on where it is off, and the first
install records whether it was; the uninstall turns it off again where it was off. It stays
on with the framework, as the Lanes need it. A Lane account joins the group where it exists
and needs nothing where it does not.

### The desktop goes through Screen Sharing, not Cua Driver

**Problem.** In a Lane, Cua Driver's input either reaches the console or is refused.

**Background.** Cua Driver 0.38.0, measured and read in its source: desktop-scope input and
`delivery_mode: foreground` clicks and keys post to the global HID tap, which from a session
off the console reaches the console's; its window-targeted background routes refuse, since
accessibility sees no windows in a Screen Sharing session (`ax_window_unresolved`); and it
needs Accessibility and Screen Recording, which SIP leaves to System Settings alone. Screen
Sharing's own input, from a connection that selected the Lane's session, reaches that
session alone and needs no grant: clicks, keys with Command, and typing of characters of
Unicode's Basic Multilingual Plane as keysyms.

**Decision.** The Lane's screen relay (`screen.py`) keeps one connection and serves root and
the Lane's processes over a socket in the Lane's directory, linked from
`~/.orbit/run/screen.sock`; each end checks the other's peer credentials. `gui.py` routes
every capture, key and click there, so guestd and the agent's `cua-desktop` tools use it
alike. The Lane account's random password stays in the framework's state, and in the Lane's
directory, for root alone, so nothing but the relay, which selects the Lane's own session, can
sign in as the Lane. Characters beyond the
Basic Multilingual Plane, such as emoji, are not typed.

### guestd runs in the Lane's login session

**Problem.** guestd started over SSH with plain sudo ran the agent's `open -a TextEdit` in
the administrator's launchd domain, and the app came up in the console's session.

**Decision.** guestd runs as root through `launchctl asuser <uid>`, so every program it
starts belongs to the Lane's session.

### One display size

**Problem.** On macOS 27.2 no Lane opened: Setup Assistant never ended.

**Background.** Screen Sharing gives a session of its own a display of 1920x1080 points, which
macOS 27.0 draws at a scale of 1 and 27.2 at 2, a 3840x2160 screen; CoreGraphics lists no
other mode, and the server closes a connection that sends `SetDesktopSize` or a request to
scale. Its input reached the session on both, but `screen.py`'s clicks, at its pixels' offsets
from the centre, fell half as far out on 27.2 and missed every button. On 27.2 Screen Sharing
also dropped the input of 0.25 to 2.0 s after a connection selected its session.

**Decision.** The relay serves the Lane at 1920x1080 whatever the scale: a capture keeps
every other pixel each way and a point is doubled, so Setup Assistant's offsets and the
agent's screen are the same on both. No input goes in the first 3 s of a connection.
Preflight and `create` refuse a Run of another resolution before any Lane is made, saying
what to set.

### The engine's paths are the machine's

**Problem.** As on Windows, a Mac has no mount namespace to give each Lane the paths the
episode writes on every macOS Sandbox, and Tasks write their result to the verifier
directory `/opt/orbit/logs/verifier`.

**Decision.** As on Windows: each Lane stages in a root of its own below the machine's
directory, which only root enters; verifications take turns in the machine's one verifier
directory, whose parents the install makes where absent; and a Task that shows its agent the
stage that validates is refused.

### The framework's Python is the only one the framework runs

**Problem.** The engine names the framework's Python at `/opt/orbit-python` and takes
`python3` from `PATH` for verification; on a Mac without the Command Line Tools
`/usr/bin/python3` is a stub that offers to install them.

**Decision.** `/opt/orbit-python` is a link, made where nothing is there, to the Python of
the version of the latest Run to begin, as Windows' paths are: another engine's Lanes' tools
meanwhile run on it. Each Lane has an APFS clone of it (`cp -c`, no data copied) first on
the framework's `PATH` and on no agent's, so verification adds its library to the Lane's own
Python, which no other Lane sees.

### Memory and CPUs

**Problem.** macOS limits no account's memory or CPUs, and a Lane's session took 2.5 to
3.6 GB of physical footprint idle. macOS compresses memory before it swaps, so what its
programs use shrinks as a Lane's session grows: on a 16 GB Mac whose other programs used
11.3 GiB, Activity Monitor's Memory Used was 8.5 to 10.4 GiB with a Lane's session of 3.3
to 3.5 GiB open beside them.

**Decision.** What the Mac's programs use is its memory in use as Activity Monitor counts
Memory Used (anonymous pages less purgeable ones, wired pages and the compressor's), which
leaves out file cache as `MemAvailable` does on Linux, less the physical footprint of the
Lanes' processes. Since compression makes that a measure of the moment, no Lane opens beside
another while macOS reports warn or critical memory pressure. A Lane's desktop costs what
`stationctl measure` took of its uid's footprint once it signed in, 3.1 to 3.3 GiB at a
first login, the most kept; 3.5 GiB until then. A watch as root reads the physical
footprint of the Lane's processes every second and, past the Task's memory and the cost
admission held, ends the largest, preferring one begun since the Lane opened and never its
login window; a guestd lost then is reported as lost to memory. It counts every process of
the Lane's uid, whatever started it: a cron job, or an SSH login of its own key where
Remote Login admits every user. CPUs are not limited.

### The Gateway's address is an alias of `lo0`

**Decision.** macOS routes a Lane's own loopback address only as an alias of `lo0`, made
with the Lane and removed with it.

### A Lane's key bag goes with its logout

**Problem.** A Mac panicked in its Secure Enclave ("SEP Panic … sks") at a Lane's first login,
with the key bags of 42 removed Lanes loaded since it started.

**Background.** The key store holds a user key bag for each login session until that
session's loginwindow logs out (`MKBKeyBagUnload`); `aks_get_lock_state(-uid)` answers
`0xe00002f0` once it holds none. Measured: `launchctl bootout`, killing the uid's processes,
`sysadminctl -deleteUser` and `dscl . -delete` left the bag loaded until the Mac restarted,
`aks_unload_bag(-uid)` is refused, and a later account of the same uid took the bag over. The
Apple event `aevt/rlgo` (Log Out without asking) sent to the Lane's own loginwindow logged
its session out in about a second and unloaded the bag, an unsaved TextEdit document open; a
loginwindow still at Setup Assistant answers it -1708. `launchctl reboot logout`, a fast
logout of its caller's session, unloaded the bag of a session at Setup Assistant but not of
one at its desktop.

**Decision.** Teardown, once the relay is stopped, sends the event as the Lane from the Lane's
own session (`launchctl asuser`), addressed to the Lane's loginwindow by process, refused
unless the sender's audit session is the one launchd gives `gui/<uid>` and that loginwindow,
and no other loginwindow's; where it is not handled, or the loginwindow is still there after
a minute, `launchctl reboot logout` from the same place. It then reads `aks_get_lock_state(-uid)`
and nothing else of the key store: no unload, and never the handle of the caller's own session
(-3), which outside the Lane's session is the console's. A bag left loaded is recorded for
the boot (`kern.boottime`), the first time in a boot also every Lane uid without an account
that holds one; such an account serves no later Lane and no new account takes the uid, and
with 20 recorded, about half of what panicked, `create` refuses at once, saying to restart
the Mac: only a restart frees them, so a queued request would wait for ever and hold up the
queue behind it.

### A Lane account is kept and put back

**Problem.** Making an account for each Sandbox and deleting it afterwards broke macOS three
ways, measured on 27.0 and 27.2: key bags of sessions that were ended rather than logged out
stayed loaded until a restart, and 42 of them panicked the Secure Enclave; CoreMediaIO's
register assistant (`com.apple.cmio.registerassistantservice`) waited for good on a query it
made for the deleted account's processes, after which every later Lane's screen was black
until it restarted; and containermanagerd left deleted accounts' containers in its
`Dead/deleting.*` directories.

**Background.** The assistant answers the session services of each login (`replayd`,
`universalaccessd`, `screensharingd` and others) one request at a time, each with a container
query for the requesting process's account. A query for an account that no longer exists is
never answered, and its log says nothing. Measured: requests of deleted Lanes stayed queued
across restarts of the assistant, which blocked at the first of them each time; making an
account of that uid again answered it within seconds and let the queue drain; deleting an
account none of whose requests was pending left the assistant answering. `sysadminctl
-deleteUser` ends an account's background domain itself.

**Decision.** A Mac keeps its Lane accounts, standard accounts of random names, made at their
first need, at most as many as the Lanes it may open, and removed only by `orbit station
uninstall`. A Lane takes the free account used longest ago (`stationctl.claim_macos`), and
an account counts in admission only while it serves a Lane. Each Sandbox signs the account
in, and its teardown logs it out ([its key bag](#a-lanes-key-bag-goes-with-its-logout)), ends
what its agent left running ([the rule](#what-an-agent-left-running)) and puts the account
back as its baseline ([the baseline](#an-accounts-baseline)); nothing deletes the account or
ends the daemons of its background domain in between. An account whose session did not log
out, or whose key bag stayed loaded, serves no later Lane, and another may take its place. A
new account takes no uid an earlier account left temporary folders of, which SIP keeps and the
new account would own, and whose containers containermanagerd moved to its Dead directory at
the next first login (measured).

### An account's baseline

**Problem.** A Lane account's next Sandbox must find nothing of the last one, while macOS's
daemons of its background domain stay: after a logout 19 to 23 of them (`cfprefsd`, `lsd`,
`secd`, `trustd`, `containermanagerd`, `distnoted` and the like) ran on for as long as
measured, 15 to 35 minutes, until the account's next login or its removal, while the
session's apps and helpers ended within 40 s.

**Background.** Measured: after a first login the home held about 22,000 entries; root may not
read some of them (Group Containers' caches of Apple's own apps, and folders below
`/private/var/folders` that macOS protects), so a whole-directory `clonefile` fails, and so
would deleting them. `cfprefsd` served no preference whose file had gone. Forgetting the
account in loginwindow's recent and first-login records brought no Setup Assistant back.
launchd keeps an account's service overrides in its own table while the background domain
lives: it did not reread its file of them, edited, and offers no way to drop an entry.

**Decision.** The account's first Lane signs it in once, clicks through Setup Assistant, logs
it out, waits until none of its processes ended for 10 s, and records the baseline: each
entry of the home described (kind, mode, owner, flags, size, modified and changed times), an
APFS clone of the home (`cp -c -R -p`, ACLs, flags and extended attributes kept, no link
followed), the entries of its own temporary folders (`getconf DARWIN_USER_DIR`'s parent) and
launchd's overrides of its services; what root may not read is left out. After each Sandbox,
once the session's processes ended, the home is put back in place, a link never followed:
what the baseline lacks goes, what it has comes back from the clone where the entry is missing
or its changed time, which only the kernel sets, moved, and a directory's owner, mode, flags,
ACL and extended attributes become the baseline's; the temporary folders lose what they
gained; overrides go back to the baseline's states, one it lacks to enabled; and what the uid
owns elsewhere on the Data volume goes (the uid sweep, below). What macOS keeps even from root
then stays and is passed over from then on: the agent cannot write it either. The planted
leftovers of the suite (files in the home, Desktop, `TMPDIR`, `/tmp` and `/Users/Shared`, a
launch agent, detached processes, a crontab, a keychain item, preferences of its own and of an
Apple domain) were checked from the account's next Sandbox.

### What an agent left running

**Problem.** After a logout, an account's processes are the background domain's daemons, which
must stay, and whatever its agent started that survived the session: measured, `nohup` and
`setsid` processes and cron's jobs did, while apps and launch agents of its session ended.

**Background.** Measured: every process macOS left ran a program from the system volume's
daemon and framework directories (`/System`, `/usr/libexec`, `/usr/sbin`, `/Library/Apple`),
started by launchd or by another of macOS's programs, as launchd's record of each process's
responsible program shows; the agent's ran from `/bin` and `/usr/bin` or anywhere else, and
answered to the SSH server, by which guestd runs its commands, or to cron. A copy of a system
program in the home was killed at its start.

**Decision.** Teardown removes the crontab and at jobs, then kills, until none is left, each
process of the uid whose program or responsible program is outside those directories (a path
below `/System/Volumes/Data` is the Data volume's), or whose responsible program is the SSH
server, cron or at (`stationctl.agent_processes`). Measured: ending them left the register
assistant answering.

### Teardown, the sweep and the uninstall

**Problem.** Each of these outlived a deleted account in a measurement: launchd's
`disabled.<uid>.plist`, loginwindow's recent-user and first-login entries, last-user name and
session count, `/dev/console` owned by the deleted uid, an open `console` login record,
`/private/tmp/.AppleMiniSetupDidRun`, `at`'s job counter and lock, about 900 files across the
Data volume (`/private/var/folders`, `/private/var/db/mds`, Spotlight's and analytics' stores,
launchd's sockets, Trial assets), and Trial's references to its assets as the Lane, links
into its home in directories of the Lane's group. Each re-login of a kept account added a
`console` login record its logout did not end.

**Decision.** `stationctl teardown` stops the screen relay first, since its reconnection would
sign the Lane in again, logs the Lane out, ends what its agent left, puts the account back,
removes everything else its uid owns on the Data volume (`find -xdev`, by `lstat` and owner,
never following a link, but in its home, its temporary folders, Orbit's directory and
containermanagerd's own records; Trial assets are kept and given to root, its references into
the home go), forgets it in
loginwindow's recent-user and first-login records, ends its login records whose process is
gone (`pututxline`), gives `/dev/console` back and removes the `lo0` alias. Once no Lane is
open, at each Run's end and the next Run's start, the sweep puts back what the record says of
loginwindow, the first-login marker, `/dev/console` and, once no job is queued, `at`'s counter
and lock. The uninstall removes each account in the order measured: its session logged out
and what its agent left ended; then, only once the register assistant waits on no query
(two `sample`s of it a few seconds apart, for up to five minutes, else the uninstall refuses
and removes nothing more), the account, its home and group, its keychain's key, launchd's and
loginwindow's records and what its uid owns; two minutes later it passes over the removed
uids again, as `mds` and launchd bring back files of theirs.

### Known residue

What only a reboot clears stays, as the
[guide](../../../../../../../docs/guides/station.md#what-stays) lists, and so do the diagnostic
reports the system writes while Lanes load the Mac.

The console-user key (`State:/Users/ConsoleUser`) names the last Lane to sign in, also once
that Lane logged out. macOS writes it when a session signs in, by that session's loginwindow,
and when the console's own session logs out or switches; a session Screen Sharing opened writes
nothing as it logs out (measured on 27.2.1: over 30 hours, a write at each Lane's sign-in and
none at a logout), while the kernel's list of sessions, `IOConsoleUsers`, drops it. configd
refuses root's write of the key, and logind refuses its call for it from any program without
loginwindow's entitlement, so Orbit cannot put it back. While it names an account with no login
session, `audiomxd` asks launchd for that account's `com.apple.BluetoothServices` again and
again (measured: 60% of a core, launchd 35% and configd 20%, with a Lane's own logout or a
removed account alike) until another session signs in or the console's account logs in again.
Each Lane's login also makes the console's account start background agents of its own, as any
login does; they get no input.

Each Lane account's first login leaves a file of 233 bytes in `/private/var/db/SystemKeys`, a
key to its login keychain that securityd writes, named by the salt of the keychain's database
blob; the uninstall removes it where root over SSH has Full Disk Access, and where it has none,
as on the macOS 27.0 Mac measured, it stays. usermanagerd's persona database
(`/private/var/db/keybags/persona.kb`) gains an entry for each account; it is usermanagerd's,
and stays. A label of a service override the agent made stays in launchd's table, enabled,
until the Mac restarts. So does launchd's background domain of each removed uid, `user/<uid>`,
in which `distnoted`, at times `cfprefsd`, stays idle and `contactsd` fails to start every 10
seconds, as its account is gone. Booted out, the domain comes back: at once for the account the
console-user key names, which `audiomxd` asks for, and for others later (measured: all 14
within two minutes on one Mac, as a new account first logged in, and 3 of 27 within 20 minutes
on the other); in a domain made after its account is gone `distnoted` fails every 10 seconds
too, and launchd writes the uid's `disabled.<uid>.plist` again, so the uninstall leaves the
domains as they are. `launchctl print user/<uid>` makes the domain too.
