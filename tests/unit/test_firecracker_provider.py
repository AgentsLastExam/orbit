"""The microVM backend's decisions that can be checked without booting one.

Booting needs KVM and the runner image, so it is covered by the conformance suite behind
``needs_kvm``. What belongs here is what must be right before anything is provisioned:
the machine's configuration, the guest's settings, the egress rules and the records that
retention and snapshots trust.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from orbit.core.capability import Arch
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import (
    SANDBOX_GATEWAY_PORT,
    DesktopResolution,
    Identity,
    PreparedTaskImage,
    ResolvedImage,
    ResourceAllocation,
    SandboxRequest,
)
from orbit.core.taskspec import (
    DEFAULT_STORAGE_MB,
    ContainerFeature,
    ImageKind,
    NetworkMode,
    NetworkPolicy,
    OperatingSystem,
    Resources,
)
from orbit.run.guestd.protocol import RESERVE_MB
from orbit.run.providers.firecracker import guest_init
from orbit.run.providers.firecracker.provider import (
    GUEST_TAP,
    HOST_IP,
    SEED_MB,
    SNAPSHOT_PREFIX,
    SNAPSHOT_RECORD,
    SNAPSHOT_STATE,
    FirecrackerProvider,
    FirecrackerSandbox,
    _inject,
    _restore_disk,
    _sparse_digest,
    _view_devices,
    _vm_config,
)
from orbit.run.providers.storage import HOST_RESERVE_MB, disk_mb

pytestmark = pytest.mark.unit

DIGEST = "sha256:" + "1" * 64
RUNNER_ENTRYPOINT = (
    Path(__file__).resolve().parents[2] / "images/runtimes/firecracker-runner/entrypoint.sh"
)
#: e2fsprogs lives in sbin, which an account's PATH may leave out.
E2FS_PATH = os.pathsep.join([os.environ.get("PATH", ""), "/usr/sbin", "/sbin"])
needs_e2fsprogs = pytest.mark.skipif(
    shutil.which("mke2fs", path=E2FS_PATH) is None, reason="needs e2fsprogs"
)


def request(**overrides: object) -> SandboxRequest:
    base: dict[str, object] = {
        "episode_id": "e1",
        "prepared_image": PreparedTaskImage(
            kind="container",
            source="external-ref",
            input_identity=DIGEST,
            runtime_ref=f"image@{DIGEST}",
            prepared_identity=DIGEST,
            resolved_reference=f"image@{DIGEST}",
        ),
        "resources": Resources(cpus=2, memory_mb=2048),
        "network": NetworkPolicy(mode=NetworkMode.BLOCK),
        "gateway_url": "http://0.0.0.0:8931",
    }
    return SandboxRequest(**(base | overrides))  # type: ignore[arg-type]


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, *argv: str, timeout: float = 120) -> tuple[int, str, str]:
        self.calls.append(argv)
        return 0, "", ""

    def rules(self) -> list[str]:
        return [argv[-1] for argv in self.calls if argv[:2] == ("docker", "exec")]


class _Client:
    def __init__(self) -> None:
        self.env: dict[str, str] | None = None
        self.relays: list[tuple[str | None, list[str], bool]] = []

    async def egress_relay(self, proxy, *, bypass=(), desktop=False):  # type: ignore[no-untyped-def]
        self.relays.append((proxy, list(bypass), desktop))
        return "127.0.0.1:41999" if proxy else None

    async def exec(
        self, argv, *, cwd=None, env=None, timeout_sec=None, run_as=None, output_sink=None
    ):  # type: ignore[no-untyped-def]
        self.env = env
        return 0, "", "", False

    async def close(self) -> None:
        return None


def sandbox(
    req: SandboxRequest, tmp_path: Path, client: _Client | None = None
) -> FirecrackerSandbox:
    client = client or _Client()
    return FirecrackerSandbox(
        sandbox_id="e1-abc",
        request=req,
        container="orbit-fc-test",
        storage=tmp_path / "storage",
        client=client,  # type: ignore[arg-type]
        file_client=client,  # type: ignore[arg-type]
        resolved_image=ResolvedImage(
            kind="container",
            prepared_identity=DIGEST,
            observed_identity=DIGEST,
            observed_ref=str(tmp_path / "rootfs.ext4"),
        ),
        allocation=ResourceAllocation(
            cpus=2,
            memory_mb=2048,
            storage_mb=16384,
            sudo=False,
            network_mode=req.network.mode,
            provider="firecracker",
            leaf="firecracker",
        ),
        agent_user="user",
        agent_home="/home/user",
        host_ip="172.17.0.1",
        snapshot_dir=tmp_path / "snapshots",
        runner_image="orbit-firecracker-runner:test",
    )


async def test_kvm_needs_no_access_of_this_accounts_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker's daemon opens /dev/kvm for the runner, so an account outside the kvm group
    runs microVMs."""
    exists = Path.exists
    devices = {"/dev/kvm", "/dev/net/tun"}
    monkeypatch.setattr(Path, "exists", lambda self: str(self) in devices or exists(self))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr("os.access", lambda *_args, **_kwargs: False)
    await FirecrackerProvider().preflight()


