"""stationctl's own logic, which runs on a Station as root: admission, uids, addresses, the
X cookie, the record of runs and mountpoints, and what it deletes and what it never follows.
Everything that changes a real machine is checked live by the station conformance suite."""

from __future__ import annotations

import fcntl
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from orbit.run.providers.station import stationctl

pytestmark = pytest.mark.unit


@pytest.fixture
def framework(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A framework directory below ``tmp_path`` in place of the machine's, with stand-ins
    for the paths every Lane's namespace binds."""
    root = tmp_path / "opt" / "orbit-station"
    (root / "guestd").mkdir(parents=True)
    monkeypatch.setattr(stationctl, "ROOT", root)
    monkeypatch.setattr(stationctl, "STATE", root / "state")
    monkeypatch.setattr(stationctl, "LANES", root / "state" / "lanes")
    monkeypatch.setattr(stationctl, "RUNS", root / "state" / "runs")
    monkeypatch.setattr(stationctl, "LANE_DIRS", root / "lanes")
    monkeypatch.setattr(stationctl, "record_machine", lambda: None)
    monkeypatch.setattr(stationctl, "restore_linux", lambda: ["restored"])
    present = tmp_path / "logs"
    present.mkdir()
    monkeypatch.setattr(
        stationctl, "MOUNTPOINTS", {str(tmp_path / "opt/orbit"): "stage", str(present): "logs"}
    )
    monkeypatch.setattr(stationctl, "FRAMEWORK_PYTHON", str(tmp_path / "x/y"))
    monkeypatch.setattr(stationctl, "purelibs", lambda: [str(tmp_path / "lib/site")])
    return root


def _lane(lane_id: str, **fields: object) -> dict[str, object]:
    return {"id": lane_id, "cpus": 2, "memory_mb": 4096, "overhead_mb": 512, **fields}


def test_a_lane_is_admitted_only_while_the_machine_and_the_runs_lanes_have_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stationctl, "machine", lambda: (8, 16000))
    present = [_lane("a"), _lane("b")]
    assert stationctl.admits(present, cpus=2, memory_mb=4096, overhead_mb=512, most=3) is None
    assert "most" in str(stationctl.admits(present, cpus=1, memory_mb=1, overhead_mb=0, most=2))
    assert "CPUs" in str(stationctl.admits(present, cpus=5, memory_mb=1, overhead_mb=0, most=9))
    # The system's per-Lane overhead counts as the Task's memory does.
    assert "MiB" in str(stationctl.admits(present, cpus=1, memory_mb=6400, overhead_mb=512, most=9))
    assert stationctl.admits(present, cpus=1, memory_mb=6400, overhead_mb=0, most=9) is None


def test_a_lane_uid_is_never_reused_and_stays_in_its_range() -> None:
    assert stationctl.fresh_uid([0, 1000, 65534]) == stationctl.FIRST_UID
    # An account in the range, and an earlier Lane of this install whose account is gone.
    assert stationctl.fresh_uid([1000, 61190, 61200]) == 61201
    with pytest.raises(stationctl.Refused):
        stationctl.fresh_uid([stationctl.LAST_UID])


def test_each_lane_has_a_loopback_address_of_its_own() -> None:
    addresses = [stationctl.gateway_address(uid) for uid in range(61184, 61184 + 600)]
    assert len(set(addresses)) == len(addresses)
    for address in addresses:
        octets = [int(part) for part in address.split(".")]
        assert octets[0] == 127 and octets[3] not in (0, 255)
    assert "127.0.0.1" not in addresses


def test_a_display_number_taken_by_a_lane_a_lock_or_a_socket_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    locks = {"/tmp/.X91-lock", "/tmp/.X11-unix/X92"}
    monkeypatch.setattr(stationctl.os.path, "lexists", lambda path: path in locks)
    sockets = "0000: 00000002 0 10000 0001 01 1234 @/tmp/.X11-unix/X93\n"
    monkeypatch.setattr(stationctl.Path, "read_text", lambda self: sockets)
    assert stationctl.free_display({90}) == 94


