"""The station Provider on the Host: configuration, what it serves and refuses, SSH access as
the administrator, admission, handles, and the Linux and Windows backends' commands; the
macOS backend's are in ``test_station_macos.py``. A real machine runs the conformance suite:
``tests/conformance/test_provider_station.py`` on Linux and macOS,
``test_provider_station_windows.py`` on Windows."""

from __future__ import annotations

import asyncio
import json
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from orbit.core.capability import Arch
from orbit.core.config import SandboxConfig, StationProviderConfig
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import (
    ImageRef,
    PreparedTaskImage,
    Provider,
    SandboxRequest,
    SandboxRole,
    ShownDirectory,
)
from orbit.core.taskspec import (
    ContainerFeature,
    ImageKind,
    NetworkMode,
    NetworkPolicy,
    OperatingSystem,
    Resources,
)
from orbit.run.guestd import gui
from orbit.run.providers import ProviderRegistry, provider_named
from orbit.run.providers.memory import GuestEvents
from orbit.run.providers.station import StationProvider, stationctl
from orbit.run.providers.station.linux import ROOT, LinuxBackend
from orbit.run.providers.station.machine import (
    Facts,
    Lane,
    LaneMemory,
    LaneSession,
    Machine,
)
from orbit.run.providers.station.provider import StationSandbox
from orbit.run.providers.station.windows import WindowsBackend
from orbit.run.providers.tunnel import GatewayTunnel

pytestmark = pytest.mark.unit

FACTS = Facts(
    os=OperatingSystem.LINUX,
    arch=Arch.X86_64,
    cpus=8,
    memory_mb=32000,
    free_mb=40000,
    missing=(),
    framework="",
)
LANE = Lane(
    id="0a1b2c3d",
    user="orbit_0a1b2c3d",
    uid=61184,
    home="/home/orbit_0a1b2c3d",
    display=90,
    slice="orbit-0a1b2c3d.slice",
    address="127.79.0.1",
    kept=False,
)


def _provider(**settings: Any) -> StationProvider:
    provider = StationProvider(StationProviderConfig(host="203.0.113.7", user="admin", **settings))
    provider._facts = FACTS
    provider._backend = LinuxBackend()
    return provider


async def _request(provider: Provider, **overrides: Any) -> SandboxRequest:
    image = await provider.prepare_image(ImageRef(kind=ImageKind.CONTAINER, reference="ubuntu"))
    base: dict[str, Any] = {
        "episode_id": "e",
        "prepared_image": image,
        "resources": Resources(cpus=2, memory_mb=4096),
        "network": NetworkPolicy(mode=NetworkMode.OPEN),
    }
    return SandboxRequest(**(base | overrides))


