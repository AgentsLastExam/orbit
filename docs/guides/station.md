# Run episodes on a machine of your own

The station Provider runs a Task's solver on a machine you reach over SSH as its
administrator, such as your own computer or a VM you started, several at once in Lanes:
each Lane is an account with its own desktop session and a share of the machine's CPUs and
memory, a fresh one on Linux and Windows and on a Mac one Orbit keeps and puts back after
each Sandbox. Orbit installs what it needs at the first Run and keeps it there for later
Runs; with the default retention each Lane goes with everything it left, and
`orbit station uninstall` returns the machine to what it was before Orbit came. Use it for
Tasks that need software installed on that machine rather than in an image. Linux, Windows
on x86-64 and Macs with Apple silicon are supported. How it works is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#station).

## What the machine needs

Every machine needs an SSH server with an administrator account that accepts your key, the
programs your Tasks use, installed for every account, and free disk for the Lanes' homes.
Orbit makes the accounts and desktops. The first Run names what else below the machine
lacks.

### Linux

- An administrator that is `root`, or that runs `sudo` without a password or with the one
  `sudo_password_file` gives.
- systemd with cgroup v2. Ubuntu 22.04 and later, Debian 12 and current Fedora have both.

Nothing of a desktop is needed. A Lane uses the machine's own X11 desktop session, `Xvfb`
and `dbus-daemon` where it has them, and Orbit brings its own on x86-64 where it does not.
Without a desktop session of the machine's, a Lane's desktop is a plain window manager with
no menu or launcher, so the agent starts programs from its shell. To give agents a full
desktop, install one, for example on Ubuntu:

```bash
sudo apt-get install --no-install-recommends xfce4 dbus-x11
```

### Windows

- Windows Server, or Windows 10 or 11 Pro, Enterprise or Education. Home has no Remote
  Desktop server, which each Lane's desktop needs.
- The OpenSSH server, whose sessions of the administrator are elevated.
- On the Host, Docker: each Lane's desktop is a Remote Desktop session that a client in a
  container on the Host signs in, through the Lane's SSH connection.

Orbit turns Remote Desktop on where it is off, reachable only through the Lanes' SSH
connections, and turns it back off when it is uninstalled. Where Windows needs a restart for
it to take effect, the first Run says so; restart the machine once. Orbit brings Git for
Windows for the agent's CLIs and puts it on each Lane's search path.

How many Lanes run at once depends on the edition. Windows 10 and 11 sign one account in at
a time, so one Lane runs, and its sign-in disconnects whoever is signed in at the console;
the first Run's log names them. Windows Server signs in two accounts at once, and as many as
fit with the Remote Desktop Session Host role:

```powershell
Install-WindowsFeature RDS-RD-Server; Restart-Computer
```

### macOS

- macOS 27 on Apple silicon; Orbit is measured on 27.0 and 27.2.
- An administrator that is `root`, or that runs `sudo` without a password or with the one
  `sudo_password_file` gives.

Orbit turns Screen Sharing on where it is off, which opens each Lane's own login session
beside the console's, and turns it back off when it is uninstalled. It makes standard
accounts of its own, `orbit_` and eight hex digits, at most as many as `lanes`, which serve
its Lanes in turn and stay until Orbit is uninstalled. Where Screen Sharing admits only some
users, Orbit's accounts join them.

## Configure the Run

```toml
[sandbox]
providers = ["station", "docker:runc"]   # Lanes here; separate Linux verifiers on Docker

[sandbox.station]
host = "203.0.113.7"
user = "admin"
identity_file = "~/.ssh/id_ed25519"      # optional: else ssh-agent and ~/.ssh/config
port = 22                                # optional
lanes = 3                                # the most Lanes open on the machine at once
# sudo_password_file = "~/.config/orbit/station.sudo"   # where sudo asks for a password
```

```bash
uv run orbit run TASK --agent codex-cli --config station.toml --concurrency 3
```

A Run on a Mac also sets `desktop_resolution = "1920x1080"`, the one size Screen Sharing
gives a session of its own.

Sandboxes wait for a Lane in the machine's own queue, first come first served, for as long
as it takes, whichever Run they belong to: `--concurrency` above `lanes` is fine. A Lane
opens once fewer than `lanes` are open (fewer on Windows, as its edition allows), the open
Lanes' `cpus` leave room for its Task's, and its Task's `memory_mb` and its desktop fit in the
machine's physical memory beside what the open Lanes hold and what the machine's own
programs use at that moment; swap never counts, and on a Mac no Lane opens beside another
while macOS reports memory pressure. Each wait is logged with its reason. With no Lane open,
one that fits the machine's memory always opens.

A Lane's desktop costs what Orbit measured on that machine, the most a Lane's desktop has
taken there before its agent started, and until then 512 MiB on Linux and Windows and
3.5 GiB on a Mac. Linux and Windows hold each Lane to its CPUs and to its Task's memory with
its desktop's, which neither swap nor Windows' page file adds to. macOS holds an account to
neither: Orbit ends a Lane's largest process once its processes take more than that memory,
and leaves its CPUs unlimited. A Mac signs one Lane in at a time: an account's first Sandbox
takes about a minute and a half, as its first login clicks through Setup Assistant, and later
ones about 15 s.

The Task's image is not used: its solver runs on the machine as it is, and shared
verification runs there too. A separate verifier goes to the next Provider listed that
serves it, which builds the Task's image as usual.