async def test_its_profile_is_x86_64_linux_microvms_with_every_network_mode() -> None:
    (profile,) = await FirecrackerProvider().profiles()
    assert (profile.provider, profile.kind, profile.os, profile.arch) == (
        "firecracker",
        ImageKind.CONTAINER,
        OperatingSystem.LINUX,
        Arch.X86_64,
    )
    assert profile.network_modes == frozenset(NetworkMode)
    assert profile.snapshot is True
    assert profile.max_cpus == 32
    assert not profile.gpus
    assert profile.container_features == {
        ContainerFeature.PERF,
        ContainerFeature.BPF,
        ContainerFeature.IO_URING,
        ContainerFeature.RAW_SOCKETS,
        ContainerFeature.USER_NAMESPACES,
        ContainerFeature.MOUNT,
    }


async def test_gpus_vm_images_and_other_systems_are_refused_before_anything_starts() -> None:
    provider = FirecrackerProvider()
    with pytest.raises(ProviderCapabilityError, match="attaches no GPUs"):
        await provider.accepts(request(resources=Resources(gpus=1)))
    vm = request(
        prepared_image=PreparedTaskImage(
            kind="vm",
            source="external-ref",
            input_identity=DIGEST,
            runtime_ref="/tmp/disk.qcow2",
            prepared_identity=DIGEST,
            resolved_reference="local:///tmp/disk.qcow2",
        )
    )
    with pytest.raises(ProviderCapabilityError, match="starts container Sandboxes, not vm"):
        await provider.accepts(vm)
    with pytest.raises(ProviderCapabilityError, match="runs linux, not windows"):
        await provider.accepts(request(os=OperatingSystem.WINDOWS))
    with pytest.raises(ProviderCapabilityError, match="33 CPUs exceed its 32"):
        await provider.accepts(request(resources=Resources(cpus=33)))


def test_the_machine_boots_the_shared_kernel_on_the_read_only_root() -> None:
    config = _vm_config(cpus=3, memory_mb=1536, hostname="orbit-x", restored=True)
    args = config["boot-source"]["boot_args"]  # type: ignore[index]
    assert "root=/dev/vda ro" in args
    assert f"ip=172.30.0.2::{HOST_IP}:255.255.255.0:orbit-x:eth0:off" in args
    assert args.endswith("init=/opt/orbit-python/bin/python3 -- -I /opt/orbit/firecracker/init.py")
    drives = config["drives"]
    assert [(d["drive_id"], d["is_read_only"]) for d in drives] == [  # type: ignore[index, union-attr]
        ("rootfs", True),
        ("rw", False),
        ("state", False),
    ]
    assert config["machine-config"] == {"vcpu_count": 3, "mem_size_mib": 1536, "smt": False}
    assert config["network-interfaces"][0]["host_dev_name"] == GUEST_TAP  # type: ignore[index]


