"""A macOS Station on the Host: the backend's commands and environment, the Run's resolution,
the memory watch, and stationctl's macOS logic.
What only a Mac shows (Screen Sharing, the directory service) is checked live by the station
conformance suite."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from orbit.core.capability import Arch
from orbit.core.config import StationProviderConfig
from orbit.core.errors import ProviderCapabilityError
from orbit.core.sandbox import DesktopResolution, ImageRef, SandboxRequest
from orbit.core.taskspec import ImageKind, NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.run.providers.station import StationProvider, stationctl
from orbit.run.providers.station.machine import Facts, Lane, Machine
from orbit.run.providers.station.macos import RESOLUTION, ROOT, WATCHER, MacosBackend

pytestmark = pytest.mark.unit

FACTS = Facts(
    os=OperatingSystem.MACOS,
    arch=Arch.ARM64,
    cpus=12,
    memory_mb=16384,
    free_mb=200000,
    missing=(),
    framework="",
)
LANE = Lane(
    id="0a1b2c3d",
    user="orbit_0a1b2c3d",
    uid=600,
    home="/Users/orbit_0a1b2c3d",
    display=0,
    slice="",
    address="127.79.0.1",
    kept=False,
)


async def _request(provider: StationProvider, **overrides: Any) -> SandboxRequest:
    image = await provider.prepare_image(ImageRef(kind=ImageKind.VM, reference="macos"))
    base: dict[str, Any] = {
        "episode_id": "e",
        "prepared_image": image,
        "os": OperatingSystem.MACOS,
        "resources": Resources(cpus=2, memory_mb=4096),
        "network": NetworkPolicy(mode=NetworkMode.OPEN),
        "desktop_resolution": RESOLUTION,
    }
    return SandboxRequest(**(base | overrides))


# --- the backend --------------------------------------------------------------------------


async def test_a_run_of_another_resolution_is_refused_before_a_lane_is_made() -> None:
    """Screen Sharing gives a session of its own one display size, so a Run that asks
    another is refused at preflight, and a request at create, before anything is made."""
    provider = StationProvider(
        StationProviderConfig(host="203.0.113.7", user="admin"),
        desktop_resolution=DesktopResolution(width=1366, height=768),
    )
    provider._facts = FACTS
    provider._backend = MacosBackend()
    with pytest.raises(ProviderCapabilityError, match="1920x1080"):
        await provider.preflight()
    request = await _request(provider, desktop_resolution=DesktopResolution())
    with pytest.raises(ProviderCapabilityError, match=r'desktop_resolution = "1920x1080"'):
        await provider.create(request)


def test_guestd_runs_as_root_in_the_lanes_own_login_session() -> None:
    backend = MacosBackend()
    request_env = {"TASK_VARIABLE": "1"}

    class Request:
        env = request_env

    environment = backend.environment(LANE, Request(), "http://127.79.0.1:7412/x")  # type: ignore[arg-type]
    # The Lane's own Python first, never the Mac's /usr/bin/python3.
    assert environment["PATH"].split(":")[0] == f"{ROOT}/lanes/{LANE.id}/bin"
    # The relay's socket itself, never the link in the Lane's home, which the Lane controls.
    assert environment["ORBIT_SCREEN_SOCKET"] == f"{ROOT}/lanes/{LANE.id}/screen.sock"
    assert environment["ORBIT_AGENT_USER"] == LANE.user
    assert environment["ORBIT_GATEWAY_URL"] == "http://127.79.0.1:7412/x"
    assert environment["TASK_VARIABLE"] == "1"
    assert "ORBIT_CUA_DRIVER" not in environment
    assert backend.stage_root(LANE) == f"{ROOT}/lanes/{LANE.id}/stage"
    assert not backend.own_paths


async def test_the_probe_names_what_the_mac_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    """What the Mac lacks, by name; the framework versions installed, another engine's taken
    until this one's is; the desktop's cost as measured there."""
    said = "\n".join(
        [
            "kernel=Darwin",
            "arch=arm64",
            "cpus=12",
            "memory_kb=16777216",
            "free_kb=300000000",
            "details=macOS 27.0 26A425",
            "missing= lockf",
            f"framework={'1' * 16} ",
            "desktop_mb=3410",
        ]
    )

    async def run(self: Machine, remote: str, **_: Any) -> tuple[int, str, str]:
        return 0, said, ""

    monkeypatch.setattr(Machine, "run", run)
    backend = MacosBackend()
    facts = await backend.probe(Machine(host="h", user="admin"))
    assert (facts.os, facts.arch, facts.cpus, facts.memory_mb) == (
        OperatingSystem.MACOS,
        Arch.ARM64,
        12,
        16384,
    )
    assert facts.missing == ("lockf",)
    assert (facts.framework, backend.home) == ("1" * 16, f"{ROOT}/{'1' * 16}")
    assert backend.desktop_cost(facts) == 3410

    intel = said.replace("arch=arm64", "arch=x86_64")

    async def run_intel(self: Machine, remote: str, **_: Any) -> tuple[int, str, str]:
        return 0, intel, ""

    monkeypatch.setattr(Machine, "run", run_intel)
    with pytest.raises(ProviderCapabilityError, match="Apple silicon"):
        await MacosBackend().probe(Machine(host="h", user="admin"))


def test_the_memory_watch_is_one_program_of_the_standard_library() -> None:
    compile(WATCHER, "watcher", "exec")
    assert "import" in WATCHER and "ctypes" in WATCHER
    # It never ends the session's login window, which would end the session.
    assert "loginwindow" in WATCHER


# --- stationctl on a Mac ------------------------------------------------------------------


def test_a_macs_lane_uids_and_addresses_have_their_own_range() -> None:
    """From 600, above the accounts macOS hands out, going round to 600 after 999, past
    accounts and Lanes not yet swept."""
    first, last = stationctl.MACOS_FIRST_UID, stationctl.MACOS_LAST_UID
    assert stationctl.next_uid({501, 600, 601}, None, first, last) == 602
    assert stationctl.next_uid({600}, last, first, last) == 601
    assert stationctl.gateway_address(600, first) == "127.79.0.1"
    with pytest.raises(stationctl.Refused):
        stationctl.next_uid(set(range(first, last + 1)), None, first, last)


def test_loginwindow_is_put_back_as_the_run_found_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import plistlib

    monkeypatch.setattr(stationctl, "STATE", tmp_path)
    monkeypatch.setattr(stationctl, "loginwindow_lock", contextlib.nullcontext)
    (tmp_path / "loginwindow.plist").write_bytes(
        plistlib.dumps({"lastUserName": "owner", "AccountInfo": {"MaximumUsers": 1}})
    )
    now = {
        "lastUserName": "orbit_0a1b2c3d",
        "AccountInfo": {
            "MaximumUsers": 3,
            "FirstLogins": {"owner": 1, "orbit_0a1b2c3d": 1},
            "OnConsole": {"orbit_0a1b2c3d": 1},
        },
        "RecentUsers": ["orbit_0a1b2c3d"],
    }
    written: list[dict[str, Any]] = []
    monkeypatch.setattr(stationctl, "_loginwindow", lambda: (now, written.append))
    assert len(stationctl.forget_login_macos("orbit_0a1b2c3d")) == 3
    assert "RecentUsers" not in now
    assert now["AccountInfo"]["FirstLogins"] == {"owner": 1}
    stationctl.restore_loginwindow()
    assert now["lastUserName"] == "owner" and now["AccountInfo"]["MaximumUsers"] == 1
    assert len(written) == 2


def test_ats_counter_and_lock_go_back_once_no_job_is_queued(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Lane's first ``at`` job creates the spool's counter and lock, which the uninstall
    removes, or puts back as they were, once no job is left."""
    jobs, state = tmp_path / "jobs", tmp_path / "state"
    jobs.mkdir()
    state.mkdir()
    monkeypatch.setattr(stationctl, "_AT_JOBS", str(jobs))
    monkeypatch.setattr(stationctl, "STATE", state)
    (jobs / ".SEQ").write_text("0001a\n")
    (jobs / ".lockfile").write_text("")
    (jobs / "a0001a01b2c3d4").write_text("job")
    assert stationctl.restore_at([]) == []
    (jobs / "a0001a01b2c3d4").unlink()
    assert len(stationctl.restore_at([])) == 2
    assert sorted(entry.name for entry in jobs.iterdir()) == []
    (state / "at.SEQ").write_text("00003\n")
    (jobs / ".SEQ").write_text("00005\n")
    assert stationctl.restore_at([".SEQ"]) == ["restored at's job counter"]
    assert (jobs / ".SEQ").read_text() == "00003\n"