def test_the_lanes_x_cookie_admits_its_display_alone(tmp_path: Path) -> None:
    path = tmp_path / "Xauthority"
    stationctl.write_cookie(path, 93)
    data = path.read_bytes()
    family = struct.unpack(">H", data[:2])[0]
    fields, offset = [], 2
    while offset < len(data):
        (size,) = struct.unpack(">H", data[offset : offset + 2])
        fields.append(data[offset + 2 : offset + 2 + size])
        offset += 2 + size
    assert family == 0xFFFF
    assert fields[1:3] == [b"93", b"MIT-MAGIC-COOKIE-1"] and len(fields[3]) == 16
    assert path.stat().st_mode & 0o777 == 0o600
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError):
        stationctl.write_cookie(link, 93)  # never written through a link
    assert not (tmp_path / "elsewhere").exists()


def test_install_records_what_it_made_and_uninstall_removes_only_that(
    framework: Path, tmp_path: Path
) -> None:
    token = "a" * 32
    status = stationctl.install("sha256:" + "1" * 64, token, None)
    assert status["identity"] == "sha256:" + "1" * 64 and status["runs"] == [token]
    assert (tmp_path / "opt/orbit").is_dir() and (tmp_path / "x/y").is_dir()
    assert (tmp_path / "lib/site").is_dir()  # the machine's Python's packages, overlaid
    assert oct((framework / "state").stat().st_mode & 0o777) == "0o700"
    assert oct((framework / "guestd").stat().st_mode & 0o777) == "0o700"
    made = json.loads((framework / "state/mountpoints").read_text())
    assert str(tmp_path / "logs") not in made  # it was the machine's already
    done = stationctl.uninstall()
    assert "restored" in done
    assert not framework.exists()
    assert not (tmp_path / "opt/orbit").exists() and not (tmp_path / "x").exists()
    assert not (tmp_path / "lib").exists()
    assert (tmp_path / "logs").is_dir()


def test_a_mountpoint_that_is_a_link_is_refused(framework: Path, tmp_path: Path) -> None:
    (tmp_path / "opt").mkdir(exist_ok=True)
    (tmp_path / "opt/orbit").symlink_to(tmp_path)
    with pytest.raises(stationctl.Refused, match="not a directory"):
        stationctl.install("sha256:" + "1" * 64, "a" * 32, None)


def test_a_run_counts_as_alive_while_held_or_new(framework: Path) -> None:
    stationctl.install("sha256:" + "1" * 64, "a" * 32, None)
    held, stale = "b" * 32, "c" * 32
    for token in (held, stale):
        stationctl.register_run(token)
    old = {"since": 0}
    for token in (held, stale):
        (framework / "state/runs" / token).write_text(json.dumps(old))
    descriptor = os.open(framework / "state/runs" / held, os.O_RDONLY)
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    try:
        assert stationctl.live_runs() == ["a" * 32, held]
    finally:
        os.close(descriptor)
    assert stationctl.live_runs() == ["a" * 32]


