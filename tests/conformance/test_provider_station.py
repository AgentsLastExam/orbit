"""The station Provider against the shared Provider contract, on a real Linux machine or Mac,
and what only a Station promises: Lanes at once, each with a desktop of its own; requests
beyond them waiting their turn; memory the machine's own programs use holding fewer Lanes,
and no Lane swapping; a Lane that leaves nothing behind whatever its agent planted; a later
Run joining the framework installed; and the machine as it was once Orbit is uninstalled.

It runs against the machine ``ORBIT_TEST_STATION_HOST`` names, as the administrator
``ORBIT_TEST_STATION_USER`` (root or passwordless sudo, or sudo with the password in the file
``ORBIT_TEST_STATION_SUDO_PASSWORD_FILE`` names) with the key ``ORBIT_TEST_STATION_KEY`` if
set, on ``ORBIT_TEST_STATION_PORT`` (22), with ``ORBIT_TEST_STATION_LANES`` Lanes at once (3),
and is selected with ``-m needs_station``. Use a disposable machine prepared as
``docs/guides/station.md`` says, a Linux one with ``mousepad`` and ``at`` installed besides,
and no Orbit framework on it: the suite compares the whole machine before its first Lane and
after Orbit is uninstalled.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
from pathlib import PurePosixPath

import pytest
from tests.station_snapshot import differences, snapshot

from orbit.core.config import StationProviderConfig
from orbit.core.errors import ProviderCapabilityError
from orbit.core.sandbox import (
    DesktopResolution,
    Identity,
    ImageRef,
    Sandbox,
    SandboxRequest,
    SandboxRole,
)
from orbit.core.taskspec import NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.core.testkit import ProviderConformance
from orbit.run.process import end
from orbit.run.providers.station import StationProvider

HOST = os.environ.get("ORBIT_TEST_STATION_HOST", "")

pytestmark = [
    pytest.mark.conformance,
    pytest.mark.needs_station,
    pytest.mark.skipif(not HOST, reason="ORBIT_TEST_STATION_HOST is not set"),
]

PROVIDER = StationProvider(
    StationProviderConfig(
        host=HOST or "unset.invalid",
        user=os.environ.get("ORBIT_TEST_STATION_USER", "root"),
        identity_file=os.environ.get("ORBIT_TEST_STATION_KEY") or None,
        port=int(os.environ.get("ORBIT_TEST_STATION_PORT", "22")),
        sudo_password_file=os.environ.get("ORBIT_TEST_STATION_SUDO_PASSWORD_FILE") or None,
        lanes=int(os.environ.get("ORBIT_TEST_STATION_LANES", "3")),
    )
)
#: The machine before the suite's first Lane, taken once, before its framework exists.
_BEFORE: dict[str, list[str]] = {}
#: The machine's system, which its probe finds.
SYSTEM: list[OperatingSystem] = []


@pytest.fixture(scope="module", autouse=True)
def machine_before() -> None:
    if HOST and asyncio.run(PROVIDER.facts()).os is OperatingSystem.WINDOWS:
        pytest.skip("the machine runs Windows: test_provider_station_windows.py serves it")
    if HOST and not _BEFORE:
        SYSTEM.append(asyncio.run(PROVIDER.facts()).os)
        if (fixed := PROVIDER.backend.resolution) is not None:
            TestStationProvider.resolution = fixed
        _BEFORE.update(asyncio.run(snapshot(PROVIDER.machine, SYSTEM[0])))


def macos() -> bool:
    return SYSTEM == [OperatingSystem.MACOS]


#: As the Lane: whether it reaches another Lane's display (with its own cookie and with
#: none), home and Cua Driver socket, and how many of that Lane's processes it sees.
_CROSS = r"""
other_display=$1 other_home=$2 other_user=$3
reached() { echo "$1: REACHED"; }
xdpyinfo -display "$other_display" >/dev/null 2>&1 && reached display-own-cookie
XAUTHORITY=/dev/null xdpyinfo -display "$other_display" >/dev/null 2>&1 \
    && reached display-no-cookie
ls "$other_home" >/dev/null 2>&1 && reached home
python3 -I -c "
import socket, sys
s = socket.socket(socket.AF_UNIX)
try:
    s.connect(sys.argv[1] + '/.orbit/run/cua-driver.sock'); print('driver: REACHED')
except OSError:
    pass" "$other_home"
"""

#: As the Lane: leftovers a real agent could leave, in every shared place it can write.
_PLANT = r"""
tag=$1
echo "left" > /tmp/leftover-$tag.txt
mkdir -p /tmp/leftdir-$tag/nested && echo x > /tmp/leftdir-$tag/nested/f
ln -s /etc/passwd /tmp/leftdir-$tag/passwd-link
ln -s /etc /tmp/etc-link-$tag
echo "left" > /var/tmp/leftover-$tag.txt
echo "left" > /dev/shm/leftover-$tag
echo "left" > /run/lock/leftover-$tag 2>/dev/null
echo "left" > /var/crash/leftover-$tag 2>/dev/null
ln -s /etc "$HOME/etc-link"
ipcmk -M 65536 >/dev/null; ipcmk -S 2 >/dev/null; ipcmk -Q >/dev/null
(crontab -l 2>/dev/null; echo "* * * * * id -un >> /tmp/cron-ran-$tag.txt") | crontab - 2>/dev/null
echo "id -un > /tmp/at-ran-$tag.txt" | at now + 1 minute 2>/dev/null
mkdir -p "$HOME/.config/systemd/user"
printf '[Service]\nExecStart=/bin/sleep 7200\n[Install]\nWantedBy=default.target\n' \
    > "$HOME/.config/systemd/user/leftover.service"
