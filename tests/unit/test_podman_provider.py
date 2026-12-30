"""The rootless Podman leaf's own rules: what it needs of the machine, its configuration of
Podman, its handles and records, and the volume layers it keeps."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from orbit.core.capability import Arch, GpuHold, GpuModel
from orbit.core.config import PodmanProviderConfig, RunConfig
from orbit.core.errors import ProviderCapabilityError, ProviderCapacityError, ProviderStartError
from orbit.core.sandbox import ResourceAllocation
from orbit.core.taskspec import ContainerFeature, NetworkMode, Resources
from orbit.run.image_recipes import Recipe
from orbit.run.providers import ProviderRegistry, provider_named
from orbit.run.providers.cluster import worker
from orbit.run.providers.docker import gpu_sharing
from orbit.run.providers.podman import PodmanProvider, provider
from orbit.run.providers.podman import store as podman_store

pytestmark = pytest.mark.unit


def _machine(monkeypatch, tmp_path, *, subuid="me:200000:65536\n", setuid=True, tools=True):
    """A machine whose account is ``me``, whose ID maps and tools are as given."""
    monkeypatch.setattr(podman_store, "_account", lambda: "me")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    network = set(podman_store.TOOLS + podman_store.DEVICELESS_TOOLS) if tools else set()
    for name in ("newuidmap", "newgidmap", *network):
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
    monkeypatch.setenv("ORBIT_ANTHROPIC_API_KEY", "private-api-key")
    monkeypatch.setenv("ORBIT_HF_TOKEN", "private-token")
    monkeypatch.setenv("CONTAINERS_CONF", "/etc/site/containers.conf")
    tree = tmp_path / "podman-linux-amd64"
    store = podman_store.Store(tmp_path / "store", tree / "usr/local/bin/podman", tree)
    store.configure()
    environment = store.environment()
    assert environment["CONTAINERS_CONF"] == str(store.config / "containers.conf")
    assert environment["CONTAINERS_STORAGE_CONF"] == str(store.config / "storage.conf")
    assert environment["XDG_RUNTIME_DIR"] == str(tmp_path / "store" / "xdg")
    assert environment["https_proxy"] == "http://proxy:3128"
    assert "ORBIT_ANTHROPIC_API_KEY" not in environment and "ORBIT_HF_TOKEN" not in environment
    assert environment["PATH"].split(os.pathsep)[0] == str(tree / "usr/local/bin")
    command = store.command("ps")
    assert command[:2] == ["env", "-i"]
    assert "private-api-key" not in " ".join(command) and "private-token" not in " ".join(command)
    conf = (store.config / "containers.conf").read_text()
    assert f'init_path = "{tree}/usr/local/lib/podman/catatonit"' in conf
    assert 'cgroup_manager = "cgroupfs"' in conf and "env_host = false" in conf
    assert 'lock_type = "file"' in conf
    # The CDI specs its GPU check reads are those Podman reads.
    assert tomllib.loads(conf)["engine"]["cdi_spec_dirs"] == list(podman_store.CDI_SPEC_DIRS)
    # Its own crun, never an older one of the machine's.
    runtimes = tomllib.loads(conf)["engine"]["runtimes"]
    assert runtimes["crun"] == [f"{tree}/usr/local/bin/crun"]
    storage = (store.config / "storage.conf").read_text()
    assert f'graphroot = "{tmp_path}/store/root"' in storage
    # Podman's own program names no helpers of a tree.
    plain = podman_store.Store(tmp_path / "plain", Path("/usr/bin/podman"))
    plain.configure()
    assert "helper_binaries_dir" not in (plain.config / "containers.conf").read_text()


@pytest.mark.parametrize(("owners", "user"), [("4242", "4242"), ("me", "me"), ("4242 me", "me")])
def test_podman_is_given_the_uid_where_only_it_names_the_accounts_ranges(
    monkeypatch, tmp_path, owners, user
):
    # The static build finds an account only in /etc/passwd, which an SSSD account is not in.
    tables = {table: tmp_path / Path(table).name for table in ("/etc/subuid", "/etc/subgid")}
    for table in tables.values():
        table.write_text("".join(f"{owner}:200000:65536\n" for owner in owners.split()))
    monkeypatch.setattr(worker, "Path", lambda path: tables.get(path, Path(path)))
    monkeypatch.setattr(podman_store.os, "getuid", lambda: 4242)
    monkeypatch.setattr(podman_store, "_account", lambda: "me")
    environment = podman_store.Store(tmp_path / "store", Path("/bin/podman")).environment()
    assert (environment["USER"], environment["LOGNAME"]) == (user, "me")


def test_podman_is_given_a_runroot_within_its_limit_however_long_the_stores_path(
    monkeypatch, tmp_path
):
    """Podman 4 refuses a runroot longer than 50 characters: it is given the store's own
    ``run`` by a short link, whatever the store's path."""
    long = "/" + "a-worker-folder-of-a-long-name/" * 8 + "podman"
    with monkeypatch.context() as machine:
        machine.setattr(worker, "RUNROOT_LINKS", "/tmp")
        assert len(worker.runroot_link(long)) <= 50
    store = podman_store.Store(
        tmp_path / ("a-worker-folder-of-a-long-name-" * 4) / "podman", Path("/usr/bin/podman")
    )
    store.configure()
    link = worker.runroot_link(str(store.path))
    assert f'runroot = "{link}"' in (store.config / "storage.conf").read_text()
    options = store.options()
    assert options[options.index("--runroot") + 1] == link
    assert Path(link).resolve() == store.path / "run"
    assert stat.S_IMODE((store.path / "run").stat().st_mode) == 0o700


