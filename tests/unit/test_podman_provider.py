"""The rootless Podman leaf's own rules: what it needs of the machine, its configuration of
Podman, its handles and records, and the volume layers it keeps."""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

import pytest

from orbit.core.capability import Arch
from orbit.core.config import PodmanProviderConfig, RunConfig
from orbit.core.errors import ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import ResourceAllocation
from orbit.core.taskspec import ContainerFeature, NetworkMode
from orbit.run.providers import ProviderRegistry, provider_named
from orbit.run.providers.podman import PodmanProvider, provider
from orbit.run.providers.podman import store as podman_store

pytestmark = pytest.mark.unit


def _machine(monkeypatch, tmp_path, *, subuid="me:200000:65536\n", setuid=True, tools=True):
    """A machine whose account is ``me``, whose ID maps and tools are as given."""
    monkeypatch.setattr(podman_store, "_account", lambda: "me")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("newuidmap", "newgidmap", *(podman_store.TOOLS if tools else ())):
        (bin_dir / name).write_text("")
    monkeypatch.setattr(podman_store, "_path", lambda: str(bin_dir))
    monkeypatch.setattr(podman_store, "_privileged", lambda program: setuid and bool(program))
    tables = {"/etc/subuid": subuid, "/etc/subgid": subuid}
    real = podman_store._subordinate
    monkeypatch.setattr(
        podman_store,
        "_subordinate",
        lambda table, account: real(_written(tmp_path, table.name, tables[str(table)]), account),
    )
    monkeypatch.setattr(podman_store.os, "access", lambda path, mode: True)
    monkeypatch.setattr(podman_store, "filesystem", lambda path: "ext4")
    monkeypatch.setattr(podman_store.storage, "check_block_map", lambda path, setting: None)