def test_a_separate_verifier_sees_only_read_only_snapshot_disks_after_its_own() -> None:
    config = _vm_config(cpus=2, memory_mb=1024, hostname="v", restored=False, views=2)
    drives = config["drives"]
    assert [(d["drive_id"], d["is_read_only"]) for d in drives] == [  # type: ignore[index, union-attr]
        ("rootfs", True),
        ("rw", False),
        ("view0", True),
        ("view1", True),
    ]
    assert _view_devices(["/work"]) == {"root": "/dev/vdc", "state": "/dev/vdd", "paths": ["/work"]}


def test_the_guest_gets_the_run_resolution_the_gateway_and_the_request_env(
    tmp_path: Path,
) -> None:
    provider = FirecrackerProvider(overlay_dir=tmp_path)
    req = request(env={"TASK": "1"}, desktop_resolution=DesktopResolution(width=1366, height=768))
    provider._write_config(tmp_path, req, "orbit-host")
    sandbox_json = json.loads((tmp_path / "sandbox.json").read_text())
    assert sandbox_json["env"] == {
        "TASK": "1",
        "VNC_RESOLUTION": "1366x768",
        "ORBIT_GATEWAY_URL": f"http://{HOST_IP}:{SANDBOX_GATEWAY_PORT}",
    }
    assert sandbox_json["agent_user"] == "user"
    assert sandbox_json["restored"] is False
    vm = json.loads((tmp_path / "vm.json").read_text())
    assert vm["machine-config"]["vcpu_count"] == 2


def test_the_gateway_is_reached_at_the_runner_on_the_fixed_port(tmp_path: Path) -> None:
    assert sandbox(request(), tmp_path).gateway_url == f"http://{HOST_IP}:{SANDBOX_GATEWAY_PORT}"


@pytest.mark.asyncio
async def test_sealing_drops_everything_but_replies_and_the_episode_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", recorder)
    sealed = sandbox(
        request(network=NetworkPolicy(mode=NetworkMode.ALLOWLIST, allowed_hosts=("example.com",)),
                proxy_url="http://0.0.0.0:9000"),
        tmp_path,
    )  # fmt: skip
    await sealed.close_egress()
    rules = recorder.rules()
    assert rules[0] == f"iptables -w -I FORWARD 1 -i {GUEST_TAP} -j DROP"
    assert any("--dports 8931,9000 -j ACCEPT" in rule for rule in rules)
    assert any("--ctdir REPLY" in rule for rule in rules)
    assert rules[-1] == f"iptables -w -I INPUT 1 -i {GUEST_TAP} -j DROP"
    recorder.calls.clear()
    await sealed.open_egress()
    assert all(rule.startswith("iptables -w -D ") for rule in recorder.rules())