def test_the_podman_used_is_the_configured_then_the_one_on_path_then_orbits(monkeypatch, tmp_path):
    monkeypatch.setattr(podman_store.static_podman, "build", lambda root, arch: tmp_path / "static")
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


@pytest.mark.parametrize(("machine", "arch"), [("x86_64", "amd64"), ("aarch64", "arm64")])
def test_worker_pulls_the_engines_native_build_and_checks_its_label(
    monkeypatch, tmp_path, machine, arch
):
    pulled = []
    monkeypatch.setattr(worker.platform, "machine", lambda: machine)
    monkeypatch.setattr(worker.subprocess, "run", lambda argv, **kw: pulled.append(argv))
    monkeypatch.setattr(worker, "output", lambda *args: "unexpected")
    with pytest.raises(RuntimeError, match="on GHCR is build unexpected"):
        worker.runtime(["podman"], tmp_path, "0.1.0", "abcdef123456")
    image = f"ghcr.io/agentslastexam/orbit-gvisor:0.1.0-abcdef123456-{arch}"
    assert pulled == [["podman", "pull", "-q", image]]
    assert not (tmp_path / f"gvisor-0.1.0.abcdef123456-{machine}").exists()


@pytest.mark.asyncio
async def test_worker_reports_podmans_error_before_a_long_traceback(monkeypatch, tmp_path):
    async def failed(*args):
        return (
            "",
            "pasta: cannot open network namespace: Permission denied\n"
            "Traceback (most recent call last):\n"
            + "  frame\n" * 20
            + "CalledProcessError: exit 125\n",
            1,
        )

    monkeypatch.setattr(podman_store, "_ran", failed)
    with pytest.raises(
        ProviderStartError, match=r"boot.*network namespace.*Permission denied.*125"
    ):
        await _plain(tmp_path).worker("boot")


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


@pytest.mark.parametrize(("maximum", "swap"), [("max", "0"), ("123", "0"), ("268435456", "max")])
def test_scope_requires_the_exact_limit_and_no_swap(monkeypatch, tmp_path, maximum, swap):
    monkeypatch.setattr(worker, "own_cgroup", lambda: tmp_path)
    (tmp_path / "memory.max").write_text(maximum)
    (tmp_path / "memory.swap.max").write_text(swap)
    with pytest.raises(RuntimeError, match="did not enforce"):
        worker.memory_scope(256)


async def test_a_user_scope_must_stay_within_the_job_limit(tmp_path, monkeypatch):
    async def outside(*args, **kwargs):
        return str(tmp_path / "other")

    monkeypatch.setattr(podman_store.Store, "worker", outside)
    with pytest.raises(ProviderCapabilityError, match="would leave"):
        await _plain(tmp_path).check_scope(tmp_path / "job")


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


# --- A shared file system ---------------------------------------------------------------

#: A snapshot of store ``a`` with its writable bundle and a separate verifier view.
KEPT = {
    "image": "sha256:" + "f" * 64,
    "volumes": {
        "/": {"kind": "root", "layers": ["a.aaa.-1"], "baseline": 1024},
        "/out": {"kind": "candidate", "layers": ["a.aaa.0"], "fill": True},
    },
    "written": 0,
    "prepared_identity": "sha256:" + "a" * 64,
    "episode": "e1",
    "roles": ["solver"],
    "reason": "kept",
}


def _sharing(monkeypatch, tmp_path: Path) -> tuple[list[tuple[str, ...]], PodmanProvider, ...]:
    """Two machines' leaves, with stores ``a`` and ``b``, that share ``shared``; what their
    Podman ran, each call first naming its store, the worker's writing out what it names."""
    calls: list[tuple[str, ...]] = []

    async def worker_mode(self, mode, *args, cwd=None, timeout=600):
        calls.append((self.path.name, mode, *args))
        if mode == "write-out":
            Path(args[1]).write_text("image")
            for layer in args[2:]:
                Path(worker.layer_archive(args[1], layer)).write_text(layer)
        return ""

    async def run(self, *args, timeout=300):
        calls.append((self.path.name, *args))
        return ""

    async def configured(self):
        return self.store

    monkeypatch.setattr(podman_store.Store, "worker", worker_mode)
    monkeypatch.setattr(podman_store.Store, "run", run)
    monkeypatch.setattr(PodmanProvider, "_configured", configured)
    monkeypatch.setattr(
        PodmanProvider, "store", property(lambda self: _plain(Path(self.config.store_dir)))
    )
    shared = str(tmp_path / "shared")
    leaves = (
        PodmanProvider(PodmanProviderConfig(store_dir=str(tmp_path / name), shared_fs_dir=shared))
        for name in "ab"
    )
    return calls, *leaves