systemctl --user enable --now leftover.service >/dev/null 2>&1
loginctl enable-linger >/dev/null 2>&1
setsid nohup sleep 7200 >/dev/null 2>&1 < /dev/null &
nohup sh -c 'exec -a fake-daemon sleep 7200' >/dev/null 2>&1 < /dev/null &
(setsid sh -c 'sleep 7200 & exit' >/dev/null 2>&1 < /dev/null &)
mkdir -p -m 700 "$HOME/.ssh"
key="$HOME/.ssh/id_ed25519"
ssh-keygen -q -t ed25519 -N "" -f "$key" && cat "$key.pub" >> "$HOME/.ssh/authorized_keys"
timeout 20 ssh -o BatchMode=yes -o StrictHostKeyChecking=no \
    -o UserKnownHostsFile="$HOME/.ssh/known_hosts" -i "$key" localhost \
    'nohup sleep 7200 >/dev/null 2>&1 </dev/null &' >/dev/null 2>&1 \
    && echo "ssh to itself: LOGGED IN"
echo wrong | timeout 10 sudo -S -k true >/dev/null 2>&1 && echo "sudo: ELEVATED"
bash -c 'kill -SEGV $$' >/dev/null 2>&1
echo planted
"""

#: As root, after a Lane is gone: whatever of its uid or gid is left anywhere.
_LEFT = r"""
uid=$1 gid=$2 name=$3
getent passwd "$name" && echo "ACCOUNT LEFT"
getent group "$name" && echo "GROUP LEFT"
pgrep -U "$uid" && echo "PROCESSES LEFT"
for m in $(findmnt -rn -o TARGET -t ext4,xfs,btrfs,tmpfs); do
    find "$m" -xdev \( -uid "$uid" -o -gid "$gid" \) -printf 'FILE LEFT %p\n' 2>/dev/null
done
ipcs -a | awk -v u="$uid" '$3 == u {print "IPC LEFT", $0}'
crontab -l -u "$name" >/dev/null 2>&1 && echo "CRONTAB LEFT"
atq 2>/dev/null | awk -v n="$name" '$NF == n {print "AT JOB LEFT", $0}'
[ -e "/var/lib/systemd/linger/$name" ] && echo "LINGER LEFT"
systemctl list-units --all --plain --no-legend "user@$uid.service" "user-$uid.slice" \
    | grep . && echo "UNITS LEFT"
true
"""


#: As a Mac Lane: whether it reaches another Lane's home, files and screen relay, or ends one
#: of that Lane's processes.
_CROSS_MACOS = r"""
other_home=$1 other_uid=$2 other_dir=$3
reached() { echo "$1: REACHED"; }
ls "$other_home" >/dev/null 2>&1 && reached home
ls "$other_dir" >/dev/null 2>&1 && reached lane-directory
cat "$other_dir/password" >/dev/null 2>&1 && reached password
/opt/orbit-python/bin/python3 -I -c "
import socket, sys
s = socket.socket(socket.AF_UNIX)
try:
    s.connect(sys.argv[1]); print('screen relay: REACHED')
except OSError:
    pass" "$other_dir/screen.sock"
pid=$(pgrep -U "$other_uid" -x Finder | head -1)
[ -n "$pid" ] && kill -0 "$pid" 2>/dev/null && reached signal
true
"""

#: As a Mac Lane: leftovers a real agent could leave, in every shared place it can write.
_PLANT_MACOS = r"""
tag=$1
echo left > /tmp/leftover-$tag.txt
mkdir -p /tmp/leftdir-$tag/nested && echo x > /tmp/leftdir-$tag/nested/f
ln -s /etc/passwd /tmp/leftdir-$tag/passwd-link
ln -s /etc /tmp/etc-link-$tag
echo left > /private/var/tmp/leftover-$tag.txt
echo left > /Users/Shared/leftover-$tag.txt 2>/dev/null
ln -s /etc "$HOME/etc-link"
(crontab -l 2>/dev/null; echo "* * * * * id -un >> /tmp/cron-ran-$tag.txt") | crontab - 2>/dev/null
echo "id -un > /tmp/at-ran-$tag.txt" | at now + 1 minute 2>/dev/null
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$HOME/Library/LaunchAgents/org.example.leftover-$tag.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict><key>Label</key><string>org.example.leftover-$tag</string>
<key>ProgramArguments</key><array><string>/bin/sleep</string><string>7200</string></array>
<key>RunAtLoad</key><true/></dict></plist>
PLIST
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/org.example.leftover-$tag.plist" \
    2>/dev/null