@pytest.mark.asyncio
async def test_an_open_task_is_never_sealed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", recorder)
    await sandbox(request(network=NetworkPolicy(mode=NetworkMode.OPEN)), tmp_path).close_egress()
    assert recorder.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network",
    [
        NetworkPolicy(mode=NetworkMode.ALLOWLIST, allowed_hosts=("example.com",)),
        NetworkPolicy(mode=NetworkMode.BLOCKLIST, blocked_hosts=("example.com",)),
    ],
)
async def test_a_sealed_sandbox_under_a_list_gets_the_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, network: NetworkPolicy
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", recorder)
    client = _Client()
    req = request(
        network=network,
        proxy_url="http://0.0.0.0:9000",
        proxy_token="t0ken",
    )
    box = sandbox(req, tmp_path, client)
    await box.exec(["true"], identity=Identity.AGENT)
    assert client.env is None
    await box.close_egress()
    bypass = [HOST_IP, "localhost", "127.0.0.1"]
    assert client.relays == [(f"http://t0ken:@{HOST_IP}:9000", bypass, False)]
    await box.exec(["true"], identity=Identity.AGENT)
    assert client.env is not None
    assert client.env["HTTPS_PROXY"] == "http://127.0.0.1:41999"
    # A verifier's command too, under its own allowlist.
    await box.exec(["true"])
    assert client.env is not None and client.env["HTTPS_PROXY"] == "http://127.0.0.1:41999"
    # A verifier sealed after the agent keeps one seal, which one opening lifts.
    sealed = recorder.rules()
    await box.close_egress()
    assert recorder.rules() == sealed
    assert len(client.relays) == 2
    await box.open_egress()
    assert client.relays[-1] == (None, [], False)
    await box.exec(["true"], identity=Identity.AGENT)
    assert client.env is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network",
    [
        NetworkPolicy(mode=NetworkMode.ALLOWLIST, allowed_hosts=("example.com",)),
        NetworkPolicy(mode=NetworkMode.BLOCKLIST, blocked_hosts=("example.com",)),
    ],
)
async def test_the_gateway_and_proxy_are_routed_to_the_host(
    monkeypatch: pytest.MonkeyPatch, network: NetworkPolicy
) -> None:
    calls: list[str] = []

    async def fake(*argv: str, timeout: float = 120) -> tuple[int, str, str]:
        calls.append(argv[-1])
        return 0, "172.17.0.1\n" if "ip route" in argv[-1] else "", ""

    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", fake)
    req = request(network=network, proxy_url="http://0.0.0.0:9000")
    assert await FirecrackerProvider()._wire_network("orbit-fc-x", req) == "172.17.0.1"
    rules = "\n".join(calls)
    assert (
        f"-i {GUEST_TAP} -p tcp -d {HOST_IP} --dport {SANDBOX_GATEWAY_PORT} "
        "-j DNAT --to-destination 172.17.0.1:8931" in rules
    )
    assert "--dport 9000 -j DNAT --to-destination 172.17.0.1:9000" in rules


def _snapshot(tmp_path: Path, name: str = "e1-abc", **record: object) -> Path:
    directory = tmp_path / "snapshots" / name
    directory.mkdir(parents=True)
    for disk in ("rootfs.ext4", SNAPSHOT_STATE):
        (directory / disk).write_bytes(b"disk")
    base = {
        "managed": True,
        "episode": "e1",
        "role": "solver",
        "os": "linux",
        "prepared_identity": DIGEST,
        "disks": ["rootfs.ext4", SNAPSHOT_STATE],
        "identity": "sha256:" + "2" * 64,
        "written_mb": 700,
        "baseline": 300 << 20,
    }
    (directory / SNAPSHOT_RECORD).write_text(json.dumps(base | record))
    return directory


def test_a_snapshot_keeps_one_writable_state_disk_over_the_root(tmp_path: Path) -> None:
    directory = _snapshot(tmp_path)
    provider = FirecrackerProvider(snapshot_dir=tmp_path / "snapshots")
    image, record = provider._snapshot_image(f"{SNAPSHOT_PREFIX}e1-abc", request())
    assert image.observed_ref == str(directory / "rootfs.ext4")
    assert image.observed_identity == "sha256:" + "2" * 64
    assert record["disks"] == ["rootfs.ext4", SNAPSHOT_STATE]
    assert record["written_mb"] == 700
    assert record["baseline"] == 300 << 20
    listed = provider._list_snapshots()
    assert [item["handle"] for item in listed] == [f"{SNAPSHOT_PREFIX}e1-abc"]


@pytest.mark.parametrize(
    ("handle", "record", "message"),
    [
        (f"{SNAPSHOT_PREFIX}../escape", {}, "not a Firecracker snapshot handle"),
        ("qemu:snapshot:e1-abc", {}, "not a Firecracker snapshot handle"),
        (f"{SNAPSHOT_PREFIX}e1-abc", {"managed": False}, "not an Orbit snapshot"),
        (f"{SNAPSHOT_PREFIX}e1-abc", {"disks": ["../rootfs.ext4"]}, "not an Orbit snapshot"),
        (f"{SNAPSHOT_PREFIX}e1-abc", {"disks": ["layer-0.ext4"]}, "not an Orbit snapshot"),
        (
            f"{SNAPSHOT_PREFIX}e1-abc",
            {"disks": ["rootfs.ext4", "gone.ext4"]},
            "not an Orbit snapshot",
        ),
        (f"{SNAPSHOT_PREFIX}e1-abc", {"prepared_identity": "sha256:" + "3" * 64}, "prepared"),
    ],
)
def test_only_an_intact_snapshot_of_the_tasks_image_boots(
    tmp_path: Path, handle: str, record: dict[str, object], message: str
) -> None:
    _snapshot(tmp_path, **record)
    provider = FirecrackerProvider(snapshot_dir=tmp_path / "snapshots")
    with pytest.raises(ProviderCapabilityError, match=message):
        provider._snapshot_image(handle, request())