def test_the_shared_directory_is_expanded_and_none_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("PLACE", str(tmp_path))
    assert podman_store.shared_path(PodmanProviderConfig()) is None
    named = PodmanProviderConfig(shared_fs_dir="$PLACE/shared")
    assert podman_store.shared_path(named) == tmp_path / "shared"


@pytest.mark.asyncio
async def test_a_snapshot_written_out_is_loaded_on_another_machine_and_destroyed_from_it(
    monkeypatch, tmp_path
):
    calls, here, there = _sharing(monkeypatch, tmp_path)
    (tmp_path / "a" / "snapshots").mkdir(parents=True)
    (tmp_path / "a" / "snapshots" / "aaa.json").write_text(json.dumps(KEPT))
    await here.write_out("aaa", KEPT)
    shared = tmp_path / "shared" / "snapshots"
    assert sorted(path.name for path in shared.iterdir()) == [
        "aaa.a.aaa.-1.tar",
        "aaa.a.aaa.0.tar",
        "aaa.json",
        "aaa.tar",
    ]
    assert json.loads((shared / "aaa.json").read_text()) == KEPT
    assert json.loads((tmp_path / "a" / "snapshots" / "aaa.json").read_text())["written_out"]
    # Each machine lists it once, the shared file system's.
    for leaf in (here, there):
        assert [item["handle"] for item in await leaf.list_retained()] == ["podman:snapshot:aaa"]
    calls.clear()
    loaded = await there._saved("podman:snapshot:aaa")
    assert loaded["volumes"] == KEPT["volumes"]
    assert calls == [
        (
            "b",
            "import",
            str(shared / "aaa.tar"),
            "f" * 64,
            "localhost/orbit-snapshot:aaa",
            "a.aaa.-1",
            str(shared / "aaa.a.aaa.-1.tar"),
            "a.aaa.0",
            str(shared / "aaa.a.aaa.0.tar"),
        )
    ]
    # Loaded once: its store holds it now.
    await there._saved("podman:snapshot:aaa")
    assert len(calls) == 1
    await there.destroy_retained("podman:snapshot:aaa")
    assert ("b", "rmi", "localhost/orbit-snapshot:aaa") in calls
    assert list(shared.iterdir()) == []
    assert not (tmp_path / "b" / "snapshots" / "aaa.json").exists()
    # The machine that wrote it out drops its copy when it next collects.
    await here._collect()
    assert ("a", "rmi", "localhost/orbit-snapshot:aaa") in calls
    assert not (tmp_path / "a" / "snapshots" / "aaa.json").exists()
    for leaf in (here, there):
        assert await leaf.list_retained() == []
        with pytest.raises(ProviderCapabilityError, match="holds no snapshot"):
            await leaf._saved("podman:snapshot:aaa")


@pytest.mark.asyncio
async def test_a_snapshot_that_cannot_be_written_out_stays_saved_here_saying_so(
    monkeypatch, tmp_path
):
    _, here, _ = _sharing(monkeypatch, tmp_path)

    async def failing(self, mode, *args, cwd=None, timeout=600):
        Path(worker.layer_archive(args[1], "a.aaa.0") + ".part").write_text("")
        raise ProviderStartError("podman's write-out failed: No space left on device")

    monkeypatch.setattr(podman_store.Store, "worker", failing)
    local = tmp_path / "a" / "snapshots" / "aaa.json"
    local.parent.mkdir(parents=True)
    local.write_text(json.dumps(KEPT))
    folder = tmp_path / "shared" / "snapshots"
    folder.mkdir(parents=True)
    previous = folder / "aaa.a.aaa.0.tar"
    previous.write_text("keep")
    with pytest.raises(
        ProviderStartError,
        match=r"saved podman:snapshot:aaa on this machine, but could not write it out to "
        r".*No space left on device",
    ):
        await here.write_out("aaa", KEPT)
    assert list(folder.iterdir()) == [previous] and previous.read_text() == "keep"
    assert json.loads(local.read_text()) == KEPT
    assert [item["handle"] for item in await here.list_retained()] == ["podman:snapshot:aaa"]


@pytest.mark.asyncio
async def test_a_failed_local_build_leaves_no_secret_in_the_store(monkeypatch, tmp_path):
    _, here, _ = _sharing(monkeypatch, tmp_path)
    monkeypatch.setenv("ORBIT_BUILD_SECRETS", "hf_token")
    monkeypatch.setenv("ORBIT_HF_TOKEN", "private-token")
    task = tmp_path / "task"
    task.mkdir()
    (task / "Dockerfile").write_text("FROM scratch")

    async def fail(self, mode, *, cwd, timeout):
        assert mode == "frame" and "ORBIT_HF_TOKEN" not in self.environment()
        spec = (cwd / "recipe.json").read_text()
        assert "private-token" not in spec and json.loads(spec)["build_secrets"] == ["hf_token"]
        assert not (cwd / "context/build-secrets").exists()
        assert (cwd / "build-secrets/hf_token").read_text() == "private-token"
        raise ProviderStartError("failed to run worker")

    monkeypatch.setattr(provider, "stage_container_framework", lambda *_: tmp_path)
    monkeypatch.setattr(podman_store.Store, "worker", fail)
    recipe = Recipe(key="k", source="solver-local", context=task, build_secrets=("hf_token",))
    with pytest.raises(ProviderStartError, match="failed to run worker"):
        await here._frame(recipe)
    assert not list(tmp_path.rglob("build-secrets"))


