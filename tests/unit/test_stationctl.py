"""stationctl's own logic, which runs on a Station as root: the queue and admission, uids,
addresses, the X cookie, framework versions, the record of runs and mountpoints, and what it
deletes and what it never follows.
Everything that changes a real machine is checked live by the station conformance suite."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from orbit.run.providers.station import stationctl

pytestmark = pytest.mark.unit


VERSION, OTHER = "1" * 16, "2" * 16
IDENTITY, OTHER_IDENTITY = "sha256:" + "1" * 64, "sha256:" + "2" * 64


@pytest.fixture
def framework(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A framework version below ``tmp_path`` in place of the machine's, with stand-ins for
    the paths every Lane's namespace binds; the machine's directory is its parent."""
    station = tmp_path / "opt" / "orbit-station"
    root = station / VERSION
    (root / "guestd").mkdir(parents=True)
    monkeypatch.setattr(stationctl, "ROOT", root)
    monkeypatch.setattr(stationctl, "STATION", station)
    monkeypatch.setattr(stationctl, "IDENTITY", root / "identity")
    monkeypatch.setattr(stationctl, "STATE", station / "state")
    monkeypatch.setattr(stationctl, "LANES", station / "state" / "lanes")
    monkeypatch.setattr(stationctl, "RUNS", station / "state" / "runs")
    monkeypatch.setattr(stationctl, "QUEUE", station / "state" / "queue")
    monkeypatch.setattr(stationctl, "LANE_DIRS", station / "lanes")
    monkeypatch.setattr(stationctl, "record_machine", lambda: None)
    monkeypatch.setattr(stationctl, "record_linux", lambda: None)
    monkeypatch.setattr(stationctl, "sweep_linux", lambda: ["swept"])
    present = tmp_path / "logs"
    present.mkdir()
    monkeypatch.setattr(
        stationctl, "MOUNTPOINTS", {str(tmp_path / "opt/orbit"): "stage", str(present): "logs"}
    )
    monkeypatch.setattr(stationctl, "FRAMEWORK_PYTHON", str(tmp_path / "x/y"))
    monkeypatch.setattr(stationctl, "X11_SOCKETS", str(tmp_path / "X11-unix"))
    monkeypatch.setattr(stationctl, "purelibs", lambda: [str(tmp_path / "lib/site")])
    monkeypatch.setattr(stationctl, "machine_lock", lambda held=False: contextlib.nullcontext())
    return root


def _lane(lane_id: str, **fields: object) -> dict[str, object]:
    return {"id": lane_id, "cpus": 2, "memory_mb": 4096, "desktop_mb": 512, **fields}


def test_a_lane_is_admitted_only_while_the_machine_and_the_runs_lanes_have_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stationctl, "machine", lambda: (8, 16000))
    monkeypatch.setattr(stationctl, "outside_lanes_mb", lambda present: 0)
    present = [_lane("a"), _lane("b")]
    assert stationctl.admits(present, cpus=2, memory_mb=4096, desktop_mb=512, most=3) is None
    assert "most" in str(stationctl.admits(present, cpus=1, memory_mb=1, desktop_mb=0, most=2))
    assert "CPUs" in str(stationctl.admits(present, cpus=5, memory_mb=1, desktop_mb=0, most=9))
    # The desktop's cost counts as the Task's memory does.
    assert "MiB" in str(stationctl.admits(present, cpus=1, memory_mb=6400, desktop_mb=512, most=9))
    assert stationctl.admits(present, cpus=1, memory_mb=6400, desktop_mb=0, most=9) is None


