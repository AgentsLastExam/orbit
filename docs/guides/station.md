# Run episodes on a machine of your own

The station Provider runs a Task's solver on a machine you reach over SSH as its
administrator, such as your own computer or a VM you started, several at once in Lanes:
each Lane is a fresh account with its own desktop session and a share of the machine's CPUs
and memory. Orbit installs what it needs when the Run starts and, with the default
retention, leaves the machine as it was when the Run ends. Use it for Tasks that need
software installed on that machine rather than in an image. Linux, Windows Server on x86-64
and Macs with Apple silicon are supported. How it works is in
[Providers](../../packages/orbit-run/src/orbit/run/providers/README.md#station).

## What the machine needs

Every machine needs an SSH server with an administrator account that accepts your key, the
programs your Tasks use, installed for every account, and free disk for the Lanes' homes.
Orbit makes the accounts and desktops. The first Run names what else below the machine
lacks.

### Linux

- An administrator that is `root`, or that runs `sudo` without a password or with the one
  `sudo_password_file` gives.
- systemd with cgroup v2, an installed X11 desktop session (a file in
  `/usr/share/xsessions`), `dbus-daemon` and `Xvfb`. On Ubuntu:

  ```bash
  sudo apt-get install xvfb xfce4 dbus-x11
  ```

### Windows Server

- The OpenSSH server, whose sessions of the administrator are elevated.
- Remote Desktop enabled. Without the Remote Desktop Session Host role Windows Server lets
  two accounts sign in at once, so Orbit runs at most two Lanes; with it, as many as fit:

  ```powershell
  Install-WindowsFeature RDS-RD-Server; Restart-Computer
  ```

- Git for Windows, whose Git Bash the agent CLIs run in; the first Run does not check it.
- On the Host, Docker: each Lane's desktop is a Remote Desktop session that a client in a
  container on the Host signs in, through the Lane's SSH connection.

### macOS

- Screen Sharing on (System Settings, General, Sharing), which opens each Lane's own login
  session beside the console's.
- An administrator that is `root`, or that runs `sudo` without a password or with the one
  `sudo_password_file` gives.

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
lane_wait_sec = 1800                     # how long a Sandbox waits for room
# sudo_password_file = "~/.config/orbit/station.sudo"   # where sudo asks for a password
```

```bash
uv run orbit run TASK --agent codex-cli --config station.toml --concurrency 3
```

A Run on a Mac also sets `desktop_resolution = "1920x1080"`, the one size Screen Sharing
gives a session of its own.

A Lane is opened only while the open Lanes, each its Task's `cpus` and `memory_mb` and what
its desktop session takes (512 MiB on Linux and Windows, 3.5 GiB on a Mac), fit the machine
and `lanes`; a Sandbox waits for room up to `lane_wait_sec`. Linux and Windows hold each
Lane to its CPUs and to that memory. macOS holds an account to neither: Orbit ends a Lane's
largest process once its processes take more than that memory, and leaves its CPUs
unlimited. A Mac signs one Lane in at a time, each first login taking about a minute.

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
any Lane is made.

## Trust

The agent runs as its Lane's account, which can neither elevate nor reach another Lane's
desktop or home, but which sees the machine's processes, network and shared directories, as
any account there does. On Linux the account cannot log in either. On Windows and macOS it
can log in over SSH with a key it adds, where the SSH server admits every account; teardown
ends what it starts there with the rest of the Lane. Task setup and verification run as root
(SYSTEM on Windows) on the machine: run only Tasks whose `setup/` and `tests/` you would run
there yourself.

## What stays

With `destroy` retention each Lane goes with everything its account owned, and the framework
goes when the last Lane of the last Run using the machine does, putting back what it
changed. `keep` leaves the Lane, its desktop and workspace, and the framework with it:

```bash
uv run orbit sandbox list --config station.toml
uv run orbit sandbox destroy station:admin@203.0.113.7:22/<lane>
```

What stays in any case is the system's logs (accounts made and removed, sign-ins, and on
Linux OOM kills), and whatever Task setup or verification changed outside the Lane as root.
Besides:

- Linux keeps nothing else.
- Windows keeps its app deployment cache, its Last Known Good copy, TPM keys after a first
  sign-in since boot, a root certificate its trust store fetched, timestamps and counters,
  and what its own updaters install when a Lane signs in, such as a newer Edge WebView2
  runtime with its firewall rules.
- A Mac keeps, until it restarts, launchd's entries of each Lane's login, the folders SIP
  keeps in `/private/var/folders`, and the console-user record, which names the last Lane
  until the console's account logs in again; and the diagnostic reports it writes while
  Lanes load it. A Run on a Mac ends about two minutes after its last Lane, while the
  uninstall waits for what system daemons bring back of removed accounts.

## Checking a machine

`-m needs_station` runs the Provider's conformance suite on a disposable machine, which it
compares whole before and after:

```bash
ORBIT_TEST_STATION_HOST=203.0.113.7 ORBIT_TEST_STATION_USER=admin \
ORBIT_TEST_STATION_KEY=~/.ssh/id_ed25519 uv run pytest -m needs_station
```

`ORBIT_TEST_STATION_PORT` and `ORBIT_TEST_STATION_SUDO_PASSWORD_FILE` name the rest, and on
Linux and macOS `ORBIT_TEST_STATION_LANES` the Lanes at once (3). A Linux machine also needs
`mousepad` and `at`; a Windows Server the Remote Desktop Session Host role, as the suite
opens three Lanes at once; and a Mac a Remote Login that admits administrators only, as the
suite checks that a Lane cannot log in. `tests/fixtures/tasks/windows-notepad-note` is a
desktop Task to calibrate and run on a Windows Station.