## What it refuses

On every system: a Task whose `[environment].os` or architecture is not the machine's,
whose network is not `open` (Lanes share the machine's network), or that asks for more
`cpus` or `memory_mb` than the machine has beside one Lane's desktop session; snapshots, as
`sandbox_retention.solver = "snapshot"` and snapshot verification ask for; GPUs; container
features; `[agent].sudo`; and a `storage_mb` the machine does not have free, since Lanes
share its disk and nothing holds them to it. Such a Sandbox goes to the next Provider listed
that serves it.

On Windows and macOS also a Task that shows its agent the stage that validates
(`[verifier.validation].visibility`), whose path every Lane would share. Lanes there verify
one at a time, since Tasks write their result to the machine's one verifier directory.

On a Mac a Run whose `desktop_resolution` is not `"1920x1080"` fails at its start, before
any Lane is made. A Lane logs out when it goes, which frees what macOS's Secure Enclave holds
for its login. Where a logout fails, that stays until the Mac restarts, and too much of it
made a Mac panic. So that account serves no later Lane, and once 20 sessions left theirs,
the Mac opens no Lane and each Sandbox asks for a restart.

## Trust

The agent runs as its Lane's account, which can neither elevate nor reach another Lane's
desktop or home, but which sees the machine's processes, network and shared directories, as
any account there does. On Linux the account cannot log in either. On Windows and macOS it
can log in over SSH with a key it adds, where the SSH server admits every account; teardown
ends what it starts there with the rest of the Lane. A Mac's Lane account serves later
Sandboxes too: after each one Orbit logs it out, ends what its agent left running, and puts
its home, its temporary folders and its service overrides back as they were after its first
login, so a later agent finds nothing of an earlier one. Task setup and verification run as root
(SYSTEM on Windows) on the machine: run only Tasks whose `setup/` and `tests/` you would run
there yourself.

## What stays

With `destroy` retention each Lane goes with everything its account owned. What system
services wrote for Lanes outside their accounts is put back once no Lane is open, at a
Run's end and again at the next Run's start. `keep` leaves the Lane, its desktop and
workspace:

```bash
uv run orbit sandbox list --config station.toml
uv run orbit sandbox destroy station:admin@203.0.113.7:22/<lane>
```

Orbit's framework stays on the machine, one version per engine, so later Runs start at
once; a version no Run and no Lane uses goes when the next Run starts. To remove Orbit and
put back what it changed, once no Run is using the machine and no Lane, kept ones included,
is left:

```bash
uv run orbit station uninstall --config station.toml
```

What stays in any case is the system's logs (accounts made and removed, sign-ins, and on
Linux OOM kills), and whatever Task setup or verification changed outside the Lane as root.
Besides:

- Linux keeps nothing else.
- Windows keeps its app deployment cache, its Last Known Good copy, TPM keys after a first
  sign-in since boot, a root certificate its trust store fetched, timestamps and counters,
  and what its own updaters do when a Lane signs in, such as installing a newer Edge WebView2
  runtime with its firewall rules or running Windows Update's logon task. A Windows 10 or 11
  console session a Lane disconnected stays disconnected until its account signs in again.
- A Mac keeps its Lane accounts until Orbit is uninstalled. It keeps, until it restarts,
  launchd's entries of each Lane's login, the labels of services an agent enabled or disabled
  and, for each account removed, a launchd domain in which `distnoted` waits and `contactsd`
  fails to start every 10 seconds, the folders SIP keeps in `/private/var/folders` and the
  diagnostic reports it writes while Lanes load it. Its console-user record names the last Lane
  to sign in until another session signs in, the console's account logs in again or the Mac
  restarts: macOS writes it at each sign-in but not when a Screen Sharing session logs out, and
  lets only its own login programs write it. While that Lane is not signed in, macOS's
  `audiomxd` keeps looking for the Lane's Bluetooth service, which with launchd and configd
  answering keeps about one CPU core busy. It also keeps an entry per account in its persona
  database, `/private/var/db/keybags/persona.kb`, and, where SSH lacks Full Disk Access, a
  small file per account in `/private/var/db/SystemKeys`. Uninstalling Orbit from a Mac takes
  about two minutes more, as it passes over the removed accounts again, and waits while macOS's
  CoreMediaIO register assistant is busy.

## Checking a machine

`-m needs_station` runs the Provider's conformance suite on a disposable machine without
Orbit, which it compares whole before its first Lane and after it uninstalls Orbit:

```bash
ORBIT_TEST_STATION_HOST=203.0.113.7 ORBIT_TEST_STATION_USER=admin \
ORBIT_TEST_STATION_KEY=~/.ssh/id_ed25519 uv run pytest -m needs_station
```

`ORBIT_TEST_STATION_PORT` and `ORBIT_TEST_STATION_SUDO_PASSWORD_FILE` name the rest, and on
Linux and macOS `ORBIT_TEST_STATION_LANES` the Lanes at once (3). A Linux machine also needs
`mousepad`, `at`, `xwininfo` and `xdpyinfo`, and swap if the check that a Lane never uses it
should also make the machine swap; Windows Server the Remote Desktop Session Host role for
the checks of Lanes at once, which Windows 10 and 11 run one at a time; and a Mac a Remote
Login that admits administrators only, as the suite checks that a Lane cannot log in.
`tests/fixtures/tasks/windows-notepad-note` is a desktop Task to calibrate and run on a
Windows Station.
