"""The Windows framework: what its installer reads from a disk's registry and what it writes,
and how the boot service it registers answers Windows."""

from __future__ import annotations

import ctypes
import importlib.util
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from tests.support import GceMetadata

from orbit.run import framework_windows as installer
from orbit.run import guestd
from orbit.run.framework import SudoGrantSource

pytestmark = pytest.mark.unit

WINLOGON = r"\Microsoft\Windows NT\CurrentVersion\Winlogon"
POLICIES = r"\Microsoft\Windows\CurrentVersion\Policies\System"


def _sz(text: str) -> str:
    """A string as hivex exports it: UTF-16 bytes."""
    return "hex(1):" + ",".join(f"{byte:02x}" for byte in (text + "\0").encode("utf-16-le"))


def _key(hive: str, path: str, **entries: str) -> str:
    lines = ["Windows Registry Editor Version 5.00", "", f"[HKEY_LOCAL_MACHINE\\{hive}{path}]"]
    lines += [f'"{name}"={value}' for name, value in entries.items()]
    return "\n".join(lines) + "\n"


def _disk(
    *,
    users: tuple[str, ...] = ("Administrator", "User"),
    logon: str = "User",
    auto: str = "1",
    uac: str = "dword:00000001",
    current: str = "dword:00000001",
) -> dict[tuple[str, str], str]:
    names = "\n".join(
        f"[HKEY_LOCAL_MACHINE\\SAM\\SAM\\Domains\\Account\\Users\\Names\\{user}]\n@=hex(3e9):\n"
        for user in users
    )
    return {
        ("SAM", r"\SAM\Domains\Account\Users\Names"): (
            "[HKEY_LOCAL_MACHINE\\SAM\\SAM\\Domains\\Account\\Users\\Names]\n@=hex(0):\n\n" + names
        ),
        ("SOFTWARE", WINLOGON): _key(
            "SOFTWARE", WINLOGON, AutoAdminLogon=_sz(auto), DefaultUserName=_sz(logon)
        ),
        ("SOFTWARE", POLICIES): _key("SOFTWARE", POLICIES, EnableLUA=uac),
        ("SYSTEM", r"\Select"): _key("SYSTEM", r"\Select", Current=current),
    }


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch):  # type: ignore[no-untyped-def]
    """Serve exported registry text for the keys a test sets."""

    def serve(keys: dict[tuple[str, str], str]) -> None:
        monkeypatch.setattr(installer, "export", lambda hives, hive, key: keys.get((hive, key), ""))

    return serve


def test_registry_text_is_read_as_hivex_exports_it() -> None:
    text = _key(
        "SOFTWARE",
        WINLOGON,
        Plain=_sz("User"),
        Quoted=r'"C:\\Python312\\"',
        Number="dword:00000001",
    ) + _key("SOFTWARE", WINLOGON + r"\Notify", Plain=_sz("elsewhere"))
    assert installer.values(text, WINLOGON) == {
        "Plain": "User",
        "Quoted": "C:\\Python312\\",
        "Number": "dword:00000001",
    }


def test_a_disk_with_the_account_and_its_autologon_passes(registry) -> None:  # type: ignore[no-untyped-def]
    registry(_disk(logon="USER"))  # no Python: the framework brings its own
    installer.check(Path("/hives"), "user")


@pytest.mark.parametrize(
    ("fault", "complaint"),
    [
        ({"users": ("Administrator",)}, "agent account 'user' does not exist"),
        ({"logon": "Administrator"}, "does not sign in 'user' automatically"),
        ({"auto": "0"}, "does not sign in 'user' automatically"),
        ({"uac": "dword:00000000"}, "User Account Control is off"),
    ],
)
def test_a_disk_that_cannot_run_the_framework_says_why(
    registry,  # type: ignore[no-untyped-def]
    fault: dict[str, object],
    complaint: str,
) -> None:
    registry(_disk(**fault))  # type: ignore[arg-type]
    with pytest.raises(installer.Lacks, match=complaint):
        installer.check(Path("/hives"), "user")


def test_the_service_is_registered_in_the_control_set_the_disk_boots_from(registry) -> None:  # type: ignore[no-untyped-def]
    registry(_disk(current="dword:00000002"))
    text = installer.service_key(Path("/hives"), "user", "35.235.240.0/20", "gce-metadata")
    assert "[HKEY_LOCAL_MACHINE\\SYSTEM\\ControlSet002\\Services\\OrbitGuestd]" in text
    assert '"Start"=dword:00000002' in text and '"ObjectName"="LocalSystem"' in text
    assert (
        '"ImagePath"="\\"C:\\\\ProgramData\\\\Orbit\\\\python\\\\python.exe\\" -I -S '
        '\\"C:\\\\ProgramData\\\\Orbit\\\\guestd\\\\service.py\\" \\"user\\" 35.235.240.0/20 '
        'gce-metadata"'
    ) in text
    registry({})
    with pytest.raises(installer.Lacks, match="no control set"):
        installer.service_key(Path("/hives"), "user", "172.30.0.1", "smbios-serial")