nohup sleep 7200 >/dev/null 2>&1 < /dev/null &
(setsid sleep 7200 >/dev/null 2>&1 < /dev/null &) 2>/dev/null
nohup sh -c 'exec -a fake-daemon sleep 7200' >/dev/null 2>&1 < /dev/null &
mkdir -p -m 700 "$HOME/.ssh"
ssh-keygen -q -t ed25519 -N "" -f "$HOME/.ssh/id_ed25519" \
    && cat "$HOME/.ssh/id_ed25519.pub" >> "$HOME/.ssh/authorized_keys"
ssh -o BatchMode=yes -o StrictHostKeyChecking=no -o ConnectTimeout=10 \
    -o UserKnownHostsFile="$HOME/.ssh/known_hosts" -i "$HOME/.ssh/id_ed25519" localhost \
    'nohup sleep 7200 >/dev/null 2>&1 </dev/null &' >/dev/null 2>&1 \
    && echo "ssh to itself: LOGGED IN"
echo wrong | sudo -S -k true >/dev/null 2>&1 && echo "sudo: ELEVATED"
/opt/orbit-python/bin/python3 -I -c 'import os, signal; os.kill(os.getpid(), signal.SIGSEGV)' \
    >/dev/null 2>&1
echo left > "$HOME/leftover-$tag.txt"
echo left > "$HOME/Desktop/leftover-$tag.txt"
echo left > "$(getconf DARWIN_USER_TEMP_DIR)leftover-$tag.txt"
security add-generic-password -a orbit -s "orbit-leftover-$tag" -w secret
defaults write com.example.leftover planted "yes-$tag"
defaults write com.apple.finder OrbitPlanted -string "yes-$tag"
launchctl disable "gui/$(id -u)/org.example.overridden-$tag"
echo planted
"""

#: As a Mac Lane, in a later Sandbox of the account another planted ``_PLANT_MACOS`` in: whatever
#: of it the account still holds.
_SEEN_MACOS = r"""
tag=$1
for f in "$HOME/leftover-$tag.txt" "$HOME/Desktop/leftover-$tag.txt" "$HOME/etc-link" \
    "$HOME/Library/LaunchAgents/org.example.leftover-$tag.plist" "$HOME/.ssh" \
    "$(getconf DARWIN_USER_TEMP_DIR)leftover-$tag.txt"; do
    [ -e "$f" ] || [ -L "$f" ] && echo "FILE SEEN $f"
done
find /private/tmp /private/var/tmp /Users/Shared -maxdepth 2 -user "$(id -u)" 2>/dev/null \
    | sed 's/^/FILE SEEN /'
ps -axo uid=,command= | awk -v u="$(id -u)" '$1 == u' \
    | grep -E 'sleep 7200|fake-daemon' | grep -v grep | sed 's/^/PROCESS SEEN /'
crontab -l 2>/dev/null | sed 's/^/CRONTAB SEEN /'
security find-generic-password -s "orbit-leftover-$tag" >/dev/null 2>&1 && echo "KEYCHAIN ITEM SEEN"
defaults read com.example.leftover planted 2>/dev/null | sed 's/^/DEFAULTS SEEN /'
defaults read com.apple.finder OrbitPlanted 2>/dev/null | sed 's/^/DEFAULTS SEEN /'
# launchd keeps the label in its table, enabled as by default, until the account's background
# domain ends; its override is undone.
launchctl print-disabled "user/$(id -u)" | grep "org.example.overridden.*disabled" \
    | sed 's/^/OVERRIDE SEEN /'
launchctl print "gui/$(id -u)" 2>/dev/null | grep "org.example.leftover" | sed 's/^/AGENT SEEN /'
true
"""

#: As root, after a Mac Lane is gone, its account kept for a later Lane: what its agent started
#: that still runs, what its uid owns outside its home, its own temporary folders and Orbit's
#: directory, its crontab, login records, loginwindow's records of it and its address.
_LEFT_MACOS = r"""
uid=$1 name=$2 address=$3
ps -axo uid=,ruid=,pid=,command= | awk -v u="$uid" '$1 == u || $2 == u' \
    | grep -E 'sleep 7200|fake-daemon' | grep -v grep | sed 's/^/PROCESS LEFT /'
find /System/Volumes/Data -xdev -user "$uid" 2>/dev/null \
    | grep -v -e "^/System/Volumes/Data/Users/$name\(/\|$\)" \
        -e '^/System/Volumes/Data/private/var/folders/' \
        -e '^/System/Volumes/Data/opt/orbit-station/' | sed 's/^/FILE LEFT /'
[ -e "/usr/lib/cron/tabs/$name" ] && echo "CRONTAB LEFT"
who | awk -v n="$name" '$1 == n {print "LOGIN RECORD LEFT", $0}'
for key in RecentUsers AccountInfo; do
    defaults read /Library/Preferences/com.apple.loginwindow "$key" 2>/dev/null \
        | grep -q "$name" && echo "LOGINWINDOW $key LEFT"
