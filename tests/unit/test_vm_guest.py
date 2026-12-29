"""What a Provider does in a VM's guest through guestd, whatever hosts the VM."""

from __future__ import annotations

import asyncio
import json
import zlib
from pathlib import Path
from typing import Any

import pytest

from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import PreparedTaskImage, SandboxRequest, SandboxRole
from orbit.core.taskspec import NetworkPolicy, OperatingSystem, Resources
from orbit.run.providers import vm_guest

pytestmark = pytest.mark.unit

DIGEST = "sha256:" + "a" * 64


def request(**overrides: object) -> SandboxRequest:
    base: dict[str, object] = {
        "episode_id": "e1",
        "prepared_image": PreparedTaskImage(
            kind="vm",
            source="external-ref",
            input_identity=DIGEST,
            runtime_ref="/tmp/disk.qcow2",
            prepared_identity=DIGEST,
            resolved_reference="local:///tmp/disk.qcow2",
        ),
        "resources": Resources(cpus=2, memory_mb=2048),
        "network": NetworkPolicy(),
    }
    return SandboxRequest(**(base | overrides))  # type: ignore[arg-type]


def test_a_root_reports_what_it_holds_and_has_free_in_whole_mib() -> None:
    class Client:
        async def disk_usage(self, path: str) -> tuple[int, int, int]:
            assert path == "C:\\"
            return 1 << 40, (4200 << 20) + 1, (900 << 20) + 5

    usage = asyncio.run(vm_guest.root_usage_mb(Client(), OperatingSystem.WINDOWS))  # type: ignore[arg-type]
    assert usage == (4201, 900)


def test_an_unreadable_root_fails_the_start() -> None:
    class Client:
        async def disk_usage(self, _path: str) -> tuple[int, int, int]:
            raise RuntimeError("disk probe failed")

    with pytest.raises(ProviderStartError, match="disk probe failed"):
        asyncio.run(vm_guest.root_usage_mb(Client(), OperatingSystem.LINUX))  # type: ignore[arg-type]


class _Guest:
    """A guest whose root holds 3000 MiB and has ``free_mb`` free, ``extended_mb`` once its
    root is extended over the disk."""

    def __init__(self, free_mb: int, extended_mb: int, *, extends: bool = True) -> None:
        self.free_mb, self.extended_mb = free_mb, extended_mb
        self.extends = extends
        self.extended = 0
        self.reserved: list[int] = []

    async def release_reserve(self) -> int:
        return 0

    async def exec(self, _argv: list[str], **_kwargs: object) -> tuple[int, str, str, bool]:
        self.extended += 1
        self.free_mb = self.extended_mb
        return (0, "", "", False) if self.extends else (1, "", "growfs failed", False)

    async def disk_usage(self, _path: str) -> tuple[int, int, int]:
        return 1 << 40, 3000 << 20, self.free_mb << 20

    async def reserve(self, free_mb: int) -> int:
        self.reserved.append(free_mb)
        return free_mb + 64


def test_a_root_short_of_its_room_is_extended_and_the_reserve_holds_the_rest(
    tmp_path: Path,
) -> None:
    guest = _Guest(free_mb=1700, extended_mb=3700)
    free = asyncio.run(vm_guest.fit_root(guest, OperatingSystem.LINUX, 2048, tmp_path, 500))  # type: ignore[arg-type]
    assert (free, guest.extended, guest.reserved) == (2112, 1, [2048])
    # What its snapshot holds, and what the root holds once ready, for its own snapshot.
    record = json.loads((tmp_path / vm_guest.STORAGE_RECORD).read_text())
    assert record == {"written_mb": 500, "used_mb": 3000}


def test_a_root_with_room_enough_is_not_extended(tmp_path: Path) -> None:
    guest = _Guest(free_mb=9000, extended_mb=9000)
    asyncio.run(vm_guest.fit_root(guest, OperatingSystem.WINDOWS, 2048, tmp_path, 0))  # type: ignore[arg-type]
    assert guest.extended == 0 and guest.reserved == [2048]