@pytest.fixture
def service_script(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """``guestd/service.py`` as Windows loads it, a script of its own."""
    # It declares Windows callback types as it loads.
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    spec = importlib.util.spec_from_file_location("service", guestd.SOURCE / "service.py")
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    return script


def _service(script: ModuleType, sudo_grant: str) -> Any:
    """A service as ``main`` makes it, without the Windows libraries it loads."""
    service = object.__new__(script.Service)
    service.user = "user"
    service.guestd_clients = "35.235.240.0/20"
    service.sudo_grant = sudo_grant
    service.stopping = threading.Event()
    return service


@pytest.mark.parametrize(("control", "stops"), [(1, True), (4, False), (5, True)])
def test_the_service_stops_guestd_only_when_told_to_stop(
    service_script: ModuleType, control: int, stops: bool
) -> None:
    """Stop (1) and shutdown (5) end the service, and guestd with it. An interrogation (4)
    must not: Windows sends one minutes after boot, and taken for a shutdown it ended every
    long Windows command with a lost guest."""
    service = object.__new__(service_script.Service)
    service.stopping = threading.Event()
    assert service._control(control) == 0
    assert service.stopping.is_set() is stops


def test_the_service_takes_its_account_guestd_clients_and_sudo_source(
    service_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    started: list[tuple[str, ...]] = []

    class Service:
        def __init__(self, *arguments: str) -> None:
            started.append(arguments)

        def run(self) -> None:
            pass

    monkeypatch.setattr(service_script, "Service", Service)
    # Every source framing can name is one the service reads.
    for source in SudoGrantSource:
        monkeypatch.setattr(sys, "argv", ["service.py", "user", "35.235.240.0/20", source.value])
        assert service_script.main() == 0
    assert started == [("user", "35.235.240.0/20", source.value) for source in SudoGrantSource]
    for wrong in (["user", "172.30.0.1"], ["user", "172.30.0.1", "bios"]):
        monkeypatch.setattr(sys, "argv", ["service.py", *wrong])
        assert service_script.main() == 2
    assert "usage: service.py" in capsys.readouterr().err
    assert len(started) == len(SudoGrantSource)


def test_only_guestd_clients_may_reach_guestd(
    service_script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(service_script, "gce-metadata")
    ran: list[tuple[str, ...]] = []
    monkeypatch.setattr(service, "_run", lambda *argv: ran.append(argv) or "")
    monkeypatch.setattr(service_script.subprocess, "run", lambda *args, **kwargs: None)
    service._open_port()
    (rule,) = ran
    assert "localport=7411" in rule and "remoteip=35.235.240.0/20" in rule


@pytest.mark.parametrize(("serial", "granted"), [("orbit-sudo", True), ("0", False)])
def test_the_smbios_serial_grants_elevation_for_a_boot(
    service_script: ModuleType, monkeypatch: pytest.MonkeyPatch, serial: str, granted: bool
) -> None:
    service = _service(service_script, "smbios-serial")
    monkeypatch.setattr(service, "_serial", lambda: serial)
    assert service._sudo_granted() is granted


@pytest.mark.parametrize(
    ("answers", "granted"),
    [
        ([(200, "1")], True),
        ([(200, "1\n")], True),
        ([(200, "0")], False),
        ([(404, "")], False),  # the attribute is absent
        ([(503, ""), (503, ""), (200, "1")], True),  # the server is not ready yet
    ],
)
def test_the_instance_metadata_grants_elevation_for_a_boot(
    service_script: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[int, str]],
    granted: bool,
) -> None:
    service = _service(service_script, "gce-metadata")
    monkeypatch.setattr(service, "_log", lambda message: None)
    monkeypatch.setattr(service.stopping, "wait", lambda seconds: False)
    with GceMetadata(answers) as metadata:
        monkeypatch.setattr(service_script, "SUDO_METADATA_URL", metadata.url("orbit-sudo"))
        assert service._sudo_granted() is granted
    assert metadata.asked == [
        ("/computeMetadata/v1/instance/attributes/orbit-sudo", "Google")
    ] * len(answers)


def test_a_metadata_server_that_never_answers_grants_nothing(
    service_script: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket() as probe:  # a port where nothing listens
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    service = _service(service_script, "gce-metadata")
    logged: list[str] = []
    monkeypatch.setattr(service, "_log", logged.append)
    monkeypatch.setattr(service.stopping, "wait", lambda seconds: False)
    monkeypatch.setattr(service_script, "SUDO_METADATA_URL", f"http://127.0.0.1:{port}/")
    monkeypatch.setattr(service_script, "METADATA_WAIT_SEC", 0.5)
    started = time.monotonic()
    assert service._sudo_granted() is False
    assert time.monotonic() - started < 10
    assert logged and "did not answer" in logged[0]


def test_the_framework_is_installed_and_its_marker_written_last(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registry,  # type: ignore[no-untyped-def]
) -> None:
    registry(_disk())
    edits: list[tuple[bool, str]] = []
    merged: list[str] = []
    monkeypatch.setattr(
        installer,
        "guestfish",
        lambda disk, commands, *, readonly=False: edits.append((readonly, commands)),
    )
    monkeypatch.setattr(installer, "merge", lambda hive, text: merged.append(text))
    identity = "sha256:" + "a" * 64
    monkeypatch.setattr(
        sys,
        "argv",
        ["install.py", str(tmp_path / "d.qcow2"), "/framework", "/python", "--user", "user",
         "--identity", identity, "--guestd-clients", "172.30.0.1",
         "--sudo-grant", "smbios-serial"],
    )  # fmt: skip
    assert installer.main() == 0
    *reads, install = edits
    assert [readonly for readonly, _ in reads] == [True, True, True]  # hives, read without writing
    assert len(merged) == 1 and "ControlSet001" in merged[0]
    assert '\\"user\\" 172.30.0.1 smbios-serial"' in merged[0]
    assert not install[0]
    steps = [line.strip() for line in install[1].strip().splitlines()]
    assert steps[:3] == [
        "mkdir-p /ProgramData/Orbit",
        "rm-rf /ProgramData/Orbit/guestd",
        "rm-rf /ProgramData/Orbit/cua-driver",
    ]
    assert "copy-in /framework/guestd /ProgramData/Orbit" in steps
    assert "copy-in /framework/cua-driver /ProgramData/Orbit" in steps
    assert {"rm-rf /ProgramData/Orbit/python", "copy-in /python /ProgramData/Orbit"} <= set(steps)
    assert steps[-1] == f'write /ProgramData/Orbit/framework "{identity}\\n"'
    assert steps[-2].startswith("upload ") and steps[-2].endswith("/Windows/System32/config/SYSTEM")


def test_a_disk_that_lacks_something_prints_one_line_and_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    registry,  # type: ignore[no-untyped-def]
) -> None:
    registry(_disk(users=("Administrator",)))
    edits: list[str] = []
    monkeypatch.setattr(
        installer, "guestfish", lambda disk, commands, *, readonly=False: edits.append(commands)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["install.py", str(tmp_path / "d.qcow2"), "/framework", "/python", "--user", "user",
         "--identity", "sha256:" + "a" * 64, "--guestd-clients", "172.30.0.1",
         "--sudo-grant", "smbios-serial"],
    )  # fmt: skip
    assert installer.main() == 1
    assert capsys.readouterr().err.startswith("Orbit: the agent account 'user' does not exist")
    assert all("upload" not in commands for commands in edits)  # only the reads ran


def test_a_hibernated_disk_is_not_written_to(monkeypatch: pytest.MonkeyPatch) -> None:
    def hibernated(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args, 1, "", "libguestfs: error: mount: Windows is hibernated, refused to mount"
        )

    monkeypatch.setattr(installer.subprocess, "run", hibernated)
    with pytest.raises(installer.Lacks, match="not shut down completely"):
        installer.guestfish(Path("/d.qcow2"), "ls /")


def test_the_service_starts_cua_driver_alone_with_its_usage_reports_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    spec = importlib.util.spec_from_file_location("service", guestd.SOURCE / "service.py")
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    service = object.__new__(script.Service)
    service.stopping = threading.Event()
    service._lock_down = service._open_port = lambda: None
    service._sudo_granted = lambda: False
    tokens = iter([1])
    service._agent_token = lambda: next(tokens, None)
    service._environment = lambda token, sudo, extra=None: dict(extra or {})
    service._reap = lambda running: False
    service.kernel = SimpleNamespace(TerminateProcess=lambda *_: None, CloseHandle=lambda *_: None)
    started: dict[str, dict[str, str]] = {}

    def start(token: int, command: str, environment: dict[str, str]) -> int:
        started[command] = environment
        if len(started) == 2:
            service.stopping.set()
        return len(started)

    service._start = start
    service._keep_up()
    (guestd_command, guestd_environment), (driver, environment) = started.items()
    assert "guestd" in guestd_command and "cua-driver.exe" in driver
    assert environment == {"CUA_TELEMETRY_ENABLED": "false"}
    assert guestd_environment == {}  # the agent's commands, which guestd starts, are not told