def _written(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


def test_a_machine_that_can_map_an_images_accounts_passes(monkeypatch, tmp_path):
    _machine(monkeypatch, tmp_path)
    podman_store.check_machine(tmp_path / "store")


@pytest.mark.parametrize(
    ("given", "refusal"),
    [
        (
            dict(setuid=False),
            r"newuidmap and newgidmap are not installed.*`sudo apt-get install uidmap`",
        ),
        (dict(subuid=""), r"me has no range of 65536 subordinate IDs in /etc/subuid"),
        (dict(subuid="me:200000:1000\n"), "no range of 65536"),
        (dict(subuid="other:200000:65536\n"), "no range of 65536"),
        (dict(tools=False), "tc, ip, nsenter"),
    ],
)
def test_a_machine_that_cannot_is_refused_saying_what_to_change(
    monkeypatch, tmp_path, given, refusal
):
    _machine(monkeypatch, tmp_path, **given)
    with pytest.raises(ProviderCapabilityError, match=refusal):
        podman_store.check_machine(tmp_path / "store")


def test_a_range_given_to_the_accounts_id_or_in_pieces_counts(monkeypatch, tmp_path):
    table = _written(tmp_path, "subuid", f"{os.getuid()}:100000:32768\nme:300000:32768\n")
    monkeypatch.setattr(podman_store, "_account", lambda: "me")
    assert podman_store._subordinate(table, "me") == 65536


@pytest.mark.parametrize("kind", ["nfs4", "fuse.sshfs", "lustre", "cifs"])
def test_a_store_on_a_network_filesystem_is_refused(monkeypatch, tmp_path, kind):
    _machine(monkeypatch, tmp_path)
    monkeypatch.setattr(podman_store, "filesystem", lambda path: kind)
    with pytest.raises(ProviderCapabilityError, match=f"on {kind}, a network filesystem"):
        podman_store.check_machine(tmp_path / "store")


def test_the_filesystem_is_the_deepest_mount_that_holds_the_path(monkeypatch, tmp_path):
    table = "\n".join(
        [
            "22 1 8:1 / / rw - ext4 /dev/sda1 rw",
            f"30 22 0:40 / {tmp_path} rw - nfs4 server:/home rw",
            "31 22 0:41 / /tmp rw - tmpfs tmpfs rw",
        ]
    )
    monkeypatch.setattr(podman_store.Path, "read_text", lambda self: table)
    assert podman_store.filesystem(tmp_path / "store") == "nfs4"
    assert podman_store.filesystem(Path("/var/lib")) == "ext4"


def test_every_podman_command_gets_orbits_configuration_and_none_of_the_machines(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("https_proxy", "http://proxy:3128")
    monkeypatch.setenv("ORBIT_ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("CONTAINERS_CONF", "/etc/site/containers.conf")
    tree = tmp_path / "podman-linux-amd64"
    store = podman_store.Store(tmp_path / "store", tree / "usr/local/bin/podman", tree)
    store.configure()
    environment = store.environment()
    assert environment["CONTAINERS_CONF"] == str(store.config / "containers.conf")
    assert environment["CONTAINERS_STORAGE_CONF"] == str(store.config / "storage.conf")
    assert environment["XDG_RUNTIME_DIR"] == str(tmp_path / "store" / "xdg")
    assert environment["https_proxy"] == "http://proxy:3128"
    assert "ORBIT_ANTHROPIC_API_KEY" not in environment
    assert environment["PATH"].split(os.pathsep)[0] == str(tree / "usr/local/bin")
    command = store.command("ps")
    assert command[:2] == ["env", "-i"] and "secret" not in " ".join(command)
    conf = (store.config / "containers.conf").read_text()
    assert f'init_path = "{tree}/usr/local/lib/podman/catatonit"' in conf
    assert 'cgroup_manager = "cgroupfs"' in conf and "env_host = false" in conf
    assert 'lock_type = "file"' in conf
    # Its own crun, never an older one of the machine's.
    runtimes = tomllib.loads(conf)["engine"]["runtimes"]
    assert runtimes["crun"] == [f"{tree}/usr/local/bin/crun"]
    storage = (store.config / "storage.conf").read_text()
    assert f'graphroot = "{tmp_path}/store/root"' in storage
    # Podman's own program names no helpers of a tree.
    plain = podman_store.Store(tmp_path / "plain", Path("/usr/bin/podman"))
    plain.configure()
    assert "helper_binaries_dir" not in (plain.config / "containers.conf").read_text()


def test_the_podman_used_is_the_configured_then_the_one_on_path_then_orbits(monkeypatch, tmp_path):
    monkeypatch.setattr(podman_store, "_static", lambda arch: tmp_path / "static")
    config = PodmanProviderConfig(store_dir=str(tmp_path / "s"), podman="/opt/podman")
    assert podman_store.store(config, Arch.X86_64).program == Path("/opt/podman")
    monkeypatch.setattr(podman_store.shutil, "which", lambda name: "/usr/bin/podman")
    config = PodmanProviderConfig(store_dir=str(tmp_path / "s"))
    assert podman_store.store(config, Arch.X86_64).program == Path("/usr/bin/podman")
    monkeypatch.setattr(podman_store.shutil, "which", lambda name: None)
    found = podman_store.store(config, Arch.X86_64)
    assert found.program == tmp_path / "static/usr/local/bin/podman"
    assert found.tree == tmp_path / "static" and found.path == tmp_path / "s"


def test_the_store_is_named_through_no_symbolic_link(tmp_path):
    """runsc refuses to mount a Sandbox's disk by a path through one, as a linked home is."""
    (tmp_path / "disk").mkdir()
    (tmp_path / "home").symlink_to(tmp_path / "disk")
    config = PodmanProviderConfig(store_dir=str(tmp_path / "home" / "store"))
    assert podman_store.store_path(config) == tmp_path.resolve() / "disk" / "store"


def test_handles_name_only_the_stores_own_containers_and_snapshots():
    assert provider._named("podman:orbit-0a1b2c") == "orbit-0a1b2c"
    for wrong in ("docker:orbit-1", "podman:other", "podman:orbit-../x", "podman:snapshot:1"):
        with pytest.raises(ProviderCapabilityError):
            provider._named(wrong)
    assert provider._snapshot_id("podman:snapshot:0a1b") == "0a1b"
    with pytest.raises(ProviderCapabilityError):
        provider._snapshot_id("podman:snapshot:../x")


def test_the_registry_and_retained_routing_reach_the_podman_leaf(tmp_path):
    settings = RunConfig.model_validate(
        {"sandbox": {"providers": ["podman:gvisor"], "podman": {"store_dir": str(tmp_path)}}}
    )
    leaf = ProviderRegistry(settings).get("podman:gvisor")
    assert isinstance(leaf, PodmanProvider) and leaf.config.store_dir == str(tmp_path)
    named = provider_named("podman", settings.sandbox)
    assert isinstance(named, PodmanProvider) and named.config.store_dir == str(tmp_path)


@pytest.mark.asyncio
async def test_its_profiles_offer_orbits_cpus_and_the_memory_around_it(monkeypatch):
    monkeypatch.setattr(provider.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
    monkeypatch.setattr(provider, "_machine_memory_mb", lambda: 16384)
    profiles = await PodmanProvider().profiles()
    assert {profile.max_cpus for profile in profiles} == {4}
    assert {profile.max_memory_mb for profile in profiles} == {16384}
    assert all(profile.snapshot and profile.volumes and not profile.gpus for profile in profiles)
    assert {frozenset(profile.network_modes) for profile in profiles} == {frozenset(NetworkMode)}
    features = [profile.container_features for profile in profiles]
    assert all(ContainerFeature.USER_NAMESPACES in each for each in features)
    assert {ContainerFeature.RAW_SOCKETS, ContainerFeature.NESTED_CONTAINERS} <= set().union(
        *features
    )


def test_a_sandbox_goes_on_the_cpus_the_fewest_run_on(monkeypatch, tmp_path):
    monkeypatch.setattr(provider.os, "sched_getaffinity", lambda pid: {0, 1, 2, 3})
    leaf = PodmanProvider(PodmanProviderConfig(store_dir=str(tmp_path)))
    monkeypatch.setattr(PodmanProvider, "store", property(lambda self: _plain(tmp_path)))
    first = leaf._place({"id": "a"}, 2)
    second = leaf._place({"id": "b"}, 1)
    third = leaf._place({"id": "c"}, 2)
    assert first == [0, 1] and second == [2] and third == [0, 3]
    assert json.loads((tmp_path / "sandboxes" / "c.json").read_text())["cpus"] == [0, 3]
    with pytest.raises(ProviderCapabilityError, match="fewer than 5"):
        leaf._place({"id": "d"}, 5)


def _plain(path: Path) -> podman_store.Store:
    return podman_store.Store(path, Path("/usr/bin/podman"))


@pytest.mark.asyncio
async def test_a_volume_layer_goes_once_no_snapshot_keeps_it_nor_a_sandbox_reads_it(
    monkeypatch, tmp_path
):
    layers = tmp_path / "v"
    for name in ("podman.aaa.0", "podman.aaa.1", "podman.bbb.0", "podman.ccc.0.top", "x.ddd.0"):
        (layers / name).mkdir(parents=True)
    _sandbox = tmp_path / "sandboxes"
    _sandbox.mkdir()
    # A Sandbox being saved: its own layers stay as it saves them.
    (_sandbox / "ddd.json").write_text(json.dumps({"id": "ddd", "reads": ["podman.bbb.0"]}))
    (tmp_path / "snapshots").mkdir()
    (tmp_path / "snapshots" / "aaa.json").write_text(
        json.dumps({"volumes": {"/out": {"kind": "candidate", "layers": ["podman.aaa.0"]}}})
    )
    removed: list[str] = []

    async def run(self, *args, timeout=300):
        removed.extend(args[5:])
        return ""

    monkeypatch.setattr(podman_store.Store, "run", run)
    leaf = PodmanProvider(PodmanProviderConfig(store_dir=str(tmp_path)))
    monkeypatch.setattr(PodmanProvider, "store", property(lambda self: _plain(tmp_path)))
    await leaf._collect()
    assert sorted(Path(each).name for each in removed) == ["podman.aaa.1", "podman.ccc.0.top"]


def test_an_allocation_records_memory_it_does_not_hold_and_only_then():
    common = dict(cpus=1, memory_mb=512, storage_mb=1, sudo=False, network_mode="block")
    common |= dict(provider="p", leaf="p")
    held = ResourceAllocation.model_validate(common)
    assert held.memory_limited and "memory_limited" not in held.model_dump()
    shared = ResourceAllocation.model_validate(common | {"memory_limited": False})
    assert shared.model_dump()["memory_limited"] is False


@pytest.mark.asyncio
async def test_a_podman_that_fails_its_first_command_under_apparmor_runs_the_next(monkeypatch):
    ran: list[tuple[str, ...]] = []

    async def run(self, *args, timeout=300):
        ran.append(args)
        if len(ran) == 1:
            raise ProviderStartError(
                "podman unshare true failed: failed to reexec: Permission denied"
            )
        return ""

    monkeypatch.setattr(podman_store.Store, "run", run)
    await _plain(Path("/store")).hold()
    assert ran == [("unshare", "true")] * 2

    async def broken(self, *args, timeout=300):
        raise ProviderStartError("podman unshare true failed: no subordinate IDs")

    monkeypatch.setattr(podman_store.Store, "run", broken)
    with pytest.raises(ProviderStartError, match="no subordinate IDs"):
        await _plain(Path("/store")).hold()


@pytest.mark.asyncio
async def test_a_sandbox_whose_removal_fails_keeps_its_record_to_be_destroyed_later(
    monkeypatch, tmp_path
):
    record = {"id": "abc", "name": "orbit-abc"}
    (tmp_path / "sandboxes").mkdir()
    (tmp_path / "sandboxes" / "abc.json").write_text(json.dumps(record))

    async def worker(self, mode, *args, cwd=None, timeout=600):
        raise ProviderStartError("podman's remove failed: podman could not remove orbit-abc")

    monkeypatch.setattr(podman_store.Store, "worker", worker)
    leaf = PodmanProvider(PodmanProviderConfig(store_dir=str(tmp_path)))
    monkeypatch.setattr(PodmanProvider, "store", property(lambda self: _plain(tmp_path)))
    with pytest.raises(ProviderStartError, match="could not remove"):
        await leaf.remove(record)
    assert json.loads((tmp_path / "sandboxes" / "abc.json").read_text()) == record


@pytest.mark.asyncio
async def test_a_listing_skips_a_sandbox_another_process_destroys_as_it_lists(
    monkeypatch, tmp_path
):
    (tmp_path / "sandboxes").mkdir()
    for identity in ("aaa", "bbb"):
        (tmp_path / "sandboxes" / f"{identity}.json").write_text(
            json.dumps({"id": identity, "name": f"orbit-{identity}", "roles": ["solver"]})
        )

    async def configured(self):
        return _plain(tmp_path)

    async def run(self, *args, timeout=300):
        # The other process removes bbb's record as this one inspects aaa.
        (tmp_path / "sandboxes" / "bbb.json").unlink(missing_ok=True)
        return "true"

    monkeypatch.setattr(PodmanProvider, "_configured", configured)
    monkeypatch.setattr(podman_store.Store, "run", run)
    leaf = PodmanProvider(PodmanProviderConfig(store_dir=str(tmp_path)))
    monkeypatch.setattr(PodmanProvider, "store", property(lambda self: _plain(tmp_path)))
    listed = await leaf.list_retained()
    assert [item["handle"] for item in listed] == ["podman:orbit-aaa"]