def test_a_root_short_of_the_room_and_orbits_reserve_fails_the_start(tmp_path: Path) -> None:
    guest = _Guest(free_mb=100, extended_mb=2048 + 255)
    with pytest.raises(ProviderStartError, match=r"2303 MB free .* needs 2304 MB"):
        asyncio.run(vm_guest.fit_root(guest, OperatingSystem.LINUX, 2048, tmp_path, 0))  # type: ignore[arg-type]
    assert guest.reserved == []
    guest = _Guest(free_mb=100, extended_mb=9000, extends=False)
    with pytest.raises(ProviderStartError, match="growfs failed"):
        asyncio.run(vm_guest.fit_root(guest, OperatingSystem.LINUX, 2048, tmp_path, 0))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("ready_mb", "expected_mb"), [(3000, 500), (3400, 100), (3500, 0), (3700, 0)]
)
def test_deleting_inherited_files_returns_at_most_the_space_the_snapshot_held(
    tmp_path: Path, ready_mb: int, expected_mb: int
) -> None:
    (tmp_path / vm_guest.STORAGE_RECORD).write_text(
        json.dumps({"written_mb": 500, "used_mb": ready_mb})
    )
    guest = _Guest(free_mb=9000, extended_mb=9000)
    held = asyncio.run(vm_guest.root_held(guest, OperatingSystem.WINDOWS, tmp_path, name="vm"))  # type: ignore[arg-type]
    assert held == (expected_mb, 3000)


def test_a_root_holds_what_it_gained_since_ready_over_what_its_snapshot_held(
    tmp_path: Path,
) -> None:
    (tmp_path / vm_guest.STORAGE_RECORD).write_text(
        json.dumps({"written_mb": 500, "used_mb": 2500})
    )
    guest = _Guest(free_mb=9000, extended_mb=9000)
    held = asyncio.run(vm_guest.root_held(guest, OperatingSystem.LINUX, tmp_path, name="vm"))  # type: ignore[arg-type]
    assert held == (500 + 3000 - 2500, 3000)
    (tmp_path / vm_guest.STORAGE_RECORD).unlink()
    with pytest.raises(ProviderStartError, match="vm has no record of its storage at ready"):
        asyncio.run(vm_guest.root_held(guest, OperatingSystem.LINUX, tmp_path, name="vm"))  # type: ignore[arg-type]


def test_desktop_readiness_retries_a_transient_probe_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Client:
        def __init__(self) -> None:
            self.calls = 0

        async def screenshot(self) -> bytes:
            self.calls += 1
            if self.calls == 1:
                raise TimeoutError
            return b"non-flat-png"

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(vm_guest.asyncio, "sleep", no_sleep)
    client = Client()
    asyncio.run(vm_guest.await_desktop(client, timeout_sec=1))  # type: ignore[arg-type]
    assert client.calls == 2


def test_windows_guest_contract_is_read_from_guestd_health() -> None:
    class Client:
        async def health(self) -> dict[str, object]:
            return {
                "os": "windows",
                "agent_user": "user",
                "agent_home": r"C:\Users\user",
                "gui": True,
            }

        async def exists(self, path: str) -> bool:
            return path == r"C:\Users\user"

    observed = asyncio.run(
        vm_guest.read_guest_contract(  # type: ignore[arg-type]
            Client(), request(os=OperatingSystem.WINDOWS)
        )
    )
    assert observed == ("user", r"C:\Users\user", True)


def test_windows_guest_account_comparison_is_case_insensitive() -> None:
    class Client:
        def __init__(self, user: str) -> None:
            self.user = user

        async def health(self) -> dict[str, object]:
            return {
                "os": "windows",
                "agent_user": self.user,
                "agent_home": r"C:\Users\User",
                "gui": True,
            }

        async def exists(self, path: str) -> bool:
            return path == r"C:\Users\User"

    observed = asyncio.run(
        vm_guest.read_guest_contract(  # type: ignore[arg-type]
            Client("User"), request(os=OperatingSystem.WINDOWS)
        )
    )
    assert observed == ("User", r"C:\Users\User", True)
    with pytest.raises(ProviderCapabilityError, match="prepared for agent account 'other'"):
        asyncio.run(
            vm_guest.read_guest_contract(  # type: ignore[arg-type]
                Client("other"), request(os=OperatingSystem.WINDOWS)
            )
        )