# --- measured memory, the framework and the sweep on a Mac ----------------------------------


def test_a_lanes_use_is_not_the_macs_own_and_pressure_holds_the_next_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What the Mac's own programs use is its memory in use less the Lanes' footprints; while
    macOS reports memory pressure no Lane opens beside another, yet one always opens alone."""
    # HOST_VM_INFO64_COUNT: what host_statistics64 fills.
    assert ctypes.sizeof(stationctl._VmStatistics64) == 38 * 4
    monkeypatch.setattr(stationctl, "memory_used_macos", lambda: 11000)
    monkeypatch.setattr(stationctl, "uid_footprint_mb", lambda uid: {600: 3000, 601: 500}[uid])
    present = [{"uid": 600, "cpus": 1, "memory_mb": 1024, "desktop_mb": 3584}]
    assert stationctl.outside_lanes_mb_macos(present) == 8000
    assert stationctl.outside_lanes_mb_macos([*present, {"uid": 601}]) == 7500
    monkeypatch.setattr(stationctl.sys, "platform", "darwin")
    monkeypatch.setattr(stationctl, "machine", lambda: (12, 16384))
    monkeypatch.setattr(stationctl, "outside_lanes_mb", lambda present: 4000)
    monkeypatch.setattr(stationctl, "pressure_macos", lambda: None)
    fits = {"cpus": 1, "memory_mb": 1024, "desktop_mb": 3584, "most": 3}
    assert stationctl.admits(present, **fits) is None
    monkeypatch.setattr(stationctl, "pressure_macos", lambda: "warn")
    assert "warn memory pressure" in str(stationctl.admits(present, **fits))
    assert stationctl.admits([], **fits) is None


@pytest.fixture
def mac_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Mac's station directory below ``tmp_path``, with launchctl and the directory service
    stood in for: Screen Sharing off until it is enabled."""
    station = tmp_path / "opt" / "orbit-station"
    for version in ("1" * 16, "2" * 16):
        (station / version / "python").mkdir(parents=True)
    (station / "state").mkdir()
    monkeypatch.setattr(stationctl, "ROOT", station / ("1" * 16))
    monkeypatch.setattr(stationctl, "STATE", station / "state")
    monkeypatch.setattr(stationctl, "MACOS_FRAMEWORK_PYTHON", str(tmp_path / "opt/orbit-python"))
    monkeypatch.setattr(stationctl, "MACOS_VERIFIER_PARENT", str(tmp_path / "opt/orbit/logs"))
    enabled: list[bool] = [False]

    def system(*argv: str, check: bool = False) -> Any:
        if argv[:2] == ("launchctl", "enable"):
            enabled[0] = True
        elif argv[:2] == ("launchctl", "disable"):
            enabled[0] = False
        listed = '"com.apple.screensharing" => ' + ("enabled" if enabled[0] else "disabled")
        stdout = listed if argv[:2] == ("launchctl", "print-disabled") else ""
        code = 0 if argv[:2] != ("launchctl", "print") or enabled[0] else 113
        return subprocess.CompletedProcess(argv, code, stdout, "")

    monkeypatch.setattr(stationctl, "system", system)
    return tmp_path