@pytest.mark.asyncio
async def test_a_snapshot_too_large_for_the_new_budget_is_refused_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _snapshot(tmp_path)
    recorder = _Recorder()
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", recorder)
    provider = FirecrackerProvider(snapshot_dir=tmp_path / "snapshots")
    monkeypatch.setattr(provider, "preflight", AsyncMock())
    with pytest.raises(ProviderStartError, match=r"requires 700 MiB.*storage_mb is 512"):
        await provider.create(
            request(snapshot=f"{SNAPSHOT_PREFIX}e1-abc", resources=Resources(storage_mb=512))
        )
    assert recorder.calls == []


@pytest.mark.asyncio
async def test_a_large_disk_may_only_share_blocks_when_a_copy_would_fill_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.ext4"
    source.write_bytes(b"disk")
    usage = shutil.disk_usage(tmp_path)._replace(free=HOST_RESERVE_MB << 20)
    monkeypatch.setattr(shutil, "disk_usage", lambda _: usage)
    copy = AsyncMock(return_value=(1, "", "cannot clone"))
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", copy)
    with pytest.raises(ProviderStartError, match="only 0 MiB above the Host reserve"):
        await _restore_disk(source, tmp_path / SNAPSHOT_STATE, 512, "unused")
    copy.assert_awaited_once()
    assert "--reflink=always" in copy.await_args.args