def test_a_linux_disk_must_be_prepared_for_the_tasks_agent_account() -> None:
    class Client:
        def __init__(self, user: str) -> None:
            self.user = user

        async def health(self) -> dict[str, object]:
            return {"os": "linux", "gui": True, "agent_user": self.user, "agent_home": "/home/u"}

        async def exists(self, path: str) -> bool:
            return path == "/home/u"

    contract = asyncio.run(
        vm_guest.read_guest_contract(Client("user"), request())  # type: ignore[arg-type]
    )
    assert contract == ("user", "/home/u", True)
    with pytest.raises(ProviderCapabilityError, match="prepared for agent account 'app'"):
        asyncio.run(vm_guest.read_guest_contract(Client("app"), request()))  # type: ignore[arg-type]
    with pytest.raises(ProviderCapabilityError, match="prepared for agent account 'User'"):
        asyncio.run(vm_guest.read_guest_contract(Client("User"), request()))  # type: ignore[arg-type]


def test_windows_health_must_declare_its_agent_identity() -> None:
    class Client:
        async def health(self) -> dict[str, object]:
            return {"os": "windows", "gui": True}

        async def exists(self, path: str) -> bool:
            return False

    with pytest.raises(ProviderCapabilityError, match="agent account"):
        asyncio.run(
            vm_guest.read_guest_contract(  # type: ignore[arg-type]
                Client(), request(os=OperatingSystem.WINDOWS)
            )
        )


@pytest.mark.parametrize("role", [SandboxRole.SOLVER, SandboxRole.VERIFIER])
@pytest.mark.parametrize("sudo", [False, True])
@pytest.mark.parametrize(
    "framework_admin,agent_admin", [(True, False), (True, True), (False, False)]
)
async def test_windows_privileges_must_match_framework_and_agent_roles(
    sudo: bool, framework_admin: bool, agent_admin: bool, role: SandboxRole
) -> None:
    """The framework must be Administrator, and an agent's account exactly as elevated as
    asked; a verifier runs no agent, so its account is left as its disk has it."""
    asked: list[str | None] = []

    class Client:
        async def exec(self, argv, *, run_as, timeout_sec):
            asked.append(run_as)
            elevated = framework_admin if run_as is None else agent_admin
            return 0, f"{int(elevated)}\r\n", "", False

    sandbox = request(os=OperatingSystem.WINDOWS, role=role, sudo=sudo)
    check = vm_guest.verify_windows_privileges(Client(), "user", sandbox)
    agent = role is not SandboxRole.VERIFIER
    if framework_admin and (not agent or agent_admin == sudo):
        await check
        assert asked == ([None, "user"] if agent else [None])
    else:
        with pytest.raises(ProviderCapabilityError, match=r"Windows .* token"):
            await check


