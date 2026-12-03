"""The station Provider against the shared Provider contract, on a real Linux machine, and
what only a Station promises: Lanes at once, each with a desktop of its own; a Lane that
leaves nothing behind whatever its agent planted; and the machine left as it was.

It runs against the machine ``ORBIT_TEST_STATION_HOST`` names, as the administrator
``ORBIT_TEST_STATION_USER`` (root or passwordless sudo) with the key
``ORBIT_TEST_STATION_KEY`` if set, on ``ORBIT_TEST_STATION_PORT`` (22), and is selected with
``-m needs_station``. Use a disposable machine prepared as ``docs/guides/station.md`` says,
with ``mousepad`` and ``at`` installed besides, and no Orbit framework on it: the suite
compares the whole machine before its first Lane and after the framework is gone.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
from pathlib import PurePosixPath

import pytest
from tests.station_snapshot import differences, snapshot

from orbit.core.config import StationProviderConfig
from orbit.core.errors import ProviderCapabilityError
from orbit.core.sandbox import Identity, ImageRef, Sandbox, SandboxRequest, SandboxRole
from orbit.core.taskspec import NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.core.testkit import ProviderConformance
from orbit.run.providers.station import StationProvider
from orbit.run.providers.station.linux import ROOT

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
        lanes=3,
        lane_wait_sec=600,
    )
)
#: The machine before the suite's first Lane, taken once, before its framework exists.
_BEFORE: dict[str, list[str]] = {}


@pytest.fixture(scope="module", autouse=True)
def machine_before() -> None:
    if HOST and asyncio.run(PROVIDER.facts()).os is not OperatingSystem.LINUX:
        pytest.skip("the machine does not run Linux: test_provider_station_windows.py serves it")
    if HOST and not _BEFORE:
        _BEFORE.update(asyncio.run(snapshot(PROVIDER.machine)))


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


class TestStationProvider(ProviderConformance):
    """Every assertion of the shared suite that a Lane can meet, run against the machine."""

    provider = PROVIDER
    image = ImageRef(kind="container", reference="ubuntu:24.04")
    gui_image = image  # every Lane has the machine's desktop

    async def request(self, **overrides: object) -> SandboxRequest:
        # A Lane shares the machine's network, so every Task it serves declares it open.
        overrides.setdefault("network", NetworkPolicy(mode=NetworkMode.OPEN))
        return await super().request(**overrides)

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
        """The agent is the Lane's own account, never the Task's ``[agent].user``: a Lane is a
        fresh account on a machine that already has accounts of its own. It cannot elevate,
        read the guest service, or change the system; the framework is root."""
        request = await self.request()
        async with await self.provider.create(request) as sandbox:
            agent = await sandbox.exec(
                ["sh", "-c", 'id -un; printf %s "$HOME"'], identity=Identity.AGENT
            )
            assert agent.ok, agent.stderr
            assert agent.stdout.split("\n", 1) == [sandbox.agent_user, sandbox.agent_home]
            assert re.fullmatch(r"orbit_[0-9a-f]{8}", sandbox.agent_user)
            assert (await sandbox.exec(["id", "-u"])).stdout.strip() == "0"
            probe = (
                "sudo -n true 2>/dev/null && echo elevated; "
                f"cat {ROOT}/guestd/main.py >/dev/null 2>&1 && echo read-guestd; "
                f"ls {ROOT}/state >/dev/null 2>&1 && echo read-state; "
                "touch /etc/orbit-conformance 2>/dev/null && echo wrote-etc; "
                "touch /opt/orbit/x 2>/dev/null && echo wrote-stage; true"
            )
            escaped = await sandbox.exec(["sh", "-c", probe], identity=Identity.AGENT)
            assert escaped.ok and escaped.stdout.split() == [], escaped.stdout

    async def test_lanes_at_once_each_have_a_desktop_and_a_slice_of_their_own(self) -> None:
        """Three Lanes at once: each its own account, slice and desktop, typed into through
        its own Cua Driver, and none reaches another's display, home or Driver."""
        requests = [
            await self.request(resources=Resources(cpus=1, memory_mb=1024)) for _ in range(3)
        ]
        sandboxes = list(await asyncio.gather(*(self.provider.create(r) for r in requests)))
        try:
            assert len({sandbox.agent_user for sandbox in sandboxes}) == 3
            typed = await asyncio.gather(*(_type_into_an_editor(each) for each in sandboxes))
            assert typed == [f"typed in {each.agent_user}" for each in sandboxes]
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
        """Files, links into /etc, System V IPC, cron and at jobs, user units, lingering,
        daemons that left their session, a login of its own, a crash report: once the Lane
        is destroyed, nothing of its uid is anywhere, and it could neither log in nor
        elevate meanwhile."""
        sandbox = await self.provider.create(await self.request())
        uid = (await sandbox.exec(["id", "-u"], identity=Identity.AGENT)).stdout.strip()
        gid = (await sandbox.exec(["id", "-g"], identity=Identity.AGENT)).stdout.strip()
        try:
            planted = await sandbox.exec(
                ["bash", "-c", _PLANT, "plant", sandbox.agent_user],
                identity=Identity.AGENT,
                timeout_sec=120,
            )
            assert "planted" in planted.stdout, planted.stderr
            assert "LOGGED IN" not in planted.stdout and "ELEVATED" not in planted.stdout
        finally:
            await sandbox.destroy()
        _, left, _ = await self.provider.machine.run(  # type: ignore[attr-defined]
            f"sh -c {shlex.quote(_LEFT)} left {uid} {gid} {sandbox.agent_user}", root=True
        )
        assert left.strip() == "", left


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
            {"type": "type", "text": f"typed in {sandbox.agent_user}"},
            {"type": "key", "keys": ["ctrl", "s"]},
            {"type": "wait", "duration_ms": 1000},
        ]
    )
    return (await sandbox.read_file(note)).decode().strip()


class TestTheMachineIsLeftAsItWas:
    """Once the suite's Run ends, its framework is gone and the machine is as it was
    before the suite's first Lane."""

    async def test_the_machine_is_as_it_was_before_the_run(self) -> None:
        await PROVIDER.close()
        status = await PROVIDER.machine.run(f"test -e {ROOT} && echo present", root=True)
        assert status[1].strip() == "", "the framework is still installed"
        after = await snapshot(PROVIDER.machine)
        assert _BEFORE, "no snapshot was taken before the suite"
        assert differences(_BEFORE, after) == "", json.dumps(differences(_BEFORE, after))