@pytest.mark.asyncio
async def test_restored_writes_are_private_and_do_not_materialize_a_sparse_disk(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.ext4"
    state = tmp_path / SNAPSHOT_STATE
    with source.open("wb") as out:
        out.write(b"kept")
        out.truncate(disk_mb(0, 4096) << 20)
    await _restore_disk(source, state, 4096, "unused")
    assert state.stat().st_size == source.stat().st_size
    assert state.stat().st_blocks < 1 << 14
    with state.open("r+b") as copy:
        copy.write(b"fork")
    with source.open("rb") as saved:
        assert saved.read(4) == b"kept"


def _disk_mb(call: tuple[str, ...]) -> int:
    return int(next(arg for arg in call if arg.startswith("RW_DISK_MB=")).split("=")[1])


@pytest.mark.asyncio
async def test_a_restored_microvm_gets_a_fresh_seed_and_a_private_state_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", recorder)
    provider = FirecrackerProvider(snapshot_dir=tmp_path / "snapshots")
    for req in (request(), request(snapshot=f"{SNAPSHOT_PREFIX}e1-abc")):
        await provider._boot("orbit-fc-x", req, tmp_path, tmp_path / "rootfs.ext4", 4100)
        provider._write_config(tmp_path, req, "orbit-fc-x")
        settings = json.loads((tmp_path / "sandbox.json").read_text())
        drives = json.loads((tmp_path / "vm.json").read_text())["drives"]
        assert settings["restored"] == bool(req.snapshot)
        assert len(drives) == 2 + int(bool(req.snapshot))
        if req.snapshot:
            assert drives[-1]["path_on_host"] == f"/storage/{SNAPSHOT_STATE}"
            assert drives[-1]["is_read_only"] is False
    assert [_disk_mb(call) for call in recorder.calls] == [disk_mb(0, DEFAULT_STORAGE_MB), SEED_MB]


@needs_e2fsprogs
@pytest.mark.asyncio
@pytest.mark.parametrize("room", [0, 200, 1536, DEFAULT_STORAGE_MB, 1 << 18, 1 << 20])
async def test_the_runners_sparse_disk_holds_the_room_and_orbits_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, room: int
) -> None:
    """The disk the runner makes at the size the Provider passes has the room and Orbit's
    reserve free as `df` will show it, with more to spare for what Orbit writes as it starts,
    keeps no blocks for root, and takes almost nothing of the Host until the guest writes:
    from a snapshot that fills its storage_mb to 1 TiB."""
    recorder = _Recorder()
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", recorder)
    sized = request(resources=Resources(cpus=2, memory_mb=2048, storage_mb=max(room, 1)))
    await FirecrackerProvider()._boot(
        "orbit-fc-x", sized, tmp_path, tmp_path / "rootfs.ext4", 4100,
    )  # fmt: skip
    (call,) = recorder.calls
    seed = tmp_path / "seed"
    (seed / "orbit").mkdir(parents=True)
    (seed / "orbit/sandbox.json").write_text("{}")
    disk = tmp_path / "rw.ext4"
    try:
        made = subprocess.run(
            ["bash", "-c", 'source "$1"; shift; make_rw_disk "$@"', "bash",
             str(RUNNER_ENTRYPOINT), str(disk), str(_disk_mb(call)), str(seed)],
            env={**os.environ, "PATH": E2FS_PATH}, capture_output=True, text=True, check=False,
        )  # fmt: skip
        assert made.returncode == 0, made.stderr
        listing = subprocess.run(
            ["tune2fs", "-l", str(disk)],
            env={**os.environ, "PATH": E2FS_PATH}, capture_output=True, text=True, check=True,
        ).stdout  # fmt: skip
        ext4 = {
            key.strip(): value.strip()
            for key, value in (line.split(":", 1) for line in listing.splitlines() if ":" in line)
        }
        assert int(ext4["Reserved block count"]) == 0
        block, blocks = int(ext4["Block size"]), int(ext4["Block count"])
        # Linux's ext4 holds 2 % of the blocks, 4096 at most, back from every writer.
        free = (int(ext4["Free blocks"]) - min(blocks // 50, 4096)) * block
        assert free >= (room + RESERVE_MB + 128) << 20
        assert disk.stat().st_blocks * 512 < 32 << 20
    finally:
        disk.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_a_runner_that_stopped_before_its_network_is_wired_says_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One that could not make its writable disk stops at once; its log says why."""
    log = "mke2fs: Could not allocate block in ext2 filesystem while populating file system"

    async def fake(*argv: str, timeout: float = 120) -> tuple[int, str, str]:
        return (0, "", log) if argv[:2] == ("docker", "logs") else (1, "", "")

    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", fake)
    with pytest.raises(ProviderStartError, match=f"could not find the Host from the runner: {log}"):
        await FirecrackerProvider()._wire_network("orbit-fc-x", request())


@pytest.mark.asyncio
async def test_a_saved_clone_counts_only_what_is_still_on_its_writable_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vm = sandbox(request(), tmp_path)
    vm.storage.mkdir()
    (vm.storage / "storage.json").write_text(json.dumps({"baseline": 300 << 20, "restored": True}))
    Path(vm.resolved_image.observed_ref).write_bytes(b"root")
    (vm.storage / "rw.ext4").write_bytes(b"seed")
    (vm.storage / SNAPSHOT_STATE).write_bytes(b"clone")
    client = AsyncMock()
    client.disk_usage.return_value = (1024 << 20, (500 << 20) + 1, 523 << 20)
    vm._client = client
    monkeypatch.setattr(vm, "_power_off", AsyncMock())
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._check_filesystem", AsyncMock())
    await vm.snapshot(roles=("solver",), reason="kept")
    client.release_reserve.assert_awaited_once()
    directory = vm.snapshot_dir / vm.sandbox_id
    record = json.loads((directory / SNAPSHOT_RECORD).read_text())
    assert record["written_mb"] == 201
    assert record["baseline"] == 300 << 20
    assert (directory / SNAPSHOT_STATE).read_bytes() == b"clone"
    # The seed has no solver state. Losing the active clone must fail the save.
    vm.sandbox_id = "e1-another"
    (vm.storage / SNAPSHOT_STATE).unlink()
    with pytest.raises(ProviderStartError, match="could not copy"):
        await vm.snapshot(roles=("solver",), reason="failed")
    assert not (vm.snapshot_dir / vm.sandbox_id).exists()
    assert (directory / SNAPSHOT_STATE).read_bytes() == b"clone"


@pytest.mark.asyncio
async def test_a_kept_microvm_keeps_its_volumes_when_driven_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later Run can keep the volumes of this private disk with its next snapshot."""
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "guest-token").write_text("token")
    (storage / "sandbox.json").write_text(json.dumps({"volumes": ["/work"]}))
    rootfs = tmp_path / "rootfs.ext4"
    record = {
        "Name": "/orbit-fc-x",
        "Config": {
            "Labels": {
                "orbit.firecracker.managed": "true",
                "orbit.firecracker.retention": "keep",
                "orbit.firecracker.storage": str(storage),
                "orbit.firecracker.role": "solver",
            }
        },
        "State": {"Running": True},
        "Mounts": [
            {"Type": "bind", "Source": str(storage), "Destination": "/storage"},
            {"Type": "bind", "Source": str(rootfs), "Destination": "/images/rootfs.ext4"},
        ],
        "NetworkSettings": {"Ports": {"7000/tcp": [{"HostPort": "4100"}]}},
    }
    provider = FirecrackerProvider(snapshot_dir=tmp_path / "snapshots")

    async def inspect(container: str) -> dict:
        return record

    async def connect(*_: object) -> _Client:
        return _Client()

    async def contract(*_: object) -> tuple[str, str, bool]:
        return "user", "/home/user", False

    async def wire(*_: object) -> str:
        return "172.17.0.1"

    monkeypatch.setattr(provider, "_inspect", inspect)
    monkeypatch.setattr(provider, "_read_guest_contract", contract)
    monkeypatch.setattr(provider, "_wire_network", wire)
    monkeypatch.setattr("orbit.run.providers.firecracker.provider._connect", connect)
    monkeypatch.setattr(
        "orbit.run.providers.firecracker.provider.read_guest_token", lambda _storage: "token"
    )
    monkeypatch.setattr("orbit.run.providers.firecracker.provider.GUEST_PORT", 7000)
    kept = sandbox(request(), tmp_path)
    attached = await provider.attach_retained(
        "firecracker:orbit-fc-x",
        request(),
        kept.allocation,
        kept.resolved_image.model_copy(update={"observed_ref": str(rootfs)}),
    )
    assert attached.volumes == ("/work",)


@pytest.mark.asyncio
async def test_a_kept_container_must_carry_its_own_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "storage"
    record = {
        "Name": "/orbit-fc-x",
        "Config": {
            "Labels": {
                "orbit.firecracker.managed": "true",
                "orbit.firecracker.retention": "keep",
                "orbit.firecracker.storage": str(storage),
            }
        },
        "Mounts": [{"Type": "bind", "Source": str(tmp_path / "other"), "Destination": "/storage"}],
    }

    async def fake(*argv: str, timeout: float = 120) -> tuple[int, str, str]:
        return 0, json.dumps([record]), ""

    monkeypatch.setattr("orbit.run.providers.firecracker.provider._run", fake)
    with pytest.raises(ProviderCapabilityError, match="Orbit-owned"):
        await FirecrackerProvider().destroy_retained("firecracker:orbit-fc-x")
    with pytest.raises(ProviderCapabilityError, match="not a Firecracker sandbox handle"):
        await FirecrackerProvider().destroy_retained("docker:orbit-fc-x")


def test_sparse_digest_covers_size_offsets_and_bytes(tmp_path: Path) -> None:
    def disk(name: str, size: int, writes: dict[int, bytes]) -> Path:
        path = tmp_path / name
        with path.open("wb") as handle:
            handle.truncate(size)
            for offset, data in writes.items():
                handle.seek(offset)
                handle.write(data)
        return path

    a = disk("a", 1 << 22, {0: b"x" * 4096, 1 << 21: b"y" * 4096})
    same = disk("same", 1 << 22, {0: b"x" * 4096, 1 << 21: b"y" * 4096})
    moved = disk("moved", 1 << 22, {0: b"x" * 4096, (1 << 21) + 4096: b"y" * 4096})
    longer = disk("longer", 1 << 23, {0: b"x" * 4096, 1 << 21: b"y" * 4096})
    assert _sparse_digest(a) == _sparse_digest(same)
    assert _sparse_digest(a) != _sparse_digest(moved)
    assert _sparse_digest(a) != _sparse_digest(longer)


def test_the_init_and_the_image_config_ride_in_the_rootfs(tmp_path: Path) -> None:
    tar_path = tmp_path / "rootfs.tar"
    with tarfile.open(tar_path, "w") as tar:
        info = tarfile.TarInfo("etc/hostname")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"box\n"))
    config = {"Env": ["A=1"], "Entrypoint": None, "Cmd": ["sleep", "infinity"], "User": "user",
              "WorkingDir": "/work"}  # fmt: skip
    blocks, entries = _inject(tar_path, config)
    with tarfile.open(tar_path) as tar:
        members = {member.name: member for member in tar.getmembers()}
        assert json.loads(tar.extractfile("opt/orbit/firecracker/image.json").read()) == config  # type: ignore[union-attr]
        init = tar.extractfile("opt/orbit/firecracker/init.py").read()  # type: ignore[union-attr]
    assert init == Path(guest_init.__file__).read_bytes()
    for name in ("opt/orbit/firecracker", "opt/orbit/firecracker/rw", "opt/orbit/firecracker/old"):
        assert members[name].isdir() and members[name].mode == 0o700
    assert members["opt/orbit/firecracker/init.py"].uid == 0
    assert entries >= len(members) and blocks >= 3