@pytest.mark.asyncio
async def test_every_machine_of_the_setting_uses_the_image_the_shared_directory_records(
    monkeypatch, tmp_path
):
    calls, here, there = _sharing(monkeypatch, tmp_path)
    older, framed_image = "sha256:" + "c" * 64, "sha256:" + "d" * 64
    held = {"a": set(), "b": {older}}
    framed: list[str] = []

    async def prepared(self):
        return Path("/runsc")

    async def holds(self, image):
        return image in held[self.store.path.name]

    async def frame(self, recipe):
        framed.append(self.store.path.name)
        return {"image": framed_image}

    monkeypatch.setattr(PodmanProvider, "_prepared", prepared)
    monkeypatch.setattr(PodmanProvider, "_holds", holds)
    monkeypatch.setattr(PodmanProvider, "_frame", frame)
    first = Recipe(key="sha256:" + "1" * 64, source="external-ref", reference="r")
    # One prepared before the setting is written out as it is, then loaded elsewhere.
    (tmp_path / "b" / "images").mkdir(parents=True)
    (tmp_path / "b" / "images" / f"{'1' * 64}.json").write_text(
        json.dumps({"image": older, "user": "user"})
    )
    kept, reused = await there.prepare_recipe(first)
    assert kept.prepared_identity == older and reused
    archive = str(tmp_path / "shared" / "images" / f"{'1' * 64}.tar")
    assert len(calls) == 1 and calls[0][:3] == ("b", "write-out", "c" * 64)
    assert Path(calls[0][3]).name == Path(archive).name and Path(archive).is_file()
    loaded, reused = await here.prepare_recipe(first)
    assert loaded.prepared_identity == older and reused
    assert calls[1:] == [("a", "import", archive, "c" * 64, "localhost/orbit-image:cccccccccccc")]
    # One no machine prepared is prepared once, and loaded by the other.
    second = Recipe(key="sha256:" + "2" * 64, source="external-ref", reference="r")
    calls.clear()
    # An interrupted writer published the archive but never linked its marker.
    orphan = Path(archive).with_name(f"{'2' * 64}.tar")
    orphan.write_text("incomplete")
    made, reused = await here.prepare_recipe(second)
    assert orphan.read_text() == "image"
    assert made.prepared_identity == framed_image and not reused and framed == ["a"]
    loaded, reused = await there.prepare_recipe(second)
    assert loaded.prepared_identity == framed_image and reused and framed == ["a"]
    assert [call[:2] for call in calls] == [("a", "write-out"), ("b", "import")]


def test_a_store_unpacks_only_the_layers_it_lacks_each_whole_under_its_name(tmp_path):
    # Podman's ``unshare`` runs what follows it; this one runs it as it is.
    program = tmp_path / "podman"
    program.write_text('#!/bin/sh\nshift\nexec "$@"\n')
    program.chmod(0o755)
    source = tmp_path / "source" / "data"
    source.mkdir(parents=True)
    (source / "file").write_text("layer")
    subprocess.run(
        ["tar", "-cf", str(tmp_path / "new.tar"), "-C", str(source.parent), "."], check=True
    )
    store = tmp_path / "store"
    (store / worker.LAYERS / "held").mkdir(parents=True)
    worker.load_layers(
        [str(program)],
        str(store),
        {"held": str(tmp_path / "absent.tar"), "new": str(tmp_path / "new.tar")},
    )
    assert sorted(os.listdir(store / worker.LAYERS)) == ["held", "new"]
    assert (store / worker.LAYERS / "new" / "data" / "file").read_text() == "layer"


def test_a_machines_store_imports_an_image_with_the_tag_and_the_layers_given(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "podman", lambda directory: ["podman"])
    monkeypatch.setattr(worker, "load", lambda *args: calls.append(("load", *args)))
    monkeypatch.setattr(worker, "load_layers", lambda *args: calls.append(("layers", *args)))
    archive = "/shared/snapshots/s.tar"
    tag = "localhost/orbit-snapshot:s"
    monkeypatch.setattr(
        sys,
        "argv",
        ["worker.py", "import", "/store", archive, "a" * 64, tag, "L", "/shared/snapshots/s.L.tar"],
    )
    worker.main()
    assert calls == [
        ("load", ["podman"], archive, "a" * 64, tag),
        ("layers", ["podman"], "/store", {"L": "/shared/snapshots/s.L.tar"}),
    ]


# --- GPUs ----------------------------------------------------------------------------------

G0, G1, G2 = (f"GPU-{digit * 8}-0000-0000-0000-000000000000" for digit in "123")
#: Three H100s as the machine's nvidia-smi reports them: memory.total, reserved, then free.
HOST = gpu_sharing.parse_host_gpus(
    f"0, {G0}, NVIDIA H100 80GB HBM3, 00000000:04:00.0, 570.195.03, 81559, 470, 52665\n"
    f"1, {G1}, NVIDIA H100 80GB HBM3, 00000000:23:00.0, 570.195.03, 81559, 470, 30000\n"
    f"2, {G2}, NVIDIA H100 80GB HBM3, 00000000:43:00.0, 570.195.03, 81559, 470, 70000\n"
)