def _png(rows: list[bytes]) -> bytes:
    """A PNG of one-byte grey pixels, one row per entry."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")
        )

    header = len(rows[0]).to_bytes(4, "big") + len(rows).to_bytes(4, "big") + bytes([8, 0, 0, 0, 0])
    pixels = zlib.compress(b"".join(b"\0" + row for row in rows))
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def test_a_desktop_that_drew_nothing_is_blank() -> None:
    assert vm_guest.is_blank(_png([b"\x10" * 64] * 32))
    assert not vm_guest.is_blank(_png([bytes(range(64))] * 32))
    assert not vm_guest.is_blank(b"not a png")  # unreadable is not blank


class _ExecClient:
    """A guestd client that answers each command with the next of ``answers``."""

    def __init__(self, *answers: tuple[int, str, str, bool]) -> None:
        self.answers = list(answers)
        self.commands: list[tuple[list[str], dict[str, Any]]] = []

    async def exec(self, argv: list[str], **options: Any) -> tuple[int, str, str, bool]:
        self.commands.append((list(argv), options))
        return self.answers.pop(0) if self.answers else (0, "", "", False)


async def test_a_windows_guest_is_asked_to_power_off() -> None:
    client = _ExecClient()
    await vm_guest.power_off(client, OperatingSystem.WINDOWS, name="vm")  # type: ignore[arg-type]
    assert [argv for argv, _ in client.commands] == [["shutdown.exe", "/s", "/t", "1"]]


async def test_a_linux_guest_flushes_its_disk_before_it_powers_off() -> None:
    client = _ExecClient()
    await vm_guest.power_off(client, OperatingSystem.LINUX, name="vm")  # type: ignore[arg-type]
    assert [argv for argv, _ in client.commands] == [
        ["sync"],
        ["systemctl", "poweroff", "--no-block"],
    ]
    unflushed = _ExecClient((1, "", "I/O error", False))
    with pytest.raises(ProviderStartError, match="could not flush vm: I/O error"):
        await vm_guest.power_off(unflushed, OperatingSystem.LINUX, name="vm")  # type: ignore[arg-type]
    assert len(unflushed.commands) == 1  # never powered off unflushed
    refused = _ExecClient((0, "", "", False), (0, "", "", True))
    with pytest.raises(ProviderStartError, match="could not shut down vm"):
        await vm_guest.power_off(refused, OperatingSystem.LINUX, name="vm")  # type: ignore[arg-type]


async def test_an_upload_gets_windows_permissions_for_whom_it_was_for() -> None:
    client = _ExecClient()
    await vm_guest.reset_windows_acl(client, r"C:\Users\o'brien\in", agent="o'brien")  # type: ignore[arg-type]
    ((argv, _),) = client.commands
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    assert argv[4].startswith("$target = 'C:\\Users\\o''brien\\in'; $agent = 'o''brien';\n")
    failing = _ExecClient((1, "", "denied", False))
    with pytest.raises(ProviderStartError, match="could not set upload permissions"):
        await vm_guest.reset_windows_acl(failing, r"C:\x", agent=None)  # type: ignore[arg-type]


# --- views of a snapshot's volumes -----------------------------------------------------


async def test_a_linux_verifier_mounts_views_from_the_disk_named_for_them() -> None:
    client = _ExecClient((0, '["/work"]\n', "", False))
    assert await vm_guest.mount_views(client, OperatingSystem.LINUX, ["/work"]) == ("/work",)  # type: ignore[arg-type]
    ((argv, _),) = client.commands
    assert argv[-3:] == ["views", vm_guest.VIEW_DISK_NAME, '["/work"]']


async def test_a_windows_verifier_finds_its_view_disk_by_name_or_as_the_one_other_disk() -> None:
    """QEMU's disk shows its serial, and GCE's SCSI disk its device name; a cloud's NVMe disk
    may show neither, so after 20 s without it the one disk that is neither the boot disk
    nor the system's is taken. The script runs in PowerShell, which the Host lacks, so its
    lookup is read here."""
    client = _ExecClient()
    path = r"C:\Users\o'brien\out"
    assert await vm_guest.mount_views(client, OperatingSystem.WINDOWS, [path]) == (path,)  # type: ignore[arg-type]
    ((argv, _),) = client.commands
    script = argv[-1]
    assert script.startswith("$paths = ConvertFrom-Json '[\"C:\\\\Users\\\\o''brien")
    lookup = script[script.index("for ($i") : script.index("if (-not $disk) { throw")]
    by_name, fallback = lookup.split("if (-not $disk -and $i -ge 20)")
    assert f"\"$($_.SerialNumber)\".Trim() -eq '{vm_guest.VIEW_DISK_NAME}'" in by_name
    assert "Where-Object { -not $_.IsBoot -and -not $_.IsSystem }" in fallback
    assert "if ($others.Count -eq 1) { $disk = $others[0] }" in fallback
    assert "$i -lt 60" in lookup
    failing = _ExecClient((1, "", "no disk with the serial orbit-view appeared", False))
    with pytest.raises(ProviderStartError, match="could not mount views"):
        await vm_guest.mount_views(failing, OperatingSystem.WINDOWS, [path])  # type: ignore[arg-type]