def test_memory_the_machines_own_programs_use_is_not_a_lanes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Free memory is measured: what the machine's programs outside Lanes use now is taken
    out, so fewer Lanes open; yet with no Lane open one that fits the machine always does."""
    monkeypatch.setattr(stationctl, "machine", lambda: (8, 16000))
    monkeypatch.setattr(stationctl, "outside_lanes_mb", lambda present: 10000)
    one = [_lane("a", memory_mb=2048, desktop_mb=200)]
    why = stationctl.admits(one, cpus=1, memory_mb=4096, desktop_mb=200, most=9)
    assert why is not None and "its own programs use 10000" in why and "3752 are free" in why
    assert stationctl.admits(one, cpus=1, memory_mb=3500, desktop_mb=200, most=9) is None
    # The floor: alone on the machine, whatever else uses its memory.
    assert stationctl.admits([], cpus=1, memory_mb=15000, desktop_mb=512, most=1) is None
    assert stationctl.admits([], cpus=1, memory_mb=16000, desktop_mb=512, most=1) is not None


def test_what_lanes_use_is_measured_from_their_slices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Lane's use is its slice's memory less its file cache, which ``MemAvailable`` counts as
    free too; what is left of the machine's used memory is its own programs'."""
    group = tmp_path / "orbit.slice" / "orbit-a.slice"
    group.mkdir(parents=True)
    (group / "memory.current").write_text(f"{600 << 20}\n")
    (group / "memory.stat").write_text(
        f"anon {300 << 20}\nactive_file {100 << 20}\ninactive_file {100 << 20}\n"
    )
    monkeypatch.setattr(stationctl, "LANE_SLICES", tmp_path / "orbit.slice")
    assert stationctl.lane_usage_mb({"slice": "orbit-a.slice"}) == 400
    assert stationctl.lane_usage_mb({"slice": "orbit-gone.slice"}) == 0
    monkeypatch.setattr(
        stationctl, "meminfo", lambda: {"MemTotal": 16000 << 10, "MemAvailable": 12000 << 10}
    )
    present = [{"slice": "orbit-a.slice"}]
    assert stationctl.outside_lanes_mb_linux(present) == 4000 - 400