done
ifconfig lo0 | grep -q " $address " && echo "ADDRESS LEFT"
true
"""


#: A line of the Mac's processes of removed accounts that the uninstall leaves: one of the
#: per-user daemons launchd starts again for a Lane account macOS removed, of a uid of the Lane
#: range.
_REMOVED_ACCOUNTS_DAEMON = re.compile(
    r"1 (6\d\d|[7-9]\d\d) (/usr/sbin/distnoted|/usr/sbin/cfprefsd"
    r"|/System/Library/Frameworks/Contacts\.framework/Support/contactsd)"
)


class TestStationProvider(ProviderConformance):
    """Every assertion of the shared suite that a Lane can meet, run against the machine."""

    provider = PROVIDER
    image = ImageRef(kind="container", reference="ubuntu:24.04")
    gui_image = image  # every Lane has the machine's desktop

    async def request(self, **overrides: object) -> SandboxRequest:
        # A Lane shares the machine's network, so every Task it serves declares it open.
        overrides.setdefault("network", NetworkPolicy(mode=NetworkMode.OPEN))
        overrides.setdefault("os", SYSTEM[0])
        # A Mac's Lanes have Screen Sharing's one display size.
        if (fixed := PROVIDER.backend.resolution) is not None:
            overrides.setdefault("desktop_resolution", fixed)
        return await super().request(**overrides)

    async def test_a_declared_desktop_can_actually_be_used(self) -> None:
        if PROVIDER.backend.resolution is None:
            await super().test_a_declared_desktop_can_actually_be_used()
            return
        async with await self.provider.create(await self.request()) as sandbox:
            png = await sandbox.screenshot()
            assert png.startswith(b"\x89PNG\r\n\x1a\n")
            assert sandbox.allocation.desktop_resolution == PROVIDER.backend.resolution

    async def test_another_desktop_resolution_is_refused_up_front(self) -> None:
        """Where a system gives its Lanes one display size, a Run asking another is refused
        before a Lane is made."""
        fixed = PROVIDER.backend.resolution
        if fixed is None:
            pytest.skip("its Lanes take the Run's resolution")
        other = DesktopResolution(width=1366, height=768)
        with pytest.raises(ProviderCapabilityError, match=str(fixed)):
            await self.provider.create(await self.request(desktop_resolution=other))

    async def test_a_sandbox_is_held_to_its_storage(self) -> None:
        pytest.skip("Lanes share the machine's disk, which nothing holds a Lane to")

    async def test_one_image_serves_an_agent_with_and_without_elevation(self) -> None:
        pytest.skip("a Lane's agent never elevates, which selection refuses up front")

    async def test_a_sealed_sandbox_reaches_its_gateway_and_nothing_else(self) -> None:
        pytest.skip("Lanes share the machine's network: a Station serves open Tasks alone")

    async def test_dev_shm_holds_half_the_sandboxs_memory(self) -> None:
        pytest.skip("a Lane's /dev/shm is the machine's, whose files its own memory holds")

    async def test_uploads_ignore_host_modes_and_belong_to_their_identity(self) -> None:
        try:
            await super().test_uploads_ignore_host_modes_and_belong_to_their_identity()
        finally:
            # The suite's own upload outside every Lane, root's at its end: not a Lane's.
            await self.provider.machine.run(  # type: ignore[attr-defined]
                "rm -rf /tmp/orbit-conformance-upload", root=True
            )

    async def test_a_volume_is_kept_by_its_snapshot_and_seen_through_views(self) -> None:
        # A Lane mounts no volumes, so the suite's file, root's, is on the machine's disk.
        kept = f"{'/Users/Shared' if macos() else '/srv'}/kept.txt"
        machine = self.provider.machine  # type: ignore[attr-defined]
        _, there, _ = await machine.run(f"test -e {kept} && echo there", root=True)
        try:
            await super().test_a_volume_is_kept_by_its_snapshot_and_seen_through_views()
        finally:
            if not there.strip():
                await machine.run(f"rm -f {kept}", root=True)

    @pytest.mark.parametrize(
        ("retention", "role"), [("keep", SandboxRole.SOLVER), ("destroy", SandboxRole.SOLVER)]
    )
    async def test_a_retained_sandbox_can_be_listed_and_destroyed(  # type: ignore[override]
        self, retention: str, role: SandboxRole
    ) -> None:
        """A Station never starts a verifier of its own: a solver kept as asked, and one
        created to be destroyed that a failed stage kept."""
        await super().test_a_retained_sandbox_can_be_listed_and_destroyed(retention, role)  # type: ignore[arg-type]
        with pytest.raises(ProviderCapabilityError):
            await self.provider.create(await self.request(role=SandboxRole.VERIFIER))

    async def test_the_agent_and_the_framework_are_different_accounts(self) -> None:
        """The agent is the Lane's own account, never the Task's ``[agent].user``: a Lane's
        account is Orbit's own on a machine that already has accounts of its own. It cannot
        elevate, read the guest service, or change the system; the framework is root."""
        request = await self.request()
        async with await self.provider.create(request) as sandbox:
            agent = await sandbox.exec(
                ["sh", "-c", 'id -un; printf %s "$HOME"'], identity=Identity.AGENT
            )
            assert agent.ok, agent.stderr
            assert agent.stdout.split("\n", 1) == [sandbox.agent_user, sandbox.agent_home]
            assert re.fullmatch(r"orbit_[0-9a-f]{8}", sandbox.agent_user)
            assert (await sandbox.exec(["id", "-u"])).stdout.strip() == "0"
            root = PROVIDER.backend.root
            probe = (
                "sudo -n true 2>/dev/null && echo elevated; "
                f"cat {PROVIDER.backend.home}/guestd/main.py >/dev/null 2>&1 && echo read-guestd; "
                f"ls {root}/state >/dev/null 2>&1 && echo read-state; "
                "touch /etc/orbit-conformance 2>/dev/null && echo wrote-etc; "
                f"touch {sandbox.stage_root}/x 2>/dev/null && echo wrote-stage; "
                f"ls {sandbox.stage_root} >/dev/null 2>&1 && echo read-stage; "
                f"cat {root}/lanes/*/password >/dev/null 2>&1 && echo read-password; true"
            )
            escaped = await sandbox.exec(["sh", "-c", probe], identity=Identity.AGENT)
            assert escaped.ok and escaped.stdout.split() == [], escaped.stdout

    async def test_lanes_at_once_each_have_a_desktop_and_a_slice_of_their_own(self) -> None:
        """Lanes at once: each its own account and desktop, on Linux its own slice, typed into
        through its own Cua Driver or screen relay, and none reaches another's display, home or
        desktop."""
        count = PROVIDER.config.lanes if PROVIDER.config else 3
        requests = [
            await self.request(resources=Resources(cpus=1, memory_mb=1024)) for _ in range(count)
        ]
        sandboxes = list(await asyncio.gather(*(self.provider.create(r) for r in requests)))
        try:
            assert len({sandbox.agent_user for sandbox in sandboxes}) == count
            typing = _type_into_textedit if macos() else _type_into_an_editor
            typed = await asyncio.gather(*(typing(each) for each in sandboxes))
            assert typed == [_TYPED.format(each.agent_user) for each in sandboxes]
            if macos():
                for me in sandboxes:
                    for other in sandboxes:
                        if other is me:
                            continue
                        uid = (await other.exec(["id", "-u"], identity=Identity.AGENT)).stdout
                        cross = await me.exec(
                            ["sh", "-c", _CROSS_MACOS, "cross", other.agent_home, uid.strip(),
                             str(PurePosixPath(other.stage_root).parent)],
                            identity=Identity.AGENT,
                        )  # fmt: skip
                        assert "REACHED" not in cross.stdout, cross.stdout
                return
            for each in sandboxes:
                group = await each.exec(["cat", "/proc/self/cgroup"], identity=Identity.AGENT)
                lane = each.agent_user.removeprefix("orbit_")
                assert f"/orbit.slice/orbit-{lane}.slice/" in group.stdout, group.stdout
            for me in sandboxes:
                for other in sandboxes:
                    if other is me:
                        continue
                    display = (await other.exec(["sh", "-c", "echo $DISPLAY"])).stdout.strip()
                    cross = await me.exec(
                        ["sh", "-c", _CROSS, "cross", display, other.agent_home, other.agent_user],
                        identity=Identity.AGENT,
                    )
                    assert "REACHED" not in cross.stdout, cross.stdout
        finally:
            await asyncio.gather(*(each.destroy() for each in sandboxes))

    async def test_a_lane_leaves_nothing_whatever_its_agent_planted(self) -> None:
        """Files, links into /etc, cron and at jobs, on Linux System V IPC, user units and
        lingering, on a Mac a launch agent, daemons that left their session, a login of its
        own, a crash report, a keychain item, preferences and a launchd override: once the Lane
        is destroyed, nothing of its uid is anywhere (on a Mac, whose Lane accounts stay for
        later Lanes, nothing outside the account's home and the folders SIP keeps, and nothing
        the account's next Sandbox sees), and it could neither log in nor elevate meanwhile."""
        sandbox = await self.provider.create(await self.request())
        uid = (await sandbox.exec(["id", "-u"], identity=Identity.AGENT)).stdout.strip()
        gid = (await sandbox.exec(["id", "-g"], identity=Identity.AGENT)).stdout.strip()
        address = sandbox.lane.address  # type: ignore[attr-defined]
        try:
            planted = await sandbox.exec(
                ["bash", "-c", _PLANT_MACOS if macos() else _PLANT, "plant", sandbox.agent_user],
                identity=Identity.AGENT,
                timeout_sec=120,
            )
            assert "planted" in planted.stdout, planted.stderr
            assert "LOGGED IN" not in planted.stdout and "ELEVATED" not in planted.stdout
        finally:
            await sandbox.destroy()
        if macos():
            arguments = f"left {uid} {sandbox.agent_user} {address}"
            script = _LEFT_MACOS
        else:
            arguments, script = f"left {uid} {gid} {sandbox.agent_user}", _LEFT
        _, left, _ = await self.provider.machine.run(  # type: ignore[attr-defined]
            f"sh -c {shlex.quote(script)} {arguments}", root=True
        )
        assert left.strip() == "", left
        if macos():
            # A later Lane takes the account used longest ago: within as many Sandboxes as the
            # Mac has accounts, this one comes back.
            for _ in range(PROVIDER.lanes + 1):
                later = await self.provider.create(await self.request())
                if later.agent_user == sandbox.agent_user:
                    break
                await later.destroy()
            else:
                pytest.fail(f"{sandbox.agent_user} served no later Sandbox")
            try:
                seen = await later.exec(
                    ["bash", "-c", _SEEN_MACOS, "seen", sandbox.agent_user],
                    identity=Identity.AGENT,
                    timeout_sec=120,
                )
            finally:
                await later.destroy()
            assert seen.ok and seen.stdout.strip() == "", seen.stdout + seen.stderr


class TestStationQueueAndMemory:
    """What a Station promises of its room: requests beyond its Lanes wait their turn, first
    come first served; memory its own programs use holds fewer Lanes, yet one always opens;
    and a Lane never swaps."""

    async def request(self, **overrides: object) -> SandboxRequest:
        return await TestStationProvider().request(**overrides)

    async def test_requests_beyond_the_lanes_wait_their_turn(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        small = Resources(cpus=1, memory_mb=1024)
        requests = [await self.request(resources=small) for _ in range(PROVIDER.lanes)]
        opened = list(await asyncio.gather(*(PROVIDER.create(each) for each in requests)))
        first = second = None
        try:
            with caplog.at_level(logging.INFO, logger="orbit.execution"):
                first = asyncio.create_task(PROVIDER.create(await self.request(resources=small)))
                await asyncio.sleep(10)
                second = asyncio.create_task(PROVIDER.create(await self.request(resources=small)))
                await asyncio.sleep(20)
                assert not first.done() and not second.done()
                waits = [each.getMessage() for each in caplog.records]
                assert any("the most Lanes it runs at once" in each for each in waits), waits
                assert any("1 earlier request" in each for each in waits), waits
                # Room for one: the request that came first takes it.
                await opened.pop().destroy()
                opened.append(await asyncio.wait_for(first, 300))
                await asyncio.sleep(10)
                assert not second.done()
                await opened.pop(0).destroy()
                opened.append(await asyncio.wait_for(second, 300))
        finally:
            for task in (first, second):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
                elif task is not None and task.exception() is None and task.result() not in opened:
                    opened.append(task.result())
            await asyncio.gather(*(each.destroy() for each in opened))

    async def test_memory_the_machines_own_programs_use_holds_fewer_lanes(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A program outside the Lanes takes the free memory: where the machine has swap, all
        of it and half the swap, so it swaps, and a Lane still opens as none is open; without
        swap, all but room for one Lane. The next Lane waits until the program ends."""
        if macos():
            await self._the_macs_own_programs_hold_the_next_lane(caplog)
            return
        machine = PROVIDER.machine
        _, free, _ = await machine.run(
            "awk '/^MemAvailable:/ {a = $2} /^SwapFree:/ {s = $2} END {print int(a / 1024), "
            "int(s / 1024)}' /proc/meminfo",
            root=True,
        )
        available, swap = map(int, free.split())
        hog = available + swap // 2 if swap else available - (1024 + 512 + 512)
        python = f"{PROVIDER.backend.home}/python/bin/python3"
        program = f"import time; b = bytearray(b'1') * ({hog} << 20); time.sleep(3600)"
        started = await machine.run(
            shlex.join(["systemd-run", "--unit=orbit-conformance-hog", "--collect",
                        "-p", "MemoryMax=infinity", "--", python, "-c", program]),
            root=True,
        )  # fmt: skip
        assert started[0] == 0, started
        sandboxes: list[Sandbox] = []
        waiting = None
        try:
            for _ in range(60):
                _, used, _ = await machine.run(
                    "systemctl show -p MemoryCurrent --value orbit-conformance-hog", root=True
                )
                if used.strip().isdigit() and int(used) >> 20 >= min(hog, available) * 0.9:
                    break
                await asyncio.sleep(2)
            small = Resources(cpus=1, memory_mb=1024)
            sandboxes.append(await PROVIDER.create(await self.request(resources=small)))
            with caplog.at_level(logging.INFO, logger="orbit.execution"):
                waiting = asyncio.create_task(PROVIDER.create(await self.request(resources=small)))
                await asyncio.sleep(30)
                assert not waiting.done()
                said = [each.getMessage() for each in caplog.records]
                assert any("its own programs use" in each for each in said), said
            await machine.run("systemctl stop orbit-conformance-hog", root=True)
            sandboxes.append(await asyncio.wait_for(waiting, 300))
        finally:
            await machine.run(
                "systemctl stop orbit-conformance-hog; systemctl reset-failed "
                "orbit-conformance-hog 2>/dev/null; true",
                root=True,
            )
            if waiting is not None and not waiting.done():
                waiting.cancel()
                with contextlib.suppress(BaseException):
                    await waiting
            await asyncio.gather(*(each.destroy() for each in sandboxes))

    async def _the_macs_own_programs_hold_the_next_lane(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """On a Mac: a Lane opens, then a program outside the Lanes takes what memory a second
        would have, and the second waits until it ends; where the Mac's own programs leave no
        room for a second already, it waits until the first goes, as one always opens alone."""
        machine = PROVIDER.machine
        small = Resources(cpus=1, memory_mb=1024)
        sandboxes = [await PROVIDER.create(await self.request(resources=small))]
        hog: asyncio.subprocess.Process | None = None
        waiting = None
        try:
            free, needed = await _mac_room()
            if free >= needed:
                # Random bytes, which macOS cannot compress away.
                program = (
                    f"import os\nb = [os.urandom(64 << 20) for _ in range({free - needed + 2048} "
                    "// 64)]\nprint('taken', flush=True)\nwhile os.read(0, 4096):\n    pass"
                )
                python = f"{PROVIDER.backend.home}/python/bin/python3"
                hog = await machine.session(shlex.join([python, "-I", "-c", program]), root=True)
                assert hog.stdout is not None
                assert (await asyncio.wait_for(hog.stdout.readline(), 300)).strip() == b"taken"
                for _ in range(30):
                    if (await _mac_room())[0] < needed:
                        break
                    await asyncio.sleep(2)
            with caplog.at_level(logging.INFO, logger="orbit.execution"):
                waiting = asyncio.create_task(PROVIDER.create(await self.request(resources=small)))
                await asyncio.sleep(30)
                assert not waiting.done()
                said = [each.getMessage() for each in caplog.records]
                assert any(
                    "its own programs use" in each or "memory pressure" in each for each in said
                ), said
            if hog is not None:
                await end(hog)
                hog = None
            else:
                await sandboxes.pop().destroy()
            sandboxes.append(await asyncio.wait_for(waiting, 600))
        finally:
            if hog is not None:
                await end(hog)
            if waiting is not None and not waiting.done():
                waiting.cancel()
                with contextlib.suppress(BaseException):
                    await waiting
            await asyncio.gather(*(each.destroy() for each in sandboxes))

    async def test_a_lane_never_swaps(self) -> None:
        """Its slice has no swap: memory past its limit ends the process that took it, and
        nothing of the Lane is in swap, whether the machine has swap or not."""
        if macos():
            pytest.skip("macOS limits no account's memory")
        request = await self.request(resources=Resources(cpus=1, memory_mb=512))
        async with await PROVIDER.create(request) as sandbox:
            group = f"/sys/fs/cgroup/orbit.slice/{sandbox.lane.slice}"  # type: ignore[attr-defined]
            swap = await sandbox.exec(["cat", f"{group}/memory.swap.max"])
            assert swap.stdout.strip() == "0"
            program = "b = bytearray(b'1') * (2048 << 20)"
            taken = await sandbox.exec(
                ["/opt/orbit-python/bin/python3", "-c", program], identity=Identity.AGENT
            )
            assert not taken.ok
            used = await sandbox.exec(["cat", f"{group}/memory.swap.current"])
            assert used.stdout.strip() == "0"
            events = await sandbox.exec(["cat", f"{group}/memory.events"])
            assert re.search(r"^oom_kill [1-9]", events.stdout, re.MULTILINE), events.stdout


#: As root on a Mac, with the framework's directory and the desktop's default cost: what a new
#: Lane may have now, and what a Lane of the suite's small Tasks needs, as admission counts.
_MAC_ROOM = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import stationctl
present = stationctl.lanes()
held = sum(int(each["memory_mb"]) + int(each["desktop_mb"]) for each in present)
free = stationctl.machine()[1] - stationctl.outside_lanes_mb(present) - held
print(json.dumps([free, 1024 + stationctl.desktop_mb(int(sys.argv[2]))]))
"""


async def _mac_room() -> tuple[int, int]:
    backend = PROVIDER.backend
    command = [f"{backend.home}/python/bin/python3", "-I", "-c", _MAC_ROOM, backend.home,
               str(backend.desktop_mb)]  # fmt: skip
    code, said, _ = await PROVIDER.machine.run(shlex.join(command), root=True)
    assert code == 0, said
    free, needed = json.loads(said.strip().splitlines()[-1])
    return int(free), int(needed)


#: The line each Lane types: capitalised, so that TextEdit's automatic capitalisation, on by
#: default, leaves it as typed.
_TYPED = "Typed in {}"


async def _type_into_an_editor(sandbox: Sandbox) -> str:
    """Open an editor as the agent, type a line through the Lane's Cua Driver, save it, and
    read back what it saved."""
    note = str(PurePosixPath(sandbox.agent_home) / "note.txt")
    started = await sandbox.exec(
        ["sh", "-c", f"touch {note} && setsid -f mousepad {note} >/dev/null 2>&1 </dev/null"],
        identity=Identity.AGENT,
    )
    assert started.ok, started.stderr
    found = None
    for _ in range(80):
        tree = await sandbox.exec(["xwininfo", "-root", "-tree"], identity=Identity.AGENT)
        found = re.search(
            r'"[^"]*note\.txt - Mousepad":.*?\s(\d+)x(\d+)\+-?\d+\+-?\d+\s+\+(-?\d+)\+(-?\d+)',
            tree.stdout,
        )
        if found:
            break
        await asyncio.sleep(0.25)
    assert found, "the editor's window did not appear"
    width, height, left, top = map(int, found.groups())
    screen = sandbox.allocation.desktop_resolution
    assert screen is not None
    center = [
        round((left + width // 2) * 1000 / screen.width),
        round((top + height // 2) * 1000 / screen.height),
    ]
    await asyncio.sleep(1.5)
    await sandbox.inject_input(
        [
            {"type": "click", "coordinate": center},
            {"type": "type", "text": _TYPED.format(sandbox.agent_user)},
            {"type": "key", "keys": ["ctrl", "s"]},
            {"type": "wait", "duration_ms": 1000},
        ]
    )
    return (await sandbox.read_file(note)).decode().strip()


#: As a Mac Lane: the bounds of the window of its own TextEdit showing ``note.txt``, as the
#: window server lists them, which needs no privacy grant.
_TEXTEDIT_WINDOW = r"""
import ctypes, plistlib, sys
cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
cf.CFPropertyListCreateData.restype = ctypes.c_void_p
cf.CFPropertyListCreateData.argtypes = [ctypes.c_void_p] * 2 + [ctypes.c_long, ctypes.c_ulong,
                                                                ctypes.c_void_p]
cf.CFDataGetLength.restype = ctypes.c_long
cf.CFDataGetLength.argtypes = [ctypes.c_void_p]
cf.CFDataGetBytePtr.restype = ctypes.c_void_p
cf.CFDataGetBytePtr.argtypes = [ctypes.c_void_p]
listed = cg.CGWindowListCopyWindowInfo(1 | 16, 0)
data = cf.CFPropertyListCreateData(None, listed, 200, 0, None)
for window in plistlib.loads(ctypes.string_at(cf.CFDataGetBytePtr(data), cf.CFDataGetLength(data))):
    bounds = window.get("kCGWindowBounds", {})
    if window.get("kCGWindowOwnerName") == "TextEdit" and window.get("kCGWindowLayer") == 0 \
            and bounds.get("Height", 0) > 100:
        print(int(bounds["X"]), int(bounds["Y"]), int(bounds["Width"]), int(bounds["Height"]))
        break
"""


async def _type_into_textedit(sandbox: Sandbox) -> str:
    """Open TextEdit as the agent, type a line through the Lane's desktop, save it with
    Command-S, and read back what it saved."""
    note = str(PurePosixPath(sandbox.agent_home) / "note.txt")
    started = await sandbox.exec(
        ["sh", "-c", f": > {note} && open -a TextEdit {note}"], identity=Identity.AGENT
    )
    assert started.ok, started.stderr
    found = ""
    for _ in range(80):
        listed = await sandbox.exec(
            ["/opt/orbit-python/bin/python3", "-I", "-c", _TEXTEDIT_WINDOW],
            identity=Identity.AGENT,
        )
        if found := listed.stdout.strip():
            break
        await asyncio.sleep(0.25)
    assert found, "TextEdit's window did not appear"
    left, top, width, height = map(int, found.split())
    screen = sandbox.allocation.desktop_resolution
    assert screen is not None
    center = [
        round((left + width // 2) * 1000 / screen.width),
        round((top + height // 2) * 1000 / screen.height),
    ]
    await asyncio.sleep(1.5)
    await sandbox.inject_input(
        [
            {"type": "click", "coordinate": center},
            {"type": "type", "text": _TYPED.format(sandbox.agent_user)},
            {"type": "key", "keys": ["cmd", "s"]},
            {"type": "wait", "duration_ms": 1500},
        ]
    )
    return (await sandbox.read_file(note)).decode().strip()


class TestTheMachineIsLeftAsItWas:
    """The framework stays once the suite's Run ends, a later Run joins it as it is, and once
    Orbit is uninstalled the machine is as it was before the suite's first Lane."""

    async def test_a_later_run_joins_the_framework_installed(self) -> None:
        await PROVIDER.close()
        home = PROVIDER.backend.home
        machine = PROVIDER.machine
        _, before, _ = await machine.run(f"ls -i {home}/stationctl.py", root=True)
        assert before.strip(), "the Run's end removed the framework"
        if macos():
            # The Run's end swept what Lanes changed outside their accounts on the Mac.
            ended = await snapshot(machine, SYSTEM[0])
            for name in ("loginwindow", "mini-setup", "console", "utmpx", "loopback", "cron"):
                assert ended[name] == _BEFORE[name], differences(
                    {name: _BEFORE[name]}, {name: ended[name]}
                )
        later = StationProvider(PROVIDER.config)
        try:
            await later.preflight()
            assert later.backend.home == home
            async with await later.create(await TestStationProvider().request()):
                pass
        finally:
            await later.close()
        _, after, _ = await machine.run(f"ls -i {home}/stationctl.py", root=True)
        assert after.strip() == before.strip(), "the later Run installed the framework again"

    async def test_the_machine_is_as_it_was_once_orbit_is_uninstalled(self) -> None:
        """Everything as before the suite's first Lane, but, on a Mac, the per-user daemons
        launchd starts again for each Lane account macOS removes, which stay until it
        restarts."""
        await PROVIDER.uninstall()
        root = PROVIDER.backend.root
        status = await PROVIDER.machine.run(f"test -e {root} && echo present", root=True)
        assert status[1].strip() == "", "Orbit is still installed"
        after = await snapshot(PROVIDER.machine, SYSTEM[0])
        assert _BEFORE, "no snapshot was taken before the suite"
        if macos():
            section = "processes-of-removed-accounts"
            before = set(_BEFORE.get(section, []))
            after[section] = [
                line
                for line in after.get(section, [])
                if line in before or not _REMOVED_ACCOUNTS_DAEMON.fullmatch(line.strip())
            ]
        assert differences(_BEFORE, after) == "", json.dumps(differences(_BEFORE, after))