def _gpu_leaf(monkeypatch, tmp_path: Path, **config: object) -> PodmanProvider:
    """A leaf whose store is at ``tmp_path`` on a machine with :data:`HOST`'s GPUs."""

    async def host_gpus(self, *, healthy_only=False):
        return HOST

    async def busy():
        return frozenset()

    monkeypatch.setattr(gpu_sharing, "busy_gpus", busy)
    monkeypatch.setattr(PodmanProvider, "_host_gpus", host_gpus)
    monkeypatch.setattr(PodmanProvider, "store", property(lambda self: _plain(tmp_path)))
    return PodmanProvider(PodmanProviderConfig(store_dir=str(tmp_path), **config))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_its_profiles_offer_the_gpus_it_may_lease_shared_under_a_limit(monkeypatch, tmp_path):
    profiles = await _gpu_leaf(monkeypatch, tmp_path, gpus=(1,), share_gpus=True).profiles()
    # The most a shared Sandbox is admitted with on an empty one: less what the driver
    # reserves and the margin.
    model = GpuModel(name="NVIDIA H100 80GB HBM3", memory_mb=81559 - 470 - 4096)
    assert {(profile.gpus, profile.gpu_models, profile.gpu_hold) for profile in profiles} == {
        (True, (model,), GpuHold.LIMIT)
    }
    with pytest.raises(ValueError, match="unique"):
        PodmanProviderConfig(gpus=(1, 1))


@pytest.mark.asyncio
async def test_a_lease_takes_what_the_stores_records_leave_and_is_recorded(monkeypatch, tmp_path):
    """Whole, a GPU no Sandbox of the store holds; shared, the one with the most headroom:
    free memory less what each sharing Sandbox reserved and its Sentry does not use yet."""
    leaf = _gpu_leaf(monkeypatch, tmp_path, share_gpus=True)
    folder = tmp_path / "sandboxes"
    folder.mkdir()
    held = {
        "a": {"gpus": [G2], "gpu_memory_mb": None, "pid": 300},
        "b": {"gpus": [G0], "gpu_memory_mb": 30000, "pid": 301},
    }
    for identity, record in held.items():
        (folder / f"{identity}.json").write_text(
            json.dumps({"id": identity, "name": f"orbit-{identity}", **record})
        )

    async def compute_apps():
        # b's Sentry uses 10000 of its 30000; another account's process is no Sandbox's.
        return [(301, 10000, G0), (999, 5000, G0)]

    monkeypatch.setattr(gpu_sharing, "compute_apps", compute_apps)
    candidates = (G0, G1, G2)
    record: dict[str, object] = {"id": "c", "name": "orbit-c"}
    whole = await leaf._lease(record, Resources(gpus=1), candidates)
    assert [device.id for device in whole] == [G1]
    assert json.loads((folder / "c.json").read_text())["gpus"] == [G1]
    # G0: 52665 free less the 20000 b has still to take; G1 is held whole now; G2 too.
    shared = Resources(gpus=1, gpu_memory_mb=28569)
    assert [
        device.id
        for device in await leaf._lease({"id": "d", "name": "orbit-d"}, shared, candidates)
    ] == [G0]
    record = json.loads((folder / "d.json").read_text())
    assert (record["gpus"], record["gpu_memory_mb"]) == ([G0], 28569)
    with pytest.raises(ProviderCapacityError, match="no Orbit Sandbox holds"):
        await leaf._lease({"id": "e", "name": "orbit-e"}, Resources(gpus=1), candidates)
    # Destroying a Sandbox ends its lease: its record goes.
    (folder / "a.json").unlink()
    taken = await leaf._lease({"id": "e", "name": "orbit-e"}, Resources(gpus=1), candidates)
    assert [device.id for device in taken] == [G2]


@pytest.mark.asyncio
async def test_sandboxes_leasing_at_once_from_two_processes_take_different_gpus(
    monkeypatch, tmp_path
):
    """Each holds the store's GPU lock from reading the records until its own is written."""
    first, second = _gpu_leaf(monkeypatch, tmp_path), _gpu_leaf(monkeypatch, tmp_path)
    reading = asyncio.Event()
    host = PodmanProvider._host_gpus

    async def slow(self, *, healthy_only=False):
        reading.set()
        await asyncio.sleep(0.3)
        return await host(self, healthy_only=healthy_only)

    monkeypatch.setattr(PodmanProvider, "_host_gpus", slow)
    leases = await asyncio.gather(
        first._lease({"id": "a", "name": "orbit-a"}, Resources(gpus=2), (G0, G1, G2)),
        second._lease({"id": "b", "name": "orbit-b"}, Resources(gpus=1), (G0, G1, G2)),
    )
    taken = [device.id for lease in leases for device in lease]
    assert sorted(taken) == [G0, G1, G2]