def test_a_run_of_another_engine_is_never_joined_while_in_use(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stationctl.install("sha256:" + "1" * 64, "a" * 32, None)
    with pytest.raises(stationctl.Refused, match="another engine"):
        stationctl.join("sha256:" + "2" * 64, "b" * 32)
    monkeypatch.setattr(stationctl, "live_runs", list)
    with pytest.raises(SystemExit) as ended:
        stationctl.join("sha256:" + "2" * 64, "b" * 32)
    assert ended.value.code == 4 and not framework.exists()


def test_a_lock_is_removed_only_while_no_process_holds_it(tmp_path: Path) -> None:
    """apport's lock, absent before the Run: removed at its end unless an apport holds it,
    and never through a link."""
    lock = tmp_path / "apport.lock"
    assert not stationctl.remove_unheld_lock(str(lock))
    lock.write_text("")
    link = tmp_path / "link.lock"
    link.symlink_to(lock)
    assert not stationctl.remove_unheld_lock(str(link))
    hold = (
        "import fcntl, os, sys, time\n"
        "fcntl.lockf(os.open(sys.argv[1], os.O_RDWR), fcntl.LOCK_EX)\n"
        "print(flush=True)\n"
        "time.sleep(60)\n"
    )
    holder = subprocess.Popen([sys.executable, "-c", hold, str(lock)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout is not None
        holder.stdout.readline()
        assert not stationctl.remove_unheld_lock(str(lock))
        assert lock.exists()
    finally:
        holder.kill()
        holder.wait()
    assert stationctl.remove_unheld_lock(str(lock))
    assert not lock.exists()


def test_a_run_ends_with_the_lanes_left_by_ended_runs_and_the_framework_once_unused(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, gone = "a" * 32, "b" * 32
    stationctl.install("sha256:" + "1" * 64, ours, None)
    lanes = framework / "state/lanes"
    for lane_id, run, kept in (("00000001", ours, False), ("00000002", gone, False)):
        (lanes / f"{lane_id}.json").write_text(json.dumps(_lane(lane_id, run=run, kept=kept)))
    (lanes / "00000003.json").write_text(json.dumps(_lane("00000003", run=None, kept=True)))
    torn: list[str] = []

    def teardown(lane_id: str) -> list[str]:
        torn.append(lane_id)
        (lanes / f"{lane_id}.json").unlink()
        return [f"teardown {lane_id}"]

    monkeypatch.setattr(stationctl, "teardown", teardown)
    monkeypatch.setattr(stationctl, "machine_lock", lambda held=False: _nothing())
    left = stationctl.leave(ours)
    assert sorted(torn) == ["00000001", "00000002"]
    assert left["uninstalled"] is False  # the kept Lane holds it
    assert stationctl.discard("00000003")["uninstalled"] is True
    assert not framework.exists()


def _nothing():  # type: ignore[no-untyped-def]
    import contextlib

    return contextlib.nullcontext()


def test_what_a_lane_owns_is_removed_and_links_are_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not the Lane's to lose")
    top = tmp_path / "tmp"
    (top / "left/nested").mkdir(parents=True)
    (top / "left/nested/file").write_text("x")
    (top / "left/to-outside").symlink_to(outside)
    (top / "etc-link").symlink_to(outside / "keep.txt")
    monkeypatch.setattr(stationctl, "mounts", lambda: [(str(top), "tmpfs", "rw")])
    monkeypatch.setattr(stationctl, "STATE", tmp_path / "state")
    done = stationctl.remove_owned(os.getuid(), os.getgid())
    assert not (top / "left").exists() and not os.path.lexists(top / "etc-link")
    assert (outside / "keep.txt").read_text() == "not the Lane's to lose"
    assert any(line.endswith("left/") for line in done)


def test_lane_mounts_are_its_fuse_mounts_and_those_below_its_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        stationctl,
        "mounts",
        lambda: [
            ("/", "ext4", "rw"),
            ("/home/orbit_1/.orbit/run/doc", "fuse.portal", "rw,user_id=61184,group_id=1016"),
            ("/home/orbit_1/mnt/a", "tmpfs", "rw"),
            ("/run/user/1000/doc", "fuse.portal", "rw,user_id=1000"),
            ("/media/x", "fuse.sshfs", "rw,user_id=611840"),
        ],
    )
    assert stationctl.lane_mounts(61184, "/home/orbit_1") == [
        "/home/orbit_1/mnt/a",
        "/home/orbit_1/.orbit/run/doc",
    ]


def test_only_units_a_lane_woke_are_stopped_at_the_end() -> None:
    journal = "\n".join(
        [
            "Activating via systemd: service name='org.freedesktop.UPower' unit='upower.service' "
            "requested by ':1.80' (uid=61184 pid=2343 comm=\"xfce4-power-manager\")",
            "Activating via systemd: service name='org.freedesktop.ColorManager' "
            "unit='colord.service' requested by ':1.81' (uid=1000 pid=2344 comm=\"x\")",
            "Activating via systemd: service name='org.freedesktop.Accounts' "
            "unit='accounts-daemon.service' requested by ':1.82' (uid=61184 pid=2 comm=\"x\")",
        ]
    )
    before = {"accounts-daemon.service": "active", "upower.service": "inactive"}
    assert stationctl.woken_units(journal, {"61184"}, before) == ["upower.service"]


def test_a_lanes_namespace_makes_the_engines_paths_its_own(framework: Path, tmp_path: Path) -> None:
    """Binds of the Lane's own directories, and overlays, its own too, on the framework's
    Python and the machine's Python packages, so what the episode adds there is the Lane's."""
    stationctl.install("sha256:" + "1" * 64, "a" * 32, None)
    record = {"id": "0a1b2c3d"}
    script = stationctl.namespace_script(record)
    own = framework / "lanes" / "0a1b2c3d"
    assert f"mount --bind {own}/stage {tmp_path}/opt/orbit" in script
    assert f"lowerdir={framework}/python,upperdir={own}/overlays/python/upper" in script
    assert f"lowerdir={tmp_path}/lib/site,upperdir={own}/overlays/purelib0/upper" in script
    assert script.endswith(f" {tmp_path}/lib/site")
    assert stationctl.namespace_unit("0a1b2c3d") == "orbit-0a1b2c3d-ns.service"
