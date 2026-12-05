"""A macOS Station on the Host: the backend's commands and environment, the Run's resolution,
the memory watch, and stationctl's macOS logic.
What only a Mac shows (Screen Sharing, the directory service) is checked live by the station
conformance suite."""

from __future__ import annotations

import contextlib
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
    said = "\n".join(
        [
            "kernel=Darwin",
            "arch=arm64",
            "cpus=12",
            "memory_kb=16777216",
            "free_kb=300000000",
            "details=macOS 27.0 26A425",
            "missing= Screen-Sharing",
            "framework=",
        ]
    )

    async def run(self: Machine, remote: str, **_: Any) -> tuple[int, str, str]:
        return 0, said, ""

    monkeypatch.setattr(Machine, "run", run)
    facts = await MacosBackend().probe(Machine(host="h", user="admin"))
    assert (facts.os, facts.arch, facts.cpus, facts.memory_mb) == (
        OperatingSystem.MACOS,
        Arch.ARM64,
        12,
        16384,
    )
    assert facts.missing == ("Screen-Sharing",)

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
    uid = stationctl.fresh_uid(
        [501, 600, 601, 700], stationctl.MACOS_FIRST_UID, stationctl.MACOS_LAST_UID
    )
    assert uid == 701
    assert stationctl.gateway_address(600, stationctl.MACOS_FIRST_UID) == "127.79.0.1"
    with pytest.raises(stationctl.Refused):
        stationctl.fresh_uid([999], stationctl.MACOS_FIRST_UID, stationctl.MACOS_LAST_UID)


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