# --- the guest's init ----------------------------------------------------------------


def test_the_init_resolves_an_oci_user_as_docker_does(monkeypatch: pytest.MonkeyPatch) -> None:
    import grp
    import pwd

    entry = pwd.struct_passwd(("user", "x", 1000, 1000, "", "/home/user", "/bin/sh"))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: entry if name == "user" else _missing())
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: entry if uid == 1000 else _missing())
    monkeypatch.setattr(grp, "getgrnam", lambda name: grp.struct_group(("video", "x", 44, [])))
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid, 27])
    assert guest_init._account("user") == (1000, 1000, "/home/user", [1000, 27])
    assert guest_init._account("1000:video") == (1000, 44, "/home/user", [44, 27])
    # A numeric uid with no account still runs, as Docker runs it, with that gid and /.
    assert guest_init._account("4242") == (4242, 4242, "/", [4242])
    with pytest.raises(KeyError):
        guest_init._account("nobody-here")


def _missing() -> None:
    raise KeyError("missing")


def test_the_init_gives_the_command_dockers_environment() -> None:
    env = guest_init._environment(
        ["PATH=/opt/bin", "A=image", "EMPTY="], {"A": "request"}, "orbit-host", "/home/user"
    )
    assert env == {
        "PATH": "/opt/bin",
        "A": "request",
        "EMPTY": "",
        "HOME": "/home/user",
        "HOSTNAME": "orbit-host",
    }
    defaults = guest_init._environment([], {}, "h", "/root")
    assert defaults["PATH"] == guest_init.DEFAULT_PATH
    assert defaults["HOME"] == "/root"


def test_a_run_can_name_firecracker() -> None:
    from orbit.core.config import RunConfig
    from orbit.run.providers import RETAINING_PROVIDERS, ProviderRegistry, provider_named

    config = RunConfig.model_validate({"sandbox": {"providers": ["firecracker", "qemu"]}})
    chosen = ProviderRegistry(config).get("firecracker")
    assert isinstance(chosen, FirecrackerProvider)
    assert provider_named("firecracker").name == "firecracker"
    assert "firecracker" in RETAINING_PROVIDERS


def test_guestd_runs_isolated_from_the_images_variables() -> None:
    assert guest_init.GUESTD == ("/opt/orbit-python/bin/python3", "-I", "/opt/orbit/guestd/main.py")