def test_each_run_points_the_framework_python_at_its_version_and_turns_screen_sharing_on(
    mac_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    station = mac_state / "opt" / "orbit-station"
    link = mac_state / "opt" / "orbit-python"
    assert stationctl.install_macos() == [
        "turned Screen Sharing on, which opens each Lane's login session"
    ]
    assert os.readlink(link) == str(station / ("1" * 16) / "python")
    assert (station / "state" / "screen-sharing").read_text() == "off\n"
    made = json.loads((station / "state" / "mountpoints").read_text())
    assert made == [str(mac_state / "opt/orbit"), str(mac_state / "opt/orbit/logs")]
    # Another engine's Run: its own version's Python; nothing made twice, Screen Sharing on.
    monkeypatch.setattr(stationctl, "ROOT", station / ("2" * 16))
    assert stationctl.install_macos() == []
    assert os.readlink(link) == str(station / ("2" * 16) / "python")
    assert json.loads((station / "state" / "mountpoints").read_text()) == made
    assert (station / "state" / "screen-sharing").read_text() == "off\n"
    # The uninstall turns it off again, as the first install found it.
    assert stationctl.screen_sharing_back() == ["turned Screen Sharing off, as it was before Orbit"]
    assert not stationctl.screen_sharing_enabled()
    # A Python of the machine's own where the engine names it is never replaced.
    link.unlink()
    link.mkdir()
    (station / "state" / "links").write_text("[]")
    with pytest.raises(stationctl.Refused, match="not Orbit's link"):
        stationctl.install_macos()


def test_a_lanes_files_go_and_trial_keeps_its_assets_but_not_references_into_the_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the Lane's uid owns goes, a link removed, never followed; Trial's references into
    the removed home go, and its assets stay for root to take."""
    data = tmp_path / "data"
    refs = data / "Library" / "Trial" / "assets" / "refs"
    refs.mkdir(parents=True)
    (refs / "link-1").symlink_to(tmp_path / "Users" / "orbit_0a1b2c3d" / "gone")
    (refs.parent / "content").write_text("asset")
    left = data / "private" / "tmp" / "left"
    left.mkdir(parents=True)
    (left / "file").write_text("x")
    (left / "etc").symlink_to("/etc")
    monkeypatch.setattr(stationctl, "DATA_VOLUME", str(data))
    monkeypatch.setattr(stationctl, "_TRIAL", f"{data}/Library/Trial/")
    done = stationctl.sweep_uids([os.getuid()])
    assert not left.exists() and os.path.isdir("/etc")
    assert not os.path.lexists(refs / "link-1")
    assert (refs.parent / "content").read_text() == "asset"
    if os.getuid() != 0:  # only root may give it to root
        assert any(line.startswith("LEFT /Library/Trial/") for line in done), done


def _logout_system(sessions: dict[int, int], ran: list[tuple[str, ...]]) -> Any:
    """``system`` on a Mac whose loginwindows are 300 (the console's, uid 501) and 700 (the
    Lane's, uid 600), each in the audit session ``sessions`` gives it; gui/600 in 7."""

    def system(*argv: str, check: bool = False) -> Any:
        ran.append(argv)
        stdout = ""
        if argv[0] == "ps":
            window = "/System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow"
            stdout = f"  501   300 {window}\n  600   700 {window}\n  600   701 /usr/bin/zsh\n"
        elif argv[:2] == ("launchctl", "print"):
            stdout = "gui/600 = {\n\ttype = login\n\tasid = 7\n}\n"
        elif argv[:2] == ("launchctl", "procinfo"):
            stdout = f"audit info\n\tsession id = {sessions[int(argv[2])]}\n\tuid = 600\n"
        return subprocess.CompletedProcess(argv, 0, stdout, "")

    return system


def test_a_lanes_own_loginwindow_logs_its_session_out_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The logout runs in the Lane's session as the Lane, only where that session is its
    loginwindow's alone, and waits for that loginwindow to exit."""
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(stationctl, "system", _logout_system({300: 3, 700: 7}, ran))
    gone = iter([None, ProcessLookupError()])

    def kill(pid: int, signal: int) -> None:
        assert (pid, signal) == (700, 0)
        if (raised := next(gone)) is not None:
            raise raised

    monkeypatch.setattr(stationctl.os, "kill", kill)
    monkeypatch.setattr(stationctl.time, "sleep", lambda _: None)
    assert stationctl.logout_macos(600) == ["logged out the Lane's login session"]
    asked = [argv for argv in ran if argv[:2] == ("launchctl", "asuser")]
    assert len(asked) == 1 and asked[0][2] == "600"
    assert asked[0][-7:] == ("logout-session", "--uid", "600", "--session", "7", "--window", "700")
    # A Lane's loginwindow in another account's session is never asked.
    ran.clear()
    monkeypatch.setattr(stationctl, "system", _logout_system({300: 7, 700: 7}, ran))
    assert stationctl.logout_macos(600)[0].startswith("LEFT the login session of uid 600")
    assert not [argv for argv in ran if argv[:2] == ("launchctl", "asuser")]


def test_the_logout_runs_only_in_the_lanes_own_audit_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Audit:
        def __init__(self, auid: int, asid: int) -> None:
            self.auid, self.asid = auid, asid

        def getaudit_addr(self, info: Any, length: int) -> int:
            ctypes.memmove(info, self.auid.to_bytes(4, "little"), 4)
            ctypes.memmove(ctypes.addressof(info) + 36, self.asid.to_bytes(4, "little"), 4)
            return 0

    def refuse(*_: Any, **__: Any) -> None:
        raise AssertionError("the logout ran")

    monkeypatch.setattr(stationctl.os, "execv", refuse)
    monkeypatch.setattr(stationctl, "apple_event", refuse)
    monkeypatch.setattr(stationctl.os, "setuid", refuse)
    for auid, asid in ((501, 7), (600, 3)):
        monkeypatch.setattr(stationctl, "libsystem", lambda a=auid, s=asid: Audit(a, s))
        with pytest.raises(stationctl.Refused, match="not the Lane's"):
            stationctl.logout_session(600, 7, 700, fast=False)


def test_a_key_bag_left_loaded_keeps_its_uid_from_later_accounts_until_the_mac_restarts(
    mac_state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A uid whose key bag stays loaded with no session goes to no new account, which would take
    the bag over, and once ``KEY_BAG_LIMIT`` stay loaded no Lane opens until the Mac restarts; a
    record of another boot counts for nothing."""
    state = mac_state / "opt" / "orbit-station" / "state"
    monkeypatch.setattr(stationctl, "ACCOUNTS", state / "accounts")
    monkeypatch.setattr(stationctl, "LANES", state / "lanes")
    loaded = {600, 601, 607}
    boot = [1000]
    monkeypatch.setattr(stationctl, "boot_time", lambda: boot[0])
    monkeypatch.setattr(stationctl, "key_bag_loaded", lambda uid: uid in loaded)
    monkeypatch.setattr(stationctl.pwd, "getpwall", list)
    # The first time in a boot, every Lane uid without an account is read.
    assert stationctl.left_key_bags() == [600, 601, 607]
    loaded.add(602)
    assert stationctl.record_key_bag(602) == [600, 601, 607, 602]
    assert json.loads((state / "key-bags").read_text()) == {
        "boot": 1000,
        "uids": [600, 601, 602, 607],
    }
    boot[0] = 2000
    loaded.clear()
    assert stationctl.left_key_bags() == []
    # A new account: a uid whose bag is loaded is passed over, and recorded.
    loaded.add(600)
    picked: list[int] = []

    def account(name: str, uid: int, password: str) -> None:
        picked.append(uid)
        raise stationctl.Refused("stop here")

    monkeypatch.setattr(stationctl, "add_user_macos", account)
    monkeypatch.setattr(stationctl, "dscl_value", lambda path, key: None)
    monkeypatch.setattr(stationctl, "remove_account_macos", lambda account: [])
    with pytest.raises(stationctl.Refused, match="stop here"):
        stationctl.claim_macos("0a1b2c3d", 2)
    assert picked == [601]
    assert stationctl.left_key_bags() == [600]
    # Nor a uid an earlier account left temporary folders of.
    folders = mac_state / "folders"
    (folders / "zz" / "earlier").mkdir(parents=True)
    monkeypatch.setattr(stationctl, "_FOLDERS", str(folders))
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        found = real_lstat(path, *args, **kwargs)
        if str(path).startswith(str(folders)):
            return os.stat_result((found.st_mode, 0, 0, 0, 601, 601, 0, 0, 0, 0))
        return found

    monkeypatch.setattr(stationctl.os, "lstat", lstat)
    picked.clear()
    with pytest.raises(stationctl.Refused, match="stop here"):
        stationctl.claim_macos("0a1b2c3d", 2)
    assert picked == [602]
    monkeypatch.setattr(stationctl.os, "lstat", real_lstat)
    write = {"boot": 2000, "uids": list(range(700, 700 + stationctl.KEY_BAG_LIMIT))}
    (state / "key-bags").write_text(json.dumps(write))
    with pytest.raises(stationctl.Refused, match="restart the Mac"):
        stationctl.claim_macos("0a1b2c3e", 2)


def test_the_key_of_a_lanes_keychain_goes_where_root_may_remove_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SystemKeys file named by the salt of the Lane's own keychain's database blob, born
    since the Lane was made, goes; one born before stays, and so does a keychain reached
    through a link out of the home."""
    home = tmp_path / "Users" / "orbit_0a1b2c3d"
    (home / "Library" / "Keychains").mkdir(parents=True)
    salt = bytes(range(20))
    blob = stationctl._DB_BLOB + bytes(40) + salt + bytes(28)
    (home / "Library" / "Keychains" / "login.keychain-db").write_bytes(b"kych" + bytes(60) + blob)
    keys = tmp_path / "SystemKeys"
    keys.mkdir()
    (keys / salt.hex().upper()).write_text("<plist/>")
    monkeypatch.setattr(stationctl, "_SYSTEM_KEYS", str(keys))
    born = [100.0]
    real = os.lstat

    def lstat(path: Any) -> Any:
        info = real(path)

        class Born:
            st_mode, st_birthtime = info.st_mode, born[0]

        return Born()

    monkeypatch.setattr(stationctl.os, "lstat", lstat)
    record = {"home": str(home), "created": 200.0}
    assert stationctl.remove_system_key(record) == []
    born[0] = 300.0
    removed = stationctl.remove_system_key(record)
    assert removed == [f"removed {keys / salt.hex().upper()}, its keychain's key"]
    assert not (keys / salt.hex().upper()).exists()
    (keys / salt.hex().upper()).write_text("<plist/>")
    (home / "Library" / "Keychains" / "login.keychain-db").unlink()
    (home / "Library" / "Keychains" / "login.keychain-db").symlink_to(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").write_bytes(blob)
    assert stationctl.remove_system_key(record) == []


# --- Lane accounts kept between Sandboxes ----------------------------------------------------


def _accounts(state: Path, monkeypatch: pytest.MonkeyPatch, **used: float) -> Path:
    """Lane accounts named by ``used``, each used at that time, uid 600 on."""
    accounts = state / "accounts"
    accounts.mkdir(parents=True, exist_ok=True)
    (state / "lanes").mkdir(exist_ok=True)
    monkeypatch.setattr(stationctl, "ACCOUNTS", accounts)
    monkeypatch.setattr(stationctl, "LANES", state / "lanes")
    for number, (name, when) in enumerate(used.items()):
        account = {"user": name, "uid": 600 + number, "home": f"/Users/{name}", "used": when}
        (accounts / f"{name}.json").write_text(json.dumps(account))
    return accounts


def _hold(state: Path, lane_id: str, user: str) -> None:
    (state / "lanes" / f"{lane_id}.json").write_text(json.dumps({"id": lane_id, "user": user}))


def test_a_lane_takes_the_account_used_longest_ago_and_a_new_one_only_below_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Lane takes the free account used longest ago; a new account is made only while the Mac
    has fewer than the Lanes it may open, and none while each serves a Lane. An account whose
    key bag stayed loaded, or whose session did not log out, serves no Lane again, and another
    takes its place."""
    _accounts(tmp_path, monkeypatch, orbit_aaaaaaaa=200.0, orbit_bbbbbbbb=100.0)
    left: list[int] = []
    monkeypatch.setattr(stationctl, "left_key_bags", lambda: left)
    made: list[list[int]] = []

    def new(left_now: list[int]) -> dict[str, Any]:
        made.append(left_now)
        return {"user": "orbit_cccccccc", "uid": 602, "home": "/Users/orbit_cccccccc"}

    monkeypatch.setattr(stationctl, "new_account_macos", new)
    first = stationctl.claim_macos("0a1b2c3d", 2)
    assert first is not None and first["user"] == "orbit_bbbbbbbb"
    assert first["uid"] == first["gid"] == 601 and first["address"] == "127.79.0.2"
    _hold(tmp_path, "0a1b2c3d", "orbit_bbbbbbbb")
    second = stationctl.claim_macos("0a1b2c3e", 2)
    assert second is not None and second["user"] == "orbit_aaaaaaaa"
    _hold(tmp_path, "0a1b2c3e", "orbit_aaaaaaaa")
    assert stationctl.claim_macos("0a1b2c3f", 2) is None and not made
    third = stationctl.claim_macos("0a1b2c3f", 3)
    assert third is not None and third["user"] == "orbit_cccccccc" and made == [[]]
    # Used just now, an account is the last a later Lane takes.
    (tmp_path / "lanes" / "0a1b2c3d.json").unlink()
    (tmp_path / "lanes" / "0a1b2c3e.json").unlink()
    again = stationctl.claim_macos("0a1b2c40", 2)
    assert again is not None and again["user"] == "orbit_bbbbbbbb"
    # One whose key bag stayed loaded is passed over; one retired too, and another is made.
    left.append(601)
    retired = json.loads((tmp_path / "accounts" / "orbit_aaaaaaaa.json").read_text())
    (tmp_path / "accounts" / "orbit_aaaaaaaa.json").write_text(
        json.dumps({**retired, "retired": "its login session did not log out"})
    )
    made.clear()
    usable = stationctl.claim_macos("0a1b2c41", 2)
    assert usable is not None and usable["user"] == "orbit_cccccccc" and not made
    _hold(tmp_path, "0a1b2c41", "orbit_cccccccc")
    assert stationctl.claim_macos("0a1b2c42", 2) is not None and made == [[601]]


def test_what_an_agent_left_running_is_told_from_macos_own_daemons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a logout, macOS's own processes run programs from the system volume's daemon and
    framework directories, started by launchd or another of macOS's programs; the agent's run
    from anywhere else, or came in through guestd's SSH session, cron or at, whatever their
    program, or answer to a program of the agent's own."""
    found = {
        10: ("/usr/sbin/cfprefsd", "/usr/sbin/cfprefsd"),
        11: (
            "/usr/libexec/languageassetd",
            "/System/Library/CoreServices/loginwindow.app/Contents/MacOS/loginwindow",
        ),
        12: (
            "/System/Volumes/Preboot/Cryptexes/App/usr/libexec/PasswordBreachAgent",
            "/System/Volumes/Preboot/Cryptexes/App/usr/libexec/PasswordBreachAgent",
        ),
        13: ("/usr/libexec/secd", None),
        20: ("/bin/sleep", "/usr/libexec/sshd-keygen-wrapper"),
        21: ("/usr/bin/caffeinate", "/usr/libexec/sshd-keygen-wrapper"),
        22: ("/bin/sleep", "/usr/sbin/cron"),
        23: ("/usr/sbin/netstat", "/usr/libexec/sshd-keygen-wrapper"),
        24: ("/Users/orbit_0a1b2c3d/tool", "/Users/orbit_0a1b2c3d/tool"),
        25: ("/System/Volumes/Data/Users/orbit_0a1b2c3d/tool", "/usr/sbin/cfprefsd"),
        26: (
            "/System/Library/Frameworks/Metal.framework/XPCServices/MTLCompilerService",
            "/Users/orbit_0a1b2c3d/Applications/Own.app/Contents/MacOS/Own",
        ),
        27: ("", None),  # gone meanwhile
    }
    monkeypatch.setattr(stationctl, "uid_processes", lambda uid: list(found))
    monkeypatch.setattr(stationctl, "process_path", lambda pid: found[pid][0])
    monkeypatch.setattr(stationctl, "responsible_path", lambda pid: found[pid][1])
    assert [pid for pid, _ in stationctl.agent_processes(600)] == [20, 21, 22, 23, 24, 25, 26]


def _tree(root: Path) -> dict[str, tuple[str, int, str]]:
    """What a tree holds: each entry's kind, mode and content or link target."""
    found: dict[str, tuple[str, int, str]] = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        rel = str(path.relative_to(root))
        if path.is_symlink():
            found[rel] = ("link", 0, os.readlink(path))
        elif path.is_dir():
            found[rel] = ("dir", info.st_mode & 0o7777, "")
        else:
            found[rel] = ("file", info.st_mode & 0o7777, path.read_text())
    return found


def test_a_lane_accounts_home_goes_back_to_its_baseline_never_following_a_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the agent added goes, what it changed or removed comes back, a directory's mode is
    the baseline's again, and a link it planted is removed, never followed; what root may not
    read stays as it is."""
    _accounts(tmp_path, monkeypatch)
    monkeypatch.setattr(stationctl, "user_folders", lambda account: "")
    monkeypatch.setattr(stationctl, "launchd_overrides", lambda uid: {})
    home = tmp_path / "Users" / "orbit_0a1b2c3d"
    (home / "Library" / "Preferences").mkdir(parents=True)
    (home / "Library" / "Preferences" / "kept.plist").write_text("baseline")
    (home / "Desktop").mkdir(mode=0o700)
    (home / ".orbit" / "run").mkdir(parents=True)
    (home / ".orbit" / "run" / "note").write_text("orbit")
    (home / "Documents").symlink_to("Desktop")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("precious")
    account = {"user": "orbit_0a1b2c3d", "uid": os.getuid(), "home": str(home)}
    (tmp_path / "accounts" / account["user"]).mkdir()
    stationctl.record_home_macos(account)
    baseline = _tree(home)
    # What the agent did.
    (home / "Desktop" / "leftover.txt").write_text("left")
    time.sleep(0.01)
    (home / "Library" / "Preferences" / "kept.plist").write_text("changed")
    (home / "Library" / "LaunchAgents").mkdir()
    (home / "Library" / "LaunchAgents" / "org.example.plist").write_text("agent")
    for path in sorted((home / ".orbit").rglob("*"), reverse=True):
        path.rmdir() if path.is_dir() else path.unlink()
    (home / ".orbit").rmdir()
    (home / ".orbit").symlink_to(outside)
    (home / "Documents").unlink()
    (home / "Documents").symlink_to(outside)
    os.chmod(home / "Desktop", 0o777)
    done = stationctl.restore_home_macos(account)
    assert _tree(home) == baseline, done
    assert sorted(os.listdir(outside)) == ["precious"]
    assert done[0].startswith(f"put {home} back as its baseline: removed 3")
    # Nothing changed since: nothing to do.
    assert stationctl.restore_home_macos(account)[0].endswith("removed 0, restored 0")


def test_an_accounts_own_temporary_folders_lose_what_came_since_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = _accounts(tmp_path, monkeypatch)
    folders = tmp_path / "folders" / "zz" / "abc"
    (folders / "T" / "kept").mkdir(parents=True)
    (folders / "C").mkdir()
    (accounts / "orbit_0a1b2c3d").mkdir()
    (accounts / "orbit_0a1b2c3d" / "folders.json").write_text(
        json.dumps({"root": str(folders), "entries": ["T", "T/kept", "C"], "skipped": []})
    )
    (folders / "T" / "leftover").write_text("x")
    (folders / "T" / "kept" / "inside").write_text("x")
    (folders / "C" / "agent").mkdir()
    (folders / "C" / "agent" / "cache").write_text("x")
    done = stationctl.restore_folders_macos({"user": "orbit_0a1b2c3d"})
    assert done == [f"removed 3 entries from {folders}"]
    assert sorted(str(p.relative_to(folders)) for p in folders.rglob("*")) == ["C", "T", "T/kept"]


def test_launchd_overrides_go_back_to_the_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accounts = _accounts(tmp_path, monkeypatch)
    (accounts / "orbit_0a1b2c3d").mkdir()
    (accounts / "orbit_0a1b2c3d" / "overrides.json").write_text(
        json.dumps({"com.apple.Siri.agent": "disabled", "com.apple.kept": "disabled"})
    )
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        stationctl,
        "launchd_overrides",
        lambda uid: {
            "com.apple.Siri.agent": "enabled",
            "com.apple.kept": "disabled",
            "com.apple.planted": "disabled",
        },
    )
    monkeypatch.setattr(stationctl, "system", lambda *argv, check=False: ran.append(argv))
    done = stationctl.restore_overrides_macos({"user": "orbit_0a1b2c3d", "uid": 600})
    assert ran == [
        ("launchctl", "disable", "user/600/com.apple.Siri.agent"),
        ("launchctl", "enable", "user/600/com.apple.planted"),
    ]
    assert len(done) == 2


def test_a_logout_waits_for_the_sessions_processes_and_not_the_background_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once no process of the uid ended for ``SESSION_QUIET_SEC``, what stays is the background
    domain's, which is never waited out."""
    clock = [0.0]
    alive = [list(range(30))]

    def sleep(seconds: float) -> None:
        clock[0] += seconds
        if clock[0] <= 5:
            alive[0] = alive[0][:-2]

    monkeypatch.setattr(stationctl.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(stationctl.time, "sleep", sleep)
    monkeypatch.setattr(stationctl, "uid_processes", lambda uid: alive[0])
    done = stationctl.settle_macos(600)
    assert done == ["20 processes of macOS's own stay in the background domain of 600"]
    assert 5 + stationctl.SESSION_QUIET_SEC <= clock[0] < stationctl.SESSION_END_SEC


def _teardown_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, logged: list[str]
) -> tuple[list[str], dict[str, Any]]:
    accounts = _accounts(tmp_path, monkeypatch)
    account = {"user": "orbit_0a1b2c3d", "uid": 600, "home": "/Users/orbit_0a1b2c3d", "baseline": 1}
    (accounts / "orbit_0a1b2c3d.json").write_text(json.dumps(account))
    steps: list[str] = []
    monkeypatch.setattr(stationctl, "LANE_DIRS", tmp_path / "lanes-dirs")

    def step(name: str, result: list[str] | None = None) -> Any:
        return lambda *args, **kwargs: steps.append(name) or list(result or [])

    monkeypatch.setattr(stationctl, "stop_relay", step("relay"))
    monkeypatch.setattr(stationctl, "logout_macos", step("logout", logged))
    monkeypatch.setattr(stationctl, "key_bag_loaded", lambda uid: False)
    for name in ("end_scheduled_macos", "end_leftovers_macos", "settle_macos",
                 "restore_home_macos", "restore_folders_macos", "restore_overrides_macos",
                 "forget_login_macos", "end_login_records", "console_back"):  # fmt: skip
        monkeypatch.setattr(stationctl, name, step(name.removesuffix("_macos")))
    kept: list[list[str]] = []
    monkeypatch.setattr(
        stationctl, "sweep_uids", lambda uids, keep=None: kept.append(keep or []) or []
    )
    monkeypatch.setattr(stationctl, "system", lambda *argv, check=False: None)
    record = {"id": "0a1b2c3d", "user": "orbit_0a1b2c3d", "uid": 600,
              "home": "/Users/orbit_0a1b2c3d", "address": "127.79.0.1"}  # fmt: skip
    stationctl.teardown_macos(record)
    return steps, {
        "kept": kept,
        "account": json.loads((accounts / "orbit_0a1b2c3d.json").read_text()),
    }


def test_a_lane_logs_out_ends_what_its_agent_left_and_puts_its_account_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Logout first, then the agent's scheduled work and leftovers, and only once the session's
    processes ended the account's home and the rest; the account is never deleted and macOS's
    daemons of its background domain are never ended."""
    steps, seen = _teardown_steps(tmp_path, monkeypatch, ["logged out the Lane's login session"])
    assert steps == [
        "relay", "logout", "end_scheduled", "end_leftovers", "settle", "end_leftovers",
        "restore_home", "restore_folders", "restore_overrides", "forget_login",
        "end_login_records", "console_back",
    ]  # fmt: skip
    assert seen["kept"][0][:2] == ["/Users/orbit_0a1b2c3d", str(stationctl.STATION)]
    assert "retired" not in seen["account"]


def test_a_lane_whose_session_did_not_log_out_keeps_its_home_and_serves_no_later_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    left = ["LEFT the login session of uid 600: it is not its loginwindow's alone"]
    steps, seen = _teardown_steps(tmp_path, monkeypatch, left)
    assert "restore_home" not in steps and not seen["kept"]
    assert seen["account"]["retired"] == "its login session did not log out"


def test_an_account_goes_only_once_the_register_assistant_waits_on_no_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The uninstall removes an account only while CoreMediaIO's register assistant waits on no
    query, which would never be answered once the account is gone; past a deadline it refuses
    and removes nothing."""
    accounts = _accounts(tmp_path, monkeypatch, orbit_0a1b2c3d=0.0)
    (accounts / "orbit_0a1b2c3d").mkdir()
    ran: list[tuple[str, ...]] = []
    clock = [0.0]
    waiting = [True, True, False]
    monkeypatch.setattr(stationctl, "assistant_waiting", lambda: waiting.pop(0))
    monkeypatch.setattr(stationctl.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        stationctl.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(stationctl, "uid_has_session", lambda uid: False)
    for name in ("end_scheduled_macos", "end_leftovers_macos", "remove_system_key",
                 "forget_login_macos", "forget_launchd_macos", "sweep_uids"):  # fmt: skip
        monkeypatch.setattr(stationctl, name, lambda *args, **kwargs: [])
    monkeypatch.setattr(
        stationctl, "dscl_value", lambda path, key: "600" if key == "UniqueID" else None
    )
    monkeypatch.setattr(
        stationctl,
        "system",
        lambda *argv, check=False: ran.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""),
    )
    account = json.loads((accounts / "orbit_0a1b2c3d.json").read_text())
    done = stationctl.remove_account_macos(account)
    assert ("sysadminctl", "-deleteUser", "orbit_0a1b2c3d") in ran and clock[0] == 10
    assert "deleted account orbit_0a1b2c3d" in done
    assert (
        not (accounts / "orbit_0a1b2c3d.json").exists()
        and not (accounts / "orbit_0a1b2c3d").exists()
    )
    ran.clear()
    monkeypatch.setattr(stationctl, "assistant_waiting", lambda: True)
    with pytest.raises(stationctl.Refused, match="run the uninstall again later"):
        stationctl.remove_account_macos(account)
    assert not [argv for argv in ran if argv[0] == "sysadminctl"]


def test_the_uid_sweep_leaves_what_an_account_keeps(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def find(argv: list[str], **kwargs: Any) -> Any:
        asked.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    monkeypatch.setattr(stationctl.subprocess, "run", find)
    stationctl.sweep_uids([600], keep=["/Users/orbit_0a1b2c3d", "/opt/orbit-station"])
    data = stationctl.DATA_VOLUME
    assert asked[0][3:15] == [
        "(", "-path", f"{data}{stationctl._CONTAINER_RECORDS}", "-o",
        "-path", f"{data}/Users/orbit_0a1b2c3d", "-o", "-path", f"{data}/opt/orbit-station",
        ")", "-prune", "-o",
    ]  # fmt: skip


async def test_a_lane_whose_session_shows_nothing_is_logged_out_and_signed_in_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Screen Sharing's agent in a new session at times takes no message from the server and the
    session shows nothing: the Lane is logged out, its account kept, and signed in once more."""
    from orbit.core.errors import ProviderStartError

    backend = MacosBackend()
    backend.version = "1" * 16
    signs: list[str] = []
    asked: list[tuple[str, ...]] = []

    async def screen(machine: Machine, lane: Lane) -> dict[str, object]:
        signs.append(lane.id)
        if len(signs) == 1:
            raise ProviderStartError("could not open the desktop: TimeoutError: timed out")
        return {"serving": True}

    async def control(machine: Machine, *args: str, timeout_sec: float = 600) -> Any:
        asked.append(args)
        return 0, {"done": ["logged out the Lane's login session (by loginwindow)"]}

    class Stop(Exception):
        pass

    def environment(*args: Any) -> Any:
        raise Stop

    monkeypatch.setattr(backend, "screen", screen)
    monkeypatch.setattr(backend, "control", control)
    monkeypatch.setattr(backend, "environment", environment)
    provider = StationProvider(StationProviderConfig(host="203.0.113.7", user="admin"))
    request = await _request(provider)
    with pytest.raises(Stop):
        await backend.open(
            Machine("203.0.113.7", "admin"), LANE, request, local_gateway=None, targets=[],
            start_desktop=True,
        )  # fmt: skip
    assert signs == [LANE.id, LANE.id]
    assert asked == [("logout", "--id", LANE.id)]