@pytest.mark.asyncio
async def test_a_gpu_it_cannot_attach_is_refused_saying_what_to_change(monkeypatch, tmp_path):
    leaf = _gpu_leaf(monkeypatch, tmp_path, gpus=(0, 1))
    named = {f"nvidia.com/gpu={G0}", "nvidia.com/gpu=0", "nvidia.com/gpu=all"}
    monkeypatch.setattr(provider, "cdi_devices", lambda: named)
    listed: list[tuple[str, ...]] = []

    async def run(*argv, timeout=None):
        listed.append(argv)
        return 0, "565.57.01 570.195.03\n", ""

    monkeypatch.setattr(provider, "run", run)
    with pytest.raises(ProviderCapabilityError, match=f"names {G1}: .*nvidia-ctk cdi generate"):
        await leaf._attachable(tmp_path / "runtime")
    # The GPUs it may not lease need none.
    leaf.config.gpus = (0,)
    await leaf._attachable(tmp_path / "runtime")
    assert listed == [(str(tmp_path / "runtime" / "runsc"), "nvproxy", "list-supported-drivers")]
    await leaf._attachable(tmp_path / "runtime")  # checked once
    assert len(listed) == 1

    async def older(*argv, timeout=None):
        return 0, "535.183.01\n", ""

    monkeypatch.setattr(provider, "run", older)
    leaf = _gpu_leaf(monkeypatch, tmp_path, gpus=(0,))
    with pytest.raises(
        ProviderCapabilityError, match=r"does not support NVIDIA driver 570\.195\.03"
    ):
        await leaf._attachable(tmp_path / "runtime")


def test_cdi_devices_are_read_from_every_spec_by_kind_and_name(tmp_path):
    (tmp_path / "nvidia.yaml").write_text(
        "cdiVersion: 0.5.0\nkind: nvidia.com/gpu\ndevices:\n"
        f"- name: '0'\n  containerEdits: {{}}\n- name: {G0}\n  containerEdits: {{}}\n"
    )
    (tmp_path / "other.json").write_text(
        json.dumps({"kind": "vendor.com/fpga", "devices": [{"name": "a"}]})
    )
    (tmp_path / "broken.yaml").write_text("kind: [")
    (tmp_path / "notes.txt").write_text("kind: x.com/y\ndevices: [{name: z}]")
    assert podman_store.cdi_devices((str(tmp_path), str(tmp_path / "absent"))) == {
        "nvidia.com/gpu=0",
        f"nvidia.com/gpu={G0}",
        "vendor.com/fpga=a",
    }


def test_a_container_is_given_its_gpus_by_uuid_through_nvproxy():
    assert worker.attaching([G0, G1]) == [
        "--runtime-flag=nvproxy",
        "-e",
        "NVIDIA_VISIBLE_DEVICES=void",
        "--device",
        f"nvidia.com/gpu={G0}",
        "--device",
        f"nvidia.com/gpu={G1}",
    ]


class _Guest:
    """A Sandbox's guestd, whose nvidia-smi shows ``shown``."""

    def __init__(self, shown: str) -> None:
        self.shown = shown
        self.ran: list[list[str]] = []

    async def exec(self, argv, **_options):
        self.ran.append(argv)
        return (0, self.shown, "", False) if argv[0] == "nvidia-smi" else (0, "", "", False)


@pytest.mark.asyncio
async def test_a_sandbox_must_show_exactly_the_gpus_it_leased():
    """After the driver's libraries are registered; each is recorded as the machine reported
    it, since nvproxy shows no PCI address."""
    guest = _Guest(f"{G1}\n")
    allocation = await provider._gpu_allocation(
        guest,  # type: ignore[arg-type]
        (HOST[1],),
        8192,
        "user",
    )
    assert guest.ran[0] == ["ldconfig"]
    assert "cuLaunchKernel" in guest.ran[-1][-2] and guest.ran[-1][-1] == "1"
    assert allocation.observed_devices == (HOST[1],)
    assert (allocation.hold, allocation.memory_mb) == (GpuHold.LIMIT, 8192)
    whole = await provider._gpu_allocation(guest, (HOST[1],), None, "user")  # type: ignore[arg-type]
    assert (whole.hold, whole.memory_mb, whole.lease_keys) == (GpuHold.WHOLE, None, (G1,))
    with pytest.raises(ProviderStartError, match=f"leased the GPUs {G0}, {G1} and shows {G1}"):
        await provider._gpu_allocation(guest, (HOST[0], HOST[1]), None, "user")  # type: ignore[arg-type]


def test_a_deviceless_machine_needs_no_fuse_device(monkeypatch, tmp_path):
    """An unprivileged Pod's container has neither /dev/fuse nor /dev/net/tun."""
    _machine(monkeypatch, tmp_path)
    monkeypatch.setattr(podman_store.os, "access", lambda path, mode: path != "/dev/fuse")
    with pytest.raises(ProviderCapabilityError, match="needs /dev/fuse"):
        podman_store.check_machine(tmp_path / "store")
    (tmp_path / "bin/tc").unlink()
    podman_store.check_machine(tmp_path / "store", deviceless=True)


def test_only_deviceless_networks_need_passt_on_path(monkeypatch, tmp_path):
    _machine(monkeypatch, tmp_path)
    (tmp_path / "bin/passt").unlink()
    podman_store.check_machine(tmp_path / "store")
    with pytest.raises(ProviderCapabilityError, match="needs passt"):
        podman_store.check_machine(tmp_path / "store", deviceless=True)