def test_a_run_naming_the_station_names_its_machine(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.station"):
        SandboxConfig(providers=("station", "docker:runc"))
    config = SandboxConfig.model_validate(
        {
            "providers": ["station", "docker:runc"],
            "station": {"host": "203.0.113.7", "user": "admin", "identity_file": "~/.ssh/key"},
        }
    )
    assert config.station is not None
    assert config.station.identity_file == str(Path("~/.ssh/key").expanduser())
    assert (config.station.port, config.station.lanes) == (22, 1)
    with pytest.raises(ValueError):
        StationProviderConfig(host="host; rm -rf /", user="admin")


async def test_it_serves_open_solvers_of_the_machines_system_on_any_image() -> None:
    provider = _provider()
    for kind in ImageKind:
        image = await provider.prepare_image(ImageRef(kind=kind, reference="anything"))
        request = await _request(provider, prepared_image=image)
        assert not await provider.unserved(request.needs, user="user", role=SandboxRole.SOLVER)
        # A shared verifier runs in the solver, and so on the Station.
        assert not await provider.unserved(request.needs, user="user", role=SandboxRole.SHARED)
    # The machine as it is: the image prepared once is the one prepared again.
    assert await provider.prepare_image(image) == image
    assert image.resolved_reference == "station:203.0.113.7"


@pytest.mark.parametrize(
    ("overrides", "role", "why"),
    [
        ({"network": NetworkPolicy(mode=NetworkMode.BLOCK)}, SandboxRole.SOLVER, "network"),
        ({"retention": "snapshot"}, SandboxRole.SOLVER, "snapshot"),
        ({"resources": Resources(gpus=1)}, SandboxRole.SOLVER, "GPU"),
        ({"resources": Resources(sudo=True), "sudo": True}, SandboxRole.SOLVER, "sudo"),
        ({"resources": Resources(storage_mb=50000)}, SandboxRole.SOLVER, "storage_mb"),
        ({"resources": Resources(cpus=16)}, SandboxRole.SOLVER, "CPUs"),
        (
            {"resources": Resources(container_features=(ContainerFeature.FUSE,))},
            SandboxRole.SOLVER,
            "container features",
        ),
        ({"os": OperatingSystem.WINDOWS}, SandboxRole.SOLVER, "runs linux"),
        ({}, SandboxRole.VERIFIER, "verifier"),
    ],
)
async def test_it_refuses_at_selection_what_a_lane_cannot_be(
    overrides: dict[str, Any], role: SandboxRole, why: str
) -> None:
    provider = _provider()
    request = await _request(provider, **overrides)
    reasons = await provider.unserved(request.needs, user="user", role=role)
    assert any(why in reason for reason in reasons), reasons


def test_the_administrator_is_reached_with_the_users_ssh_and_never_asked_anything(
    tmp_path: Path,
) -> None:
    machine = Machine(host="203.0.113.7", user="admin", port=2222, identity_file="/k")
    argv = machine.argv("true")
    assert argv[0] == "ssh" and argv[-2:] == ["203.0.113.7", "true"]
    for option in ("BatchMode=yes", "ForwardAgent=no", "ClearAllForwardings=yes"):
        assert option in argv
    assert argv[argv.index("-p") + 1] == "2222" and argv[argv.index("-i") + 1] == "/k"
    assert machine.as_root("id") == "sudo -n -- sh -c id"
    assert Machine(host="h", user="root").as_root("id") == "id"
    password = tmp_path / "sudo"
    password.write_text("secret\n")
    asking = Machine(host="h", user="admin", sudo_password_file=str(password))
    assert asking.as_root("id").startswith("sudo -S -p ''")
    assert asking.password_line() == b"secret\n"
    assert machine.destination == "admin@203.0.113.7:2222"


async def test_every_root_session_reads_sudos_password_first(tmp_path: Path) -> None:
    """guestd's sessions, the memory watch and the Gateway's tunnel each run through sudo,
    which reads the Run's password before the session's own input."""
    secret = tmp_path / "sudo"
    secret.write_text("hunter2\nignored\n")
    machine = Machine(host="h", user="admin", sudo_password_file=str(secret))
    assert machine.password_line() == b"hunter2\n"
    received = tmp_path / "received"
    echo = ["sh", "-c", f"cat > {received}"]
    session = LaneSession(echo, LaneMemory(1024), machine.password_line())
    await session.start()
    await session.send(b'{"id": 1}\n')
    await session.close()
    assert received.read_bytes().startswith(b"hunter2\n{")
    watched = tmp_path / "watched"
    watcher = await GuestEvents.start(
        ["sh", "-c", f"head -n 1 > {watched}; echo oom 0 oom_kill 0; cat >/dev/null"],
        counter="its cgroup",
        preamble=machine.password_line(),
    )
    await watcher.close()
    assert watched.read_text() == "hunter2\n"


async def test_the_tunnel_writes_its_preamble_first(tmp_path: Path) -> None:
    received = tmp_path / "received"

    class Channel:
        async def argv(self, remote_command: str) -> list[str]:
            return ["sh", "-c", f"head -c 8 > {received}; sleep 5"]

    tunnel = GatewayTunnel(
        Channel(), listeners=[(7412, 0)], targets=[("127.0.0.1", 1)], preamble=b"hunter2\n"
    )
    with pytest.raises(Exception):  # noqa: B017 - the stand-in never answers
        await tunnel.start(timeout_sec=1)
    await asyncio.sleep(0.2)
    assert received.read_bytes() == b"hunter2\n"


async def test_a_sandbox_waits_in_the_machines_queue_for_as_long_as_it_takes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``stationctl create`` waits on the machine for as long as its session lasts, saying why
    whenever that changes, and answers with the Lane it opened; nothing on the Host gives up."""
    provider = _provider()
    record = {**LANE.__dict__}
    asked = tmp_path / "asked"

    class Session(Machine):
        async def session(self, remote: str, *, root: bool = False) -> asyncio.subprocess.Process:
            asked.write_text(remote)
            said = [
                '{"waiting": "2 earlier requests in the machine\'s queue"}',
                '{"waiting": "it needs 4608 MiB and 1000 are free"}',
                json.dumps(record),
            ]
            script = "; ".join(f"echo {shlex.quote(line)}; sleep 0.05" for line in said)
            return await asyncio.create_subprocess_exec(
                "sh", "-c", script,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip

    provider._machine = Session(host="203.0.113.7", user="admin")
    request = await _request(provider)
    with caplog.at_level("INFO", logger="orbit.execution"):
        assert (await provider._admit(request)).id == LANE.id
    command = shlex.split(asked.read_text())
    options = dict(zip(command[4::2], command[5::2], strict=False))
    assert command[2:4] == [f"{provider.backend.home}/stationctl.py", "create"]
    assert options["--desktop-mb"] == str(LinuxBackend.desktop_mb)
    assert options["--cpus"] == "2" and options["--memory-mb"] == "4096"
    assert options["--episode"] == "e" and options["--lanes"] == "1"
    waits = [each.getMessage() for each in caplog.records if "waits for a Lane" in each.message]
    assert len(waits) == 2 and "1000 are free" in waits[1]


async def test_a_refused_request_says_why(tmp_path: Path) -> None:
    provider = _provider()

    class Session(Machine):
        async def session(self, remote: str, *, root: bool = False) -> asyncio.subprocess.Process:
            refused = shlex.quote('{"refused": "Run ended while its request waited"}')
            return await asyncio.create_subprocess_exec(
                "sh", "-c", f"echo {refused}; exit 3",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )  # fmt: skip

    provider._machine = Session(host="203.0.113.7", user="admin")
    with pytest.raises(ProviderStartError, match="Run ended"):
        await provider._admit(await _request(provider))


async def test_uninstall_is_stationctls_and_refused_while_the_machine_is_in_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider()
    provider._facts = replace(FACTS, framework="0123456789abcdef")
    asked: list[tuple[str, ...]] = []
    answers = [(3, {"refused": "2 Lanes are on the machine"}), (0, {"done": ["removed x"]})]

    async def control(machine: Machine, *args: str, timeout_sec: float = 600) -> tuple[int, dict]:
        asked.append(args)
        return answers.pop(0)

    monkeypatch.setattr(provider.backend, "control", control)
    monkeypatch.setattr(provider, "_installed", lambda: _true())
    with pytest.raises(ProviderStartError, match="2 Lanes"):
        await provider.uninstall()
    assert await provider.uninstall() == ["removed x"]
    assert asked == [("uninstall",), ("uninstall",)]


async def _true() -> bool:
    return True


def test_a_handle_names_the_machine_and_the_lane() -> None:
    provider = _provider()
    handle = provider.handle(LANE.id)
    assert handle == "station:admin@203.0.113.7:22/0a1b2c3d"
    assert provider._by_handle(handle) == LANE.id
    with pytest.raises(ProviderCapabilityError):
        provider._by_handle("station:nonsense")
    provider._joined = True
    with pytest.raises(ProviderCapabilityError, match="another machine"):
        provider._by_handle("station:admin@198.51.100.1:22/0a1b2c3d")
    # Without a Run, a handle of another machine is reached at its own address.
    other = StationProvider(None)
    assert other._by_handle("station:root@198.51.100.1:2200/0a1b2c3d") == LANE.id
    assert other.machine.destination == "root@198.51.100.1:2200"


def test_guestd_runs_in_the_lanes_slice_and_its_mount_namespace() -> None:
    backend = LinuxBackend()
    command = shlex.split(backend.in_lane(LANE, "guestd", ["guestd", "--stdio"]))
    assert command[:3] == ["systemd-run", "--quiet", "--scope"]
    assert f"--slice={LANE.slice}" in command and "OOMPolicy=continue" in command
    # A systemd that gives a scope no OOM policy refuses the property, and leaves it so.
    backend.scope_oom = False
    assert "OOMPolicy=continue" not in backend.in_lane(LANE, "guestd", ["guestd"])
    enter = command[command.index("-c") + 1]
    assert f"MainPID --value {stationctl.namespace_unit(LANE.id)}" in enter
    assert 'nsenter --target "$pid" --mount' in enter
    assert command[-2:] == ["guestd", "--stdio"]


async def test_guestd_names_the_lanes_session_driver_and_gateway() -> None:
    provider = _provider()
    request = await _request(provider, env={"TASK": "1"})
    backend = LinuxBackend()
    backend.version = "0123456789abcdef"
    environment = backend.environment(LANE, request, "http://127.79.0.1:7412")
    assert environment["ORBIT_AGENT_USER"] == LANE.user
    assert environment["DISPLAY"] == ":90"
    assert environment["XDG_RUNTIME_DIR"] == f"{LANE.home}/.orbit/run"
    assert environment["DBUS_SESSION_BUS_ADDRESS"] == f"unix:path={LANE.home}/.orbit/run/bus"
    assert environment["ORBIT_CUA_DRIVER_SOCKET"].startswith(LANE.home + "/")
    assert environment["ORBIT_GATEWAY_URL"] == "http://127.79.0.1:7412"
    assert environment["TASK"] == "1"
    # The agent's tools find Cua Driver, which runs from this engine's framework version.
    assert environment["PATH"].endswith(f":{ROOT}/0123456789abcdef/bin")
    assert environment["ORBIT_CUA_DRIVER"] == f"{ROOT}/0123456789abcdef/bin/cua-driver"


async def test_the_run_ends_its_use_of_its_providers() -> None:
    closed: list[str] = []

    class Closing(StationProvider):
        async def close(self) -> None:
            closed.append(self.name)

    registry = ProviderRegistry.__new__(ProviderRegistry)
    registry._instances = {"station": Closing(None)}
    registry._fleet = None
    await registry.close()
    assert closed == ["station"]
    assert isinstance(provider_named("station"), StationProvider)
    assert await provider_named("station").list_retained() == []


async def test_a_prepared_image_of_the_station_is_its_machine() -> None:
    provider = _provider()
    image = provider.station_image(ImageKind.VM, "orbit-built-x")
    assert isinstance(image, PreparedTaskImage)
    assert image.kind is ImageKind.VM and image.source == "external-ref"
    assert image.runtime_ref == "station:203.0.113.7"


class _SharedPaths(LinuxBackend):
    """A system whose Lanes share the engine's paths, as Windows and macOS Lanes do."""

    own_paths = False

    def stage_root(self, lane: Lane) -> str:
        return f"{ROOT}/lanes/{lane.id}/stage"


async def test_a_lane_without_paths_of_its_own_has_its_own_stage_root_and_takes_turns(
    tmp_path: Path,
) -> None:
    """Where Lanes cannot each have the system's paths, a Lane stages in a root of its own,
    verifies while it holds the machine's one slot, and a Task that shows its agent the stage
    that validates, at the system's one path, is refused."""
    shown = ShownDirectory(source=str(tmp_path), target="/opt/validation")
    linux = _provider()
    request = await _request(linux, shown=shown)
    assert not await linux.unserved(request.needs, user="user", role=SandboxRole.SOLVER)
    shared = _provider()
    shared._backend = _SharedPaths()
    reasons = await shared.unserved(request.needs, user="user", role=SandboxRole.SOLVER)
    assert any("stage that validates" in reason for reason in reasons), reasons

    sandbox = StationSandbox.__new__(StationSandbox)
    sandbox._provider, sandbox.lane, sandbox.request = shared, LANE, request
    assert sandbox.stage_root == f"{ROOT}/lanes/{LANE.id}/stage"
    sandbox._provider = linux
    assert sandbox.stage_root == "/opt/orbit"

    # The slot is an SSH session of its own, held while it runs.
    log = tmp_path / "slot"

    password = tmp_path / "sudo"
    password.write_text("secret\n")

    class Session(Machine):
        def argv(self, remote: str) -> list[str]:
            assert remote.startswith("sudo -S -p '' -- sh -c ")
            assert shlex.split(shlex.split(remote)[-1])[-1] == "slot"
            # sudo reads its password first, as the session wrote it.
            script = (
                f"read -r said; echo taken $said >> {log}; echo held; cat >/dev/null; "
                f"echo given >> {log}"
            )
            return ["sh", "-c", script]

    session = Session(host="203.0.113.7", user="admin", sudo_password_file=str(password))
    async with _SharedPaths().verification_slot(session, LANE):
        assert log.read_text() == "taken secret\n"
    assert log.read_text() == "taken secret\ngiven\n"
    async with LinuxBackend().verification_slot(session, LANE):
        pass  # each Linux Lane has its own verifier directory: no slot
    assert log.read_text() == "taken secret\ngiven\n"


WINDOWS_LANE = Lane(
    id="0a1b2c3d",
    user="orbit_0a1b2c3d",
    uid=-1,
    home=r"C:\Users\orbit_0a1b2c3d",
    display=0,
    slice="",
    address="127.79.0.1",
    kept=False,
    sid="S-1-5-21-1-2-3-1001",
    port=50123,
)


def test_a_windows_lane_has_its_own_stage_root_and_takes_turns_verifying() -> None:
    backend = WindowsBackend()
    backend.version = "0123456789abcdef"
    assert not backend.own_paths and not backend.sudo
    assert backend.stage_root(WINDOWS_LANE) == r"C:\ProgramData\Orbit\lanes\0a1b2c3d\stage"
    # cmd.exe, the SSH server's shell, reads none of a stationctl command line.
    command = backend.stationctl("create", "--id", "0a1b2c3d")
    assert command == (
        r"C:\ProgramData\Orbit\0123456789abcdef\python\python.exe -I "
        r"C:\ProgramData\Orbit\0123456789abcdef\stationctl.py create --id 0a1b2c3d"
    )
    with pytest.raises(ProviderStartError, match=r"cmd\.exe"):
        backend.stationctl("create", "--id", "a&b")
    # CLIs launch through the version's own Git Bash, whatever Git the machine has.
    assert backend.git_bash == "C:/ProgramData/Orbit/0123456789abcdef/git/bin/bash.exe"


async def test_a_windows_machine_is_probed_by_a_script_file_and_names_what_it_lacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe is a PowerShell file, never an encoded command; Windows Server without the
    Remote Desktop Session Host role runs two Lanes at once, and Docker runs each Lane's
    Remote Desktop client on the Host."""
    backend = WindowsBackend()
    scripts: list[str] = []

    async def powershell(
        machine: Machine, script: str, *args: str, **_: Any
    ) -> tuple[int, str, str]:
        scripts.append(script)
        said = (
            "arch=AMD64\ncpus=8\nmemory_kb=33554432\nfree_kb=62914560\n"
            "details=Microsoft Windows Server 2022 Datacenter 10.0.20348\nname=STATION\n"
            "session_host=False\nproduct_type=3\nconsole=\nmissing=\n"
            "framework=0123456789abcdef fedcba9876543210\ndesktop_mb=700\n"
        )
        return 0, said, ""

    monkeypatch.setattr(backend, "powershell", powershell)
    monkeypatch.setattr("orbit.run.providers.station.windows.shutil.which", lambda name: None)
    facts = await backend.probe(Machine(host="203.0.113.7", user="admin"))
    assert "Remove-Item -LiteralPath $PSCommandPath" in scripts[0]
    assert facts.os is OperatingSystem.WINDOWS and facts.arch is Arch.X86_64
    assert (facts.cpus, facts.memory_mb, facts.name) == (8, 32768, "STATION")
    assert facts.lanes == backend.capacity(facts) == 2
    # Remote Desktop is the framework's to turn on, and Git its to bring.
    assert len(facts.missing) == 1 and "Docker" in facts.missing[0]
    # The machine's measured desktop, and another engine's version to run from until this
    # engine's is installed.
    assert backend.desktop_cost(facts) == 700
    assert backend.version == "0123456789abcdef"
    # A client edition lets one account sign in at a time.
    assert backend._sessions({"product_type": "1", "session_host": "False"}) == 1
    assert backend._sessions({"product_type": "3", "session_host": "True"}) is None


async def test_a_client_edition_runs_one_lane_and_says_whom_it_disconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 10 and 11 sign one account in at a time: one Lane, and the preflight's log names
    who is signed in at the console, whom each Lane's sign-in disconnects."""
    backend = WindowsBackend()

    async def powershell(machine: Machine, script: str, *args: str, **_: Any) -> Any:
        if "-Archive" in args:
            return 0, json.dumps({"done": ["installed"]}), ""
        said = (
            "arch=AMD64\ncpus=6\nmemory_kb=12577664\nfree_kb=62914560\nname=DESKTOP\n"
            "details=Microsoft Windows 10 Pro 10.0.19045\nsession_host=False\n"
            "product_type=1\nconsole=DESKTOP\\user\nmissing=\nframework=\n"
        )
        return 0, said, ""

    monkeypatch.setattr(backend, "powershell", powershell)
    monkeypatch.setattr("orbit.run.providers.station.windows.shutil.which", lambda name: "docker")
    monkeypatch.setattr(backend, "framework", lambda facts: ("sha256:" + "ab" * 32, Path("/a")))
    machine = Machine(host="203.0.113.7", user="admin")
    facts = await backend.probe(machine)
    assert facts.lanes == backend.capacity(facts) == 1 and not facts.missing
    done = await backend.install(machine, facts, "a" * 32)
    assert done[0] == "installed" and "DESKTOP\\user is signed in at its console" in done[1]
    assert backend.version == "abababababababab"


async def test_lanes_are_capped_where_the_system_allows_fewer_sessions() -> None:
    provider = _provider(lanes=5)
    assert provider.lanes == 5
    provider._facts = replace(FACTS, lanes=2)
    assert provider.lanes == 2


def test_a_windows_lanes_ssh_session_forwards_its_desktop_and_guestd_and_nothing_else() -> None:
    argv = Machine(host="203.0.113.7", user="admin", identity_file="/k").forward_argv(
        [(40001, "127.0.0.1", 3389), (40002, "127.79.0.1", 50123)]
    )
    assert argv[:3] == ["ssh", "-T", "-N"] and "ClearAllForwardings=yes" not in argv
    assert "ExitOnForwardFailure=yes" in argv and "ForwardAgent=no" in argv
    forwards = [argv[index + 1] for index, part in enumerate(argv) if part == "-L"]
    assert forwards == ["127.0.0.1:40001:127.0.0.1:3389", "127.0.0.1:40002:127.79.0.1:50123"]


def test_stationctl_gives_windows_lanes_addresses_and_passwords_of_their_own() -> None:
    assert stationctl.gateway_address_windows(1) == "127.79.0.2"
    assert stationctl.gateway_address_windows(254) == "127.79.1.1"
    secret = stationctl.password()
    assert len(secret) == 28 and not set(secret) & set(' "&|<>^%')
    assert any(c.islower() for c in secret) and any(c.isupper() for c in secret)
    assert any(c.isdigit() for c in secret) and any(c in "-_.~+" for c in secret)
    assert stationctl.ACCOUNT_PIPE == gui.ACCOUNT_PIPE