def test_the_desktops_cost_is_the_most_measured_on_the_machine(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (framework.parent / "state").mkdir()
    assert stationctl.desktop_mb(512) == 512  # the system's own until a Lane is measured
    lanes = framework.parent / "state" / "lanes"
    lanes.mkdir()
    for lane_id in ("0000000a", "0000000b"):
        (lanes / f"{lane_id}.json").write_text(json.dumps(_lane(lane_id, slice="s")))
    used = {"0000000a": 180, "0000000b": 150}
    monkeypatch.setattr(stationctl, "desktop_usage_mb", lambda record: used[record["id"]])
    assert stationctl.measure("0000000a") == {"desktop_mb": 180, "largest": 180}
    assert stationctl.measure("0000000b") == {"desktop_mb": 150, "largest": 180}
    assert stationctl.desktop_mb(512) == 180


def test_a_lane_uid_goes_round_its_range_past_accounts_and_unswept_lanes() -> None:
    first, last = stationctl.FIRST_UID, stationctl.LAST_UID
    assert stationctl.next_uid({0, 1000, 65534}, None) == first
    # After the last one handed out, past an account in the range.
    assert stationctl.next_uid({first + 7}, first + 6) == first + 8
    # Round to the range's start, past a Lane not yet swept.
    assert stationctl.next_uid({first}, last) == first + 1
    with pytest.raises(stationctl.Refused):
        stationctl.next_uid(set(range(first, last + 1)), None)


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
    status = stationctl.install(IDENTITY, token, None)
    assert status["identity"] == IDENTITY and status["runs"] == [token]
    assert status["versions"] == [VERSION] and status["done"] == ["swept"]
    assert (tmp_path / "opt/orbit").is_dir() and (tmp_path / "x/y").is_dir()
    assert (tmp_path / "lib/site").is_dir()  # the machine's Python's packages, overlaid
    assert (tmp_path / "X11-unix").stat().st_mode & 0o7777 == 0o1777
    assert oct((framework.parent / "state").stat().st_mode & 0o777) == "0o700"
    assert oct((framework / "guestd").stat().st_mode & 0o777) == "0o700"
    made = json.loads((framework.parent / "state/mountpoints").read_text())
    assert str(tmp_path / "logs") not in made  # it was the machine's already
    # A Run's end leaves the framework installed; uninstall waits for no Run to use it.
    assert stationctl.leave(token) == {"done": ["swept"]}
    assert framework.is_dir()
    done = stationctl.uninstall()
    assert "swept" in done
    assert not framework.parent.exists()
    assert not (tmp_path / "opt/orbit").exists() and not (tmp_path / "x").exists()
    assert not (tmp_path / "lib").exists() and not (tmp_path / "X11-unix").exists()
    assert (tmp_path / "logs").is_dir()


def test_a_mountpoint_that_is_a_link_is_refused(framework: Path, tmp_path: Path) -> None:
    (tmp_path / "opt/orbit").symlink_to(tmp_path)
    with pytest.raises(stationctl.Refused, match="not a directory"):
        stationctl.install(IDENTITY, "a" * 32, None)


def test_a_run_counts_as_alive_while_held_or_new(framework: Path) -> None:
    stationctl.install(IDENTITY, "a" * 32, None)
    held, stale = "b" * 32, "c" * 32
    for token in (held, stale):
        stationctl.register_run(token, IDENTITY)
    old = {"since": 0}
    for token in (held, stale):
        (framework.parent / "state/runs" / token).write_text(json.dumps(old))
    descriptor = os.open(framework.parent / "state/runs" / held, os.O_RDONLY)
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    try:
        assert stationctl.live_runs() == ["a" * 32, held]
    finally:
        os.close(descriptor)
    assert stationctl.live_runs() == ["a" * 32]


def test_engines_frameworks_share_the_machine_and_one_nothing_uses_goes(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each engine's framework is a version of its own; a Run of one engine begins beside
    another's, and a version no live Run registered and no Lane was made by goes when a Run
    begins."""
    stationctl.install(IDENTITY, "a" * 32, None)
    station = framework.parent
    other = station / OTHER
    (other / "guestd").mkdir(parents=True)
    (other / "identity").write_text(OTHER_IDENTITY + "\n")
    monkeypatch.setattr(stationctl, "ROOT", other)
    monkeypatch.setattr(stationctl, "IDENTITY", other / "identity")
    assert stationctl.join(OTHER_IDENTITY, "b" * 32)["versions"] == [VERSION, OTHER]
    with pytest.raises(stationctl.Refused, match="holds framework"):
        stationctl.join(IDENTITY, "c" * 32)
    # A kept Lane of the first keeps its framework once its Run has gone.
    (station / "state/lanes/0000000a.json").write_text(
        json.dumps(_lane("0000000a", kept=True, run=None, framework=IDENTITY))
    )
    (station / "state/runs" / ("a" * 32)).unlink()
    assert stationctl.begin(OTHER_IDENTITY, "b" * 32)["versions"] == [VERSION, OTHER]
    (station / "state/lanes/0000000a.json").unlink()
    (station / (VERSION + ".unpacking")).mkdir()
    began = stationctl.begin(OTHER_IDENTITY, "b" * 32)
    assert began["versions"] == [OTHER] and not (station / (VERSION + ".unpacking")).exists()
    assert any(VERSION in line for line in began["done"])


def test_a_run_windows_refuses_never_registers(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Run whose Remote Desktop accepts no connections fails before it holds a place on the
    machine, so it neither blocks an uninstall nor counts as running."""

    def refuse() -> list[str]:
        raise stationctl.Refused("restart the machine once")

    monkeypatch.setattr(stationctl.sys, "platform", "win32")
    monkeypatch.setattr(stationctl, "begin_windows", refuse)
    (framework.parent / "state" / "runs").mkdir(parents=True)
    with pytest.raises(stationctl.Refused, match="restart"):
        stationctl.begin(IDENTITY, "a" * 32)
    assert stationctl.live_runs() == []


def test_what_windows_writes_of_a_torn_down_lane_is_swept_for_ten_minutes(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wlidsvc writes IdentityCRL records of an account minutes after it is gone: each sweep
    removes them again, until its Lane was torn down long enough ago."""
    state = framework.parent / "state"
    state.mkdir()
    now = time.time()
    torn = [["orbit_old", "S-1-5-21-1-1001", now - 3600], ["orbit_new", "S-1-5-21-1-1002", now]]
    (state / "torn-down.json").write_text(json.dumps(torn))
    swept: list[str] = []
    monkeypatch.setattr(
        stationctl,
        "registry_residue",
        lambda sid: swept.append(sid) or {"removed": [f"IdentityCRL\\{sid}"]},
    )
    done = stationctl.sweep_torn_down(now - stationctl.LATE_WRITES_SEC)
    assert swept == ["S-1-5-21-1-1001", "S-1-5-21-1-1002"] and len(done) == 2
    assert json.loads((state / "torn-down.json").read_text()) == [torn[1]]
    stationctl.sweep_torn_down(float("inf"))
    assert json.loads((state / "torn-down.json").read_text()) == []


def test_what_windows_keeps_of_a_deleted_account_is_found_by_its_sid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keys named by the SID, in braces too, values named by it below any key a pattern
    names, and values whose data begins with it go; the machine's own accounts' stay."""
    sid, other = "S-1-5-21-1-2-3-1010", "S-1-5-21-1-2-3-1001"
    search = r"SOFTWARE\Microsoft\Windows Search\Gather\Windows\SystemIndex\Sites"
    edge = r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\ClientStateMedium"
    arp = r"SOFTWARE\Microsoft\Windows\CurrentVersion\UFH\ARP"
    keys = {search: ["{" + sid + "}", "{" + other + "}"], edge: ["{56EB18F8}"]}
    values = {
        edge + r"\{56EB18F8}\LastWasDefault": [(sid, 1, 11), (other, 2, 11)],
        arp: [("64", [sid + r"\Software\OneDrive", "x"], 7), ("1", ["Software\\Edge"], 7)],
    }
    deleted: list[str] = []
    monkeypatch.setattr(stationctl, "_key_names", lambda path: keys.get(path, []))
    monkeypatch.setattr(stationctl, "_key_values", lambda path: values.get(path, []))
    monkeypatch.setattr(stationctl, "delete_key_tree", lambda path: deleted.append(path) or True)
    monkeypatch.setattr(
        stationctl, "_delete_value", lambda path, name: deleted.append(f"{path} [{name}]")
    )
    monkeypatch.setattr(stationctl, "restore_logonui", lambda only_if_sid: [])
    stationctl.registry_residue(sid)
    assert sorted(deleted) == sorted(
        [
            search + "\\{" + sid + "}",
            edge + r"\{56EB18F8}\LastWasDefault [" + sid + "]",
            arp + " [64]",
        ]
    )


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


def test_a_run_ends_with_the_lanes_left_by_ended_runs_and_the_framework_stays(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, gone = "a" * 32, "b" * 32
    stationctl.install(IDENTITY, ours, None)
    lanes = framework.parent / "state/lanes"
    for lane_id, run, kept in (("00000001", ours, False), ("00000002", gone, False)):
        (lanes / f"{lane_id}.json").write_text(json.dumps(_lane(lane_id, run=run, kept=kept)))
    (lanes / "00000003.json").write_text(json.dumps(_lane("00000003", run=None, kept=True)))
    torn: list[str] = []

    def teardown(lane_id: str) -> list[str]:
        torn.append(lane_id)
        (lanes / f"{lane_id}.json").unlink()
        return [f"teardown {lane_id}"]

    monkeypatch.setattr(stationctl, "teardown", teardown)
    left = stationctl.leave(ours)
    assert sorted(torn) == ["00000001", "00000002"]
    assert "swept" not in left["done"]  # the kept Lane is open: nothing is swept yet
    with pytest.raises(stationctl.Refused, match="1 kept Lanes"):
        stationctl.uninstall_station()
    assert stationctl.discard("00000003")["done"] == ["teardown 00000003", "swept"]
    assert framework.is_dir()
    assert stationctl.uninstall_station()["done"][0] == "swept"
    assert not framework.parent.exists()


def test_uninstall_removes_the_lanes_of_a_run_that_ended_unannounced(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Run that lost the machine never left it: its Lane does not keep the framework."""
    gone = "b" * 32
    stationctl.install(IDENTITY, gone, None)
    (stationctl.RUNS / gone).write_text(json.dumps({"since": 0}))  # registered long ago
    lanes = framework.parent / "state/lanes"
    (lanes / "00000001.json").write_text(json.dumps(_lane("00000001", run=gone, kept=False)))
    torn: list[str] = []

    def teardown(lane_id: str) -> list[str]:
        torn.append(lane_id)
        (lanes / f"{lane_id}.json").unlink()
        return [f"teardown {lane_id}"]

    monkeypatch.setattr(stationctl, "teardown", teardown)
    done = stationctl.uninstall_station()["done"]
    assert torn == ["00000001"]
    assert done[0] == "teardown 00000001"
    assert not framework.parent.exists()


def test_requests_open_lanes_first_come_first_served(
    framework: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the request at the head of the queue opens a Lane; a request whose caller left, or
    whose Run ended, leaves the queue, and one nobody holds is gone from it."""
    stationctl.install(IDENTITY, "a" * 32, None)
    monkeypatch.setattr(stationctl, "ADMISSION_RETRY_SEC", 0.05)
    monkeypatch.setattr(stationctl, "machine", lambda: (8, 16000))
    monkeypatch.setattr(stationctl, "outside_lanes_mb", lambda present: 0)
    lanes = framework.parent / "state/lanes"

    def made(lane_id: str, present: list[dict[str, object]]) -> dict[str, object]:
        return {"id": lane_id, "user": f"orbit_{lane_id}", "slice": ""}

    monkeypatch.setattr(stationctl, "create_linux", made)
    monkeypatch.setattr(stationctl, "prepare_linux", lambda record, tasks_max: None)
    queue = framework.parent / "state/queue"
    # An earlier request, held by its waiting create, of a live Run.
    first = queue / "0000000f"
    first.write_text(json.dumps({"run": "a" * 32, "since": 0}))
    holder = os.open(first, os.O_RDONLY)
    fcntl.flock(holder, fcntl.LOCK_SH)
    # One nobody holds any more.
    (queue / "0000000e").write_text(json.dumps({"run": "a" * 32, "since": -1}))
    ended = threading.Event()
    result: dict[str, object] = {}
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda line, **_: printed.append(line))

    asked = {"token": "a" * 32, "episode": "e", "cpus": 2, "memory_mb": 4096}
    sizes = {"desktop_default_mb": 512, "most": 3, "tasks_max": 100}

    def wait() -> None:
        result.update(stationctl.create("0000000b", **asked, **sizes, ended=ended))

    waiting = threading.Thread(target=wait)
    waiting.start()
    try:
        deadline = time.monotonic() + 5
        while not printed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert printed and "1 earlier request" in printed[0]
        assert not (queue / "0000000e").exists()
        assert not result
    finally:
        os.close(holder)  # the earlier request's caller left
    waiting.join(5)
    assert result["id"] == "0000000b" and result["desktop_mb"] == 512
    assert result["framework"] == IDENTITY
    assert (lanes / "0000000b.json").exists() and not list(queue.iterdir())
    # A request whose caller leaves while it waits is refused and leaves the queue.
    gone = threading.Event()
    gone.set()
    monkeypatch.setattr(stationctl, "admits", lambda *args, **kwargs: "no room")
    with pytest.raises(stationctl.Refused, match="withdrawn"):
        stationctl.create("0000000c", **asked, **sizes, ended=gone)
    assert not list(queue.iterdir())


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
    stationctl.install(IDENTITY, "a" * 32, None)
    record = {"id": "0a1b2c3d"}
    script = stationctl.namespace_script(record)
    own = framework.parent / "lanes" / "0a1b2c3d"
    assert f"mount --bind {own}/stage {tmp_path}/opt/orbit" in script
    assert f"lowerdir={framework}/python,upperdir={own}/overlays/python/upper" in script
    assert f"lowerdir={tmp_path}/lib/site,upperdir={own}/overlays/purelib0/upper" in script
    assert script.endswith(f" {tmp_path}/lib/site")
    assert stationctl.namespace_unit("0a1b2c3d") == "orbit-0a1b2c3d-ns.service"


def test_a_program_the_machine_lacks_fails_as_the_shells_would() -> None:
    done = stationctl.run("orbit-no-such-program", "-r")
    assert done.returncode == 127 and "not found" in done.stderr