def _booted(monkeypatch, spec: dict[str, object]) -> tuple[list[str], list[tuple[str, ...]]]:
    """What ``worker.boot`` gives Podman to create a Sandbox of ``spec``, and what it did to
    the Sandbox's network, in order."""
    seen: dict[str, list[str]] = {}
    did: list[tuple[str, ...]] = []

    def run_container(command, flags, stored, name, disk, node):
        seen["flags"] = flags
        did.append(("start", name))
        return [], [flag for flag in flags if flag.startswith("--runtime-flag=")], 0

    monkeypatch.setattr(worker, "podman", lambda directory: ["podman"])
    monkeypatch.setattr(worker, "run_container", run_container)
    monkeypatch.setattr(worker, "network", lambda command, name, sealed: did.append(("tc", name)))
    monkeypatch.setattr(
        worker, "in_namespace", lambda command, mode, *args: did.append((mode, *args)) or ""
    )
    monkeypatch.setattr(
        worker, "open_link", lambda command, directory, name: did.append(("open", name))
    )
    monkeypatch.setattr(worker, "output", lambda *argv: "4242")
    given = dict(
        name="orbit-abc",
        disk_id="abc",
        runsc="/store/gvisor/runsc",
        ptq="/store/gvisor/ptq",
        environment=[],
        shm_mb=64,
        runtime_args=[],
        memory_mb=512,
        disk=dict(disk_mb=4096),
    )
    scope = Path("/sys/fs/cgroup/test.scope")
    monkeypatch.setattr(worker, "memory_scope", lambda mb: scope)
    checked = []
    monkeypatch.setattr(worker, "within", lambda pid, group: checked.append((pid, group)))
    worker.boot("/store", {**given, **spec})
    assert checked == [(4242, scope)]
    assert "--cgroups=no-conmon" in seen["flags"]
    assert f"--runtime-flag=enclosing-cgroup={scope}" in seen["flags"]
    return seen["flags"], did


def test_a_sandbox_is_on_pastas_network_which_is_sealed_outside_gvisor(monkeypatch):
    flags, did = _booted(monkeypatch, dict(sealed=True))
    assert "--network=pasta:--no-map-gw" in flags
    assert "--runtime-flag=overlay2=all:dir=/store/q/abc/mnt/store" in flags
    assert did == [("start", "orbit-abc"), ("tc", "orbit-abc")]


@pytest.mark.parametrize("sealed", [True, False])
def test_a_deviceless_sandbox_is_on_a_link_of_the_stores_own(monkeypatch, sealed):
    """No tap for pasta, and never the machine's network: a namespace the store lays before
    the Sandbox starts, whose link is down until it is opened; the resolver is the one passt
    forwards, with none of the machine's domains to search. gVisor's overlay holds the disk
    to its size, as no ptq does."""
    flags, did = _booted(monkeypatch, dict(sealed=sealed, deviceless=True))
    assert "--network=ns:/store/n/orbit-abc/sandbox" in flags
    assert {f"--dns={worker.LINK_RESOLVER}", "--dns-search=."} <= set(flags)
    assert not any(
        flag.startswith(("--network=pasta", "--network=host", "--network=none")) for flag in flags
    )
    assert not any(flag.startswith("--runtime-flag=network=") for flag in flags)
    assert "--runtime-flag=overlay2=all:dir=/store/q/abc/mnt/store,size=4096m" in flags
    laid = [("link", "/store", "orbit-abc"), ("start", "orbit-abc")]
    assert did == (laid if sealed else [*laid, ("open", "orbit-abc")])


def _frame(target: str, *, protocol: int = 6, port: int = 443, kind: bytes = b"\x08\x00") -> bytes:
    """An Ethernet frame of IPv4 to ``target``'s ``port``."""
    import ipaddress

    ip = bytes([0x45, 0, 0, 40, 0, 0, 0, 0, 64, protocol, 0, 0, 10, 0, 2, 100])
    ip += ipaddress.IPv4Address(target).packed
    return bytes(12) + kind + ip + (40000).to_bytes(2, "big") + port.to_bytes(2, "big") + bytes(16)


def test_the_bridge_carries_a_sandboxes_frames_to_public_addresses_alone():
    """passt connects, from the machine, to wherever a frame is addressed: the bridge passes
    it none for the machine's own networks, a cluster's Services or a metadata service."""
    import ipaddress

    resolver = ipaddress.IPv4Address(worker.LINK_RESOLVER).packed
    verdicts: dict[bytes, bool] = {}

    def passes(*args, **kwargs) -> bool:
        return worker.admitted(_frame(*args, **kwargs), resolver, verdicts)

    for public in ("1.1.1.1", "151.101.0.223", "8.8.8.8"):
        assert passes(public) and passes(public, protocol=17, port=53) and passes(public, port=80)
    for inside in (
        "169.254.169.254",  # a cloud's metadata service
        "127.0.0.1",
        "10.0.2.2",  # the link's gateway, which passt would answer for
        "10.100.0.1",  # a cluster's Services
        "172.20.0.1",
        "192.168.1.1",
        "100.64.0.10",  # shared address space, a cluster's Pods
        "224.0.0.1",
        "255.255.255.255",
        "0.0.0.0",
    ):
        assert not passes(inside), inside
        assert not passes(inside), inside  # nor from what it remembers
    # The resolver's address takes DNS, and nothing else that passt would carry there.
    assert passes(worker.LINK_RESOLVER, protocol=17, port=53)
    assert passes(worker.LINK_RESOLVER, protocol=6, port=53)
    assert not passes(worker.LINK_RESOLVER, port=443)
    assert not passes(worker.LINK_RESOLVER, protocol=1, port=53)
    later = bytearray(_frame(worker.LINK_RESOLVER, protocol=17, port=53))
    later[20:22] = (185).to_bytes(2, "big")  # a later fragment, which shows no port
    assert not worker.admitted(bytes(later), resolver, verdicts)
    assert worker.admitted(_frame("10.0.2.2", kind=b"\x08\x06"), resolver, verdicts)  # ARP
    assert not worker.admitted(_frame("1.1.1.1", kind=b"\x86\xdd"), resolver, verdicts)  # IPv6
    assert not worker.admitted(bytes(20), resolver, verdicts)


def _mode(monkeypatch, capsys, tmp_path, *argv: str) -> tuple[list[tuple[str, ...]], str]:
    """What the worker's mode ``argv`` did to a Sandbox's network in the store ``tmp_path``,
    and what it printed."""
    did: list[tuple[str, ...]] = []
    monkeypatch.setattr(worker, "podman", lambda directory: ["podman"])
    monkeypatch.setattr(worker, "network", lambda command, name, sealed: did.append(("tc", name)))
    monkeypatch.setattr(worker, "sealed", lambda command, name: did.append(("tc?", name)) or True)
    monkeypatch.setattr(worker, "open_link", lambda command, *args: did.append(("open", *args)))
    monkeypatch.setattr(
        worker, "close_link", lambda command, *args, **kwargs: did.append(("close", *args))
    )
    monkeypatch.setattr(
        worker, "link_sealed", lambda command, *args: did.append(("link?", *args)) or False
    )
    monkeypatch.setattr(sys, "argv", ["worker.py", argv[0], str(tmp_path), *argv[1:]])
    worker.main()
    return did, capsys.readouterr().out.strip()


def test_the_worker_opens_and_seals_a_sandbox_by_its_link_where_it_has_one(
    monkeypatch, capsys, tmp_path
):
    store = str(tmp_path)
    (tmp_path / worker.LINKS / "orbit-abc").mkdir(parents=True)
    for order, did in (("open", "open"), ("block", "close")):
        assert _mode(monkeypatch, capsys, tmp_path, "network", "orbit-abc", order) == (
            [(did, store, "orbit-abc")],
            "",
        )
    assert _mode(monkeypatch, capsys, tmp_path, "network", "orbit-abc", "state") == (
        [("link?", store, "orbit-abc")],
        "false",
    )
    # One on pasta's network, in the same store, is sealed with tc as before.
    assert _mode(monkeypatch, capsys, tmp_path, "network", "orbit-def", "block") == (
        [("tc", "orbit-def")],
        "",
    )
    assert _mode(monkeypatch, capsys, tmp_path, "network", "orbit-def", "state") == (
        [("tc?", "orbit-def")],
        "true",
    )


def test_removing_a_sandbox_ends_what_carried_its_link(monkeypatch, tmp_path):
    did: list[tuple[str, ...]] = []
    monkeypatch.setattr(worker, "remove_container", lambda command, name, **_: did.append(("rm",)))
    monkeypatch.setattr(
        worker,
        "close_link",
        lambda command, directory, name, gone=False: did.append(("close", name, str(gone))),
    )
    monkeypatch.setattr(worker, "in_namespace", lambda command, mode, *args: did.append((mode,)))
    (tmp_path / worker.LINKS / "orbit-abc").mkdir(parents=True)
    worker.remove(["podman"], str(tmp_path), "orbit-abc", "abc")
    assert did == [("rm",), ("close", "orbit-abc", "True"), ("unlink",), ("unlay",)]
    did.clear()
    worker.remove(["podman"], str(tmp_path), "orbit-def", "def")  # on pasta's network
    assert did == [("rm",), ("unlay",)]


def test_a_process_is_ended_by_its_number_only_while_it_is_that_program(tmp_path):
    own = str(os.getpid())
    assert worker._runs(own, b"python") or worker._runs(own, b"pytest")
    assert not worker._runs(own, b"passt")
    assert not worker._runs("", b"passt") and not worker._runs("4194304", b"passt")


@pytest.mark.asyncio
async def test_default_lease_skips_compute_processes_and_idle_reservations(monkeypatch, tmp_path):
    leaf = _gpu_leaf(monkeypatch, tmp_path)
    assert all(profile.gpu_hold is GpuHold.WHOLE for profile in await leaf.profiles())

    async def busy():
        return frozenset({G2})

    monkeypatch.setattr(gpu_sharing, "busy_gpus", busy)
    resources = Resources(gpus=1, gpu_memory_mb=8192)
    for index, expected in enumerate((G0, G1)):
        record = {"id": str(index), "name": "occupied"}
        await leaf._lease(record, resources, (G0, G1, G2))
        assert record["gpus"] == [expected] and record["gpu_memory_mb"] is None
    with pytest.raises(ProviderCapacityError, match="active compute process"):
        await leaf._lease({"id": "3", "name": "waiting"}, resources, (G0, G1, G2))
    assert not (tmp_path / "sandboxes" / "3.json").exists()
