"""The GCE images a Task's Sandboxes boot: a base image per disk, framework and adaptation,
and images built in a VM of it, each named by what it is made from and made once."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from orbit.core.config import GceProviderConfig
from orbit.core.errors import ConfigError, ProviderCapabilityError, ProviderStartError
from orbit.core.sandbox import ExecResult, ImageRef, PreparedTaskImage, SandboxRequest
from orbit.core.taskspec import ImageKind, NetworkMode, OperatingSystem, Resources
from orbit.run.framework import MATERIALIZER_IMAGE, QEMU_WINDOWS_PLATFORM, WindowsVmPlatform
from orbit.run.providers.gce import images
from orbit.run.providers.gce.api import MANAGED_LABEL, GceError
from orbit.run.providers.gce.images import (
    GUEST_OS_FEATURES,
    IMAGE_LABEL,
    WINDOWS_PLATFORM,
    GceImages,
    TaskBuild,
    build_gpus,
    builder_resources,
    linux_adaptation,
    pack_command,
)
from orbit.run.providers.gce.machines import GPUS

pytestmark = pytest.mark.unit

LINUX = OperatingSystem.LINUX
WINDOWS = OperatingSystem.WINDOWS
PROJECT = "orbit-evals"
BUCKET = "orbit-staging"
DIGEST = "sha256:" + "1" * 64
BASE = f"ghcr.io/acme/vm-base@{DIGEST}"
GIB = 1 << 30
T4, L4, H100 = (next(gpu for gpu in GPUS if gpu.model == name) for name in (
    "Tesla T4", "NVIDIA L4", "NVIDIA H100 80GB HBM3"
))  # fmt: skip


class FakeApi:
    """GCE's images: each answered as the script says, else as made."""

    project = PROJECT

    def __init__(self) -> None:
        self.images: dict[str, dict[str, Any]] = {}
        self.inserted: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        #: Statuses an image shows, in turn, to a Host that asks for it.
        self.shown: dict[str, list[dict[str, Any] | None]] = {}
        self.insert_error: GceError | None = None

    async def get_image(self, name: str) -> dict[str, Any] | None:
        if self.shown.get(name):
            return self.shown[name].pop(0)
        return self.images.get(name)

    async def delete_image(self, name: str) -> None:
        self.deleted.append(name)
        self.images.pop(name, None)

    async def insert_image(self, name: str, **body: Any) -> None:
        self.inserted.append({"name": name, **body})
        if self.insert_error is not None:
            raise self.insert_error
        self.images[name] = _image(body["description"], body["labels"])


def _image(description: str, labels: dict[str, str], status: str = "READY") -> dict[str, Any]:
    return {
        "status": status,
        "description": description,
        "labels": labels,
        "id": "4242",
        "diskSizeGb": "7",
    }


class FakeSandbox:
    """A build VM that records what it is asked and answers as a Linux or Windows guest."""

    def __init__(self, api: FakeApi, request: SandboxRequest, answers: dict[str, ExecResult]):
        self.api = api
        self.request = request
        self.answers = answers
        self.agent_home = "/home/user"
        self.calls: list[tuple[str, Any]] = []
        self.destroyed = 0

    async def exec(self, argv: list[str], **kwargs: Any) -> ExecResult:
        self.calls.append(("exec", list(argv)))
        for word, answer in self.answers.items():
            if any(word in part for part in argv):
                return answer
        return ExecResult(exit_code=0)

    async def upload_dir(self, source: str, target: str) -> None:
        self.calls.append(
            ("upload", (sorted(path.name for path in Path(source).iterdir()), target))
        )

    async def reboot(self) -> None:
        self.calls.append(("reboot", None))

    async def save_image(self, name: str, *, labels: dict[str, str], description: str) -> dict:
        self.calls.append(("save", (name, labels)))
        self.api.images[name] = _image(description, labels)
        return self.api.images[name]

    async def destroy(self) -> None:
        self.destroyed += 1


class FakeProvider:
    def __init__(self, bucket: str | None = BUCKET) -> None:
        self.api = FakeApi()
        self.config = GceProviderConfig(
            project=PROJECT, zones=("us-central1-a",), image_staging_bucket=bucket
        )
        self.requests: list[SandboxRequest] = []
        self.sandboxes: list[FakeSandbox] = []
        self.answers: dict[str, ExecResult] = {}
        self.images = GceImages(self)  # type: ignore[arg-type]

    async def create_builder(self, request: SandboxRequest) -> FakeSandbox:
        self.requests.append(request)
        sandbox = FakeSandbox(self.api, request, self.answers)
        self.sandboxes.append(sandbox)
        return sandbox


@pytest.fixture
def host(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """What the Host runs to make an image, recorded: programs, the VM builder, the disks."""
    seen = SimpleNamespace(
        commands=[], customized=[], framed=[], resolved=[], disk_size=int(6.46 * GIB),
        builder="sha256:" + "b" * 64, cache=tmp_path / "cache", work=[],
    )  # fmt: skip

    async def run(*argv: str, timeout: float, env: Any = None) -> tuple[int, str, str]:
        seen.commands.append(list(argv))
        if argv[:2] == ("qemu-img", "convert"):
            seen.work.append(Path(argv[-1]).parent)
            with open(argv[-1], "wb") as raw:
                raw.truncate(seen.disk_size)
        elif argv[:2] == ("qemu-img", "resize"):
            os.truncate(argv[-2], int(argv[-1]))
        elif argv[0] == "tar":
            Path(argv[argv.index("-cf") + 1]).write_bytes(b"packed")
        elif argv[0] == "gcloud":
            assert env is not None and env["CLOUDSDK_PYTHON_SITEPACKAGES"] == "1"
        return 0, "", ""

    async def run_vm_builder(
        *command: str, options: Any = (), builder: str = MATERIALIZER_IMAGE, timeout: float
    ) -> tuple[int, str, str]:
        program, *arguments = command
        seen.customized.append([*options, "--entrypoint", program, builder, *arguments])
        return 0, "", ""

    async def framed(
        image: PreparedTaskImage,
        *,
        operating_system: OperatingSystem,
        user: str,
        windows_platform: WindowsVmPlatform,
    ) -> tuple[PreparedTaskImage, bool]:
        seen.framed.append((image.runtime_ref, operating_system, user, windows_platform))
        layer = tmp_path / "vm-builds" / "framed.qcow2"
        layer.parent.mkdir(exist_ok=True)
        layer.write_bytes(b"framed")
        return image.model_copy(update={"runtime_ref": str(layer)}), False

    async def resolve(image: ImageRef) -> PreparedTaskImage:
        seen.resolved.append(image.reference)
        digest = image.reference.rpartition("@")[2]
        return PreparedTaskImage(
            kind=ImageKind.VM,
            source="external-ref",
            input_identity=digest,
            runtime_ref=str(tmp_path / "disk.qcow2"),
            prepared_identity=digest,
            resolved_reference=image.reference,
        )

    async def builder() -> str:
        return seen.builder

    async def mounts(disk: Path, *, writable: bool = False) -> list[str]:
        return []

    def gga() -> Path:
        files = tmp_path / "gga"
        files.mkdir(exist_ok=True)
        for name in ("gga.inf", "gga.cat", "gga.sys"):
            (files / name).write_text(name)
        return files

    monkeypatch.setattr(images, "run", run)
    monkeypatch.setattr(images, "run_vm_builder", run_vm_builder)
    monkeypatch.setattr(images, "framed_disk", framed)
    monkeypatch.setattr(images, "resolve_vm_image", resolve)
    monkeypatch.setattr(images, "vm_builder_identity", builder)
    monkeypatch.setattr(images, "chain_mounts", mounts)
    monkeypatch.setattr(images, "_gga_files", gga)
    monkeypatch.setattr(images, "_POLL_SEC", 0)
    monkeypatch.setattr(images, "cache_root", lambda: seen.cache)
    return seen


def _ran(host: SimpleNamespace, *prefix: str) -> list[list[str]]:
    return [command for command in host.commands if command[: len(prefix)] == list(prefix)]


async def _base(
    provider: FakeProvider, os: OperatingSystem = LINUX, user: str = "user", base: str = BASE
) -> tuple[PreparedTaskImage, bool]:
    return await provider.images.base_image(
        ImageRef(kind=ImageKind.VM, reference=base), operating_system=os, user=user
    )


# --- the base image ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_linux_disk_is_framed_adapted_flattened_and_imported_once(
    host: SimpleNamespace,
) -> None:
    provider = FakeProvider()
    image, reused = await _base(provider)
    assert not reused
    name = image.runtime_ref.rsplit("/", 1)[1]
    assert image.runtime_ref == f"projects/{PROJECT}/global/images/{name}"
    assert name == "orbit-base-" + image.prepared_identity.removeprefix("sha256:")[:40]
    # The disk the Task named, by the identity it resolves to; GCE gives no digest.
    assert (image.source, image.input_identity, image.resolved_reference) == (
        "external-ref", DIGEST, BASE
    )  # fmt: skip
    # Framed for its account as for QEMU: Linux has one platform.
    ((_, framed_os, user, _),) = host.framed
    assert (framed_os, user) == (LINUX, "user")

    # The adaptation goes into an overlay that names the framed disk relatively, written by
    # the VM builder offline and without network.
    (create,) = _ran(host, "qemu-img", "create")
    (work,) = host.work
    overlay = Path(create[-1])
    assert overlay == work / "adapted.qcow2"
    assert not Path(create[create.index("-b") + 1]).is_absolute()
    (customize,) = host.customized
    assert customize[:2] == ["--device=/dev/kvm", "--network=none"]
    assert customize[customize.index("--entrypoint") + 1] == "virt-customize"
    assert customize[-len(linux_adaptation(overlay.resolve())) :] == linux_adaptation(
        overlay.resolve()
    )

    # Flattened to a raw disk of whole GiB, packed as GCE imports one, uploaded, imported.
    (convert,) = _ran(host, "qemu-img", "convert")
    assert convert == ["qemu-img", "convert", "-O", "raw", str(overlay), str(work / "disk.raw")]
    (resize,) = _ran(host, "qemu-img", "resize")
    assert resize[-1] == str(7 * GIB)
    (pack,) = _ran(host, "tar")
    assert pack[:3] == ["tar", "--format=oldgnu", "--sparse"] and pack[-1] == "disk.raw"
    (upload,) = _ran(host, "gcloud", "storage", "cp")
    staged = upload[-1].removeprefix("gs://")
    assert staged.startswith(f"{BUCKET}/{name}-") and staged.endswith(".tar.gz")
    (inserted,) = provider.api.inserted
    assert inserted["name"] == name
    assert inserted["raw_disk_url"] == f"https://storage.googleapis.com/{staged}"
    assert inserted["guest_os_features"] == GUEST_OS_FEATURES == ("UEFI_COMPATIBLE", "GVNIC")
    assert inserted["labels"] == {MANAGED_LABEL: "true", IMAGE_LABEL: "base"}
    assert images._described_key(inserted) == image.prepared_identity
    # Nothing of it stays: the staging object, the raw disk, the archive.
    assert _ran(host, "gcloud", "storage", "rm") == [
        ["gcloud", "storage", "rm", "--quiet", f"gs://{staged}"]
    ]
    assert not work.exists()

    # Ready in GCE, it is used as it is, without the disk.
    host.resolved.clear()
    again, reused = await _base(provider)
    assert reused and again == image
    assert len(provider.api.inserted) == 1 and host.resolved == []


@pytest.mark.asyncio
async def test_the_base_is_one_per_disk_account_system_framework_and_adaptation(
    host: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = FakeProvider()
    names = {(await _base(provider))[0].prepared_identity}
    names.add((await _base(provider, user="agent"))[0].prepared_identity)
    names.add(
        (await _base(provider, base=f"ghcr.io/acme/vm-base@sha256:{'2' * 64}"))[0].prepared_identity
    )
    host.builder = "sha256:" + "c" * 64
    names.add((await _base(provider))[0].prepared_identity)
    monkeypatch.setattr(images, "_RESOLVED", "[Resolve]\nDNS=9.9.9.9\n")
    names.add((await _base(provider))[0].prepared_identity)
    monkeypatch.setattr(images, "framework_identity", lambda **_: "sha256:" + "f" * 64)
    names.add((await _base(provider))[0].prepared_identity)
    assert len(names) == len(provider.api.inserted) == 6


def test_the_linux_adaptation_takes_dhcp_public_resolvers_and_the_bochs_display() -> None:
    arguments = linux_adaptation(Path("/cache/adapted.qcow2"))
    assert arguments[:4] == ["--format", "qcow2", "--add", "/cache/adapted.qcow2"]
    assert "--no-network" in arguments
    written = dict(
        arguments[index + 1].split(":", 1)
        for index, word in enumerate(arguments)
        if word == "--write"
    )
    network = written["/etc/systemd/network/20-wired.network"]
    assert "[Match]\nName=en*\n" in network and "[Network]\nDHCP=ipv4\n" in network
    resolved = written["/etc/systemd/resolved.conf.d/orbit-gce.conf"]
    assert "DNS=8.8.8.8 1.1.1.1\n" in resolved and "Domains=~.\n" in resolved
    unit = written["/etc/systemd/system/orbit-gce-display.service"]
    assert "Before=display-manager.service" in unit
    assert "ExecStart=/bin/sh /opt/orbit/gce-display.sh" in unit
    script = written["/opt/orbit/gce-display.sh"]
    assert "0x1ae0" in script and "0xa002" in script and "modprobe bochs" in script
    assert 'echo "1ae0 a002" > /sys/bus/pci/drivers/bochs-drm/new_id' in script
    assert arguments[-2:] == [
        "--link",
        "/etc/systemd/system/orbit-gce-display.service:"
        "/etc/systemd/system/multi-user.target.wants/orbit-gce-display.service",
    ]


def test_a_raw_disk_is_packed_as_gce_imports_one() -> None:
    raw, archive = Path("/cache/work/disk.raw"), Path("/cache/work/disk.tar.gz")
    assert pack_command(raw, archive, pigz=True) == [
        "tar", "--format=oldgnu", "--sparse", "--use-compress-program=pigz",
        "-cf", "/cache/work/disk.tar.gz", "-C", "/cache/work", "disk.raw",
    ]  # fmt: skip
    assert "--use-compress-program=gzip" in pack_command(raw, archive, pigz=False)


@pytest.mark.asyncio
async def test_a_disk_of_whole_gib_is_not_resized(host: SimpleNamespace) -> None:
    host.disk_size = 64 * GIB
    await _base(FakeProvider())
    assert _ran(host, "qemu-img", "resize") == []


@pytest.mark.asyncio
async def test_an_image_another_host_names_first_is_waited_for(host: SimpleNamespace) -> None:
    provider = FakeProvider()
    image, _ = await _base(provider)
    name = image.runtime_ref.rsplit("/", 1)[1]
    made = provider.api.images.pop(name)
    provider.api.insert_error = GceError(409, ["alreadyExists"], "exists")
    # Absent when this Host looks, then the other Host's, pending, then ready.
    provider.api.shown[name] = [None, {**made, "status": "PENDING"}, made]
    again, reused = await _base(provider)
    assert again == image and not reused
    assert len(provider.api.inserted) == 2
    assert len(_ran(host, "gcloud", "storage", "rm")) == 2  # its own upload is removed

    provider.api.shown[name] = [None, None]
    with pytest.raises(ProviderStartError, match="did not finish it"):
        await _base(provider)


@pytest.mark.asyncio
async def test_a_pending_image_is_waited_for_and_a_failed_one_made_again(
    host: SimpleNamespace,
) -> None:
    provider = FakeProvider()
    image, _ = await _base(provider)
    name = image.runtime_ref.rsplit("/", 1)[1]
    ready = provider.api.images.pop(name)
    provider.api.shown[name] = [{**ready, "status": "PENDING"}, ready]
    assert (await _base(provider))[1]
    provider.api.images[name] = {**ready, "status": "FAILED"}
    assert not (await _base(provider))[1]
    assert provider.api.deleted == [name] and len(provider.api.inserted) == 2


@pytest.mark.asyncio
async def test_an_import_needs_the_staging_bucket(host: SimpleNamespace) -> None:
    with pytest.raises(ConfigError, match="image_staging_bucket"):
        await _base(FakeProvider(bucket=None))


@pytest.mark.asyncio
async def test_a_windows_base_boots_once_to_install_gces_display_driver(
    host: SimpleNamespace,
) -> None:
    provider = FakeProvider()
    image, _ = await _base(provider, WINDOWS)
    name = image.runtime_ref.rsplit("/", 1)[1]
    imported = name.replace("orbit-base-", "orbit-import-")
    # Framed so that IAP reaches guestd and the grant of elevation is the instance's.
    ((_, _, _, platform),) = host.framed
    assert platform == WINDOWS_PLATFORM != QEMU_WINDOWS_PLATFORM
    assert (platform.guestd_clients, platform.sudo_grant.value) == (
        "35.235.240.0/20", "gce-metadata"
    )  # fmt: skip
    # Imported as is, with no Linux adaptation, then booted to install GGA.
    assert host.customized == []
    (inserted,) = provider.api.inserted
    assert inserted["name"] == imported and inserted["labels"][IMAGE_LABEL] == "import"
    (request,) = provider.requests
    assert request.prepared_image.runtime_ref == f"projects/{PROJECT}/global/images/{imported}"
    assert (request.os, request.user, request.sudo) == (WINDOWS, "user", True)
    assert request.network.mode is NetworkMode.OPEN and request.resources.gpus == 0
    (sandbox,) = provider.sandboxes
    upload, install, save = sandbox.calls
    assert upload == ("upload", (["gga.cat", "gga.inf", "gga.sys"], r"C:\ProgramData\Orbit\gga"))
    assert install[1][0] == "powershell.exe"
    assert r"pnputil.exe /add-driver 'C:\ProgramData\Orbit\gga\gga.inf' /install" in install[1][-1]
    assert save == ("save", (name, {MANAGED_LABEL: "true", IMAGE_LABEL: "base"}))
    assert images._described_key(provider.api.images[name]) == image.prepared_identity
    assert provider.api.deleted == [imported] and sandbox.destroyed == 1

    # An import a run left behind is booted again rather than imported again.
    provider.api.images.pop(name)
    provider.api.images[imported] = _image(inserted["description"], inserted["labels"])
    await _base(provider, WINDOWS)
    assert len(provider.api.inserted) == 1 and len(provider.requests) == 2


@pytest.mark.asyncio
async def test_a_failed_display_driver_install_saves_nothing(host: SimpleNamespace) -> None:
    provider = FakeProvider()
    provider.answers["pnputil"] = ExecResult(exit_code=1, stderr="pnputil exited 5")
    with pytest.raises(ProviderStartError, match="GGA"):
        await _base(provider, WINDOWS)
    (sandbox,) = provider.sandboxes
    assert [call for call, _ in sandbox.calls] == ["upload", "exec"]
    assert sandbox.destroyed == 1
    assert [name.split("-")[1] for name in provider.api.images] == ["import"]


# --- images built in a VM of the base --------------------------------------------------


def _build(log: list[str], *, fail: bool = False) -> TaskBuild:
    async def run(sandbox: Any) -> None:
        log.append(sandbox.request.prepared_image.runtime_ref)
        if fail:
            raise ProviderStartError("build.sh failed")

    return TaskBuild(
        contract="orbit-linux-bash/v1",
        context_identity="sha256:" + "c" * 64,
        image_source_identity="sha256:" + "d" * 64,
        storage_mb=20480,
        run=run,
    )


@pytest.mark.asyncio
async def test_a_task_image_is_the_disk_of_a_build_vm_of_its_base(host: SimpleNamespace) -> None:
    provider = FakeProvider()
    base, _ = await _base(provider)
    log: list[str] = []
    image, reused = await provider.images.task_image(
        base, _build(log), operating_system=LINUX, user="user", gpus=()
    )
    assert not reused and log == [base.runtime_ref]
    name = image.runtime_ref.rsplit("/", 1)[1]
    assert name == "orbit-task-" + image.prepared_identity.removeprefix("sha256:")[:40]
    assert (image.source, image.image_source_identity) == ("solver-local", "sha256:" + "d" * 64)
    assert image.base_materials == (DIGEST, base.prepared_identity)
    assert image.builder_identity is not None
    (request,) = provider.requests
    assert request.resources == Resources(cpus=2, memory_mb=4096, storage_mb=20480)
    (sandbox,) = provider.sandboxes
    assert sandbox.calls == [("save", (name, {MANAGED_LABEL: "true", IMAGE_LABEL: "task"}))]
    assert sandbox.destroyed == 1
    assert await provider.images.check(image) == image

    again, reused = await provider.images.task_image(
        base, _build(log), operating_system=LINUX, user="user", gpus=()
    )
    assert reused and again == image and len(provider.requests) == 1
    # A GPU build is another image, with the driver's identity in its builder.
    provider.answers["uname"] = ExecResult(exit_code=0, stdout="6.8.0-151-generic\n")
    provider.answers["nvidia-smi"] = ExecResult(exit_code=0, stdout="Tesla T4, 595.91.07\n")
    flavoured, _ = await provider.images.task_image(
        base, _build(log), operating_system=LINUX, user="user", gpus=(T4,)
    )
    assert flavoured.prepared_identity != image.prepared_identity
    assert flavoured.builder_identity != image.builder_identity


@pytest.mark.asyncio
async def test_a_failed_build_saves_nothing(host: SimpleNamespace) -> None:
    provider = FakeProvider()
    base, _ = await _base(provider)
    with pytest.raises(ProviderStartError, match=r"build\.sh failed"):
        await provider.images.task_image(
            base, _build([], fail=True), operating_system=LINUX, user="user", gpus=()
        )
    (sandbox,) = provider.sandboxes
    assert sandbox.calls == [] and sandbox.destroyed == 1
    assert [name.split("-")[1] for name in provider.api.images] == ["base"]


@pytest.mark.asyncio
async def test_a_linux_gpu_build_installs_ubuntus_pinned_driver_and_reboots_first(
    host: SimpleNamespace,
) -> None:
    provider = FakeProvider()
    provider.answers["uname"] = ExecResult(exit_code=0, stdout="6.8.0-151-generic\n")
    provider.answers["nvidia-smi"] = ExecResult(exit_code=0, stdout="Tesla T4, 595.91.07\n")
    base, _ = await _base(provider)
    log: list[str] = []
    image, _ = await provider.images.task_image(
        base, _build(log), operating_system=LINUX, user="user", gpus=(T4,)
    )
    (request,) = provider.requests
    assert (request.resources.gpus, request.resources.gpu_types) == (1, ("Tesla T4",))
    # The Task's storage, which leaves the driver room beyond the image's 7 GB disk.
    assert request.resources.storage_mb == 20480
    (sandbox,) = provider.sandboxes
    kinds = [call for call, _ in sandbox.calls]
    assert kinds == ["exec", "exec", "reboot", "exec", "save"] and log
    install = sandbox.calls[1][1]
    assert install[:2] == ["sh", "-c"] and install[-3:] == [
        "6.8.0-151-generic", "6.8.0-151.151", "595.91.07-0ubuntu0.24.04.1"
    ]  # fmt: skip
    script = install[2]
    assert 'ln -s "/usr/lib/modules/$kernel/vmlinuz" "/boot/vmlinuz-$kernel"' in script
    for package in (
        '"linux-modules-nvidia-595-server-$kernel=$modules"',
        '"nvidia-utils-595-server=$userspace"',
        '"libnvidia-compute-595-server=$userspace"',
        '"libnvidia-gl-595-server=$userspace"',
    ):
        assert package in script
    assert script.index("ln -s") < script.index("apt-get install") < script.index("depmod -a")
    assert sandbox.calls[3][1][0] == "nvidia-smi"
    assert image.runtime_ref.rsplit("/", 1)[1].startswith("orbit-task-")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "error", "message"),
    [
        ({"uname": "6.8.0-160-generic\n"}, ProviderCapabilityError, "6.8.0-160-generic"),
        ({"nvidia-smi": "Tesla T4, 580.65.06\n"}, ProviderStartError, "595.91.07"),
    ],
)
async def test_a_linux_gpu_driver_that_does_not_fit_or_show_fails_clearly(
    host: SimpleNamespace, answers: dict[str, str], error: type[Exception], message: str
) -> None:
    provider = FakeProvider()
    provider.answers.update(
        {
            "uname": ExecResult(exit_code=0, stdout="6.8.0-151-generic\n"),
            "nvidia-smi": ExecResult(exit_code=0, stdout="Tesla T4, 595.91.07\n"),
        }
    )
    provider.answers.update(
        {word: ExecResult(exit_code=0, stdout=out) for word, out in answers.items()}
    )
    base, _ = await _base(provider)
    with pytest.raises(error, match=message):
        await provider.images.gpu_image(
            base, operating_system=LINUX, user="user", gpus=(T4,), storage_mb=None
        )
    # Room for the driver beyond the image's disk, which a Task's storage did not give.
    assert provider.requests[-1].resources.storage_mb == 7 * 1024 + 4096
    (sandbox,) = provider.sandboxes
    assert "save" not in [call for call, _ in sandbox.calls] and sandbox.destroyed == 1


@pytest.mark.asyncio
async def test_a_windows_gpu_image_gets_the_pinned_grid_driver_without_a_reboot(
    host: SimpleNamespace,
) -> None:
    provider = FakeProvider()
    base, _ = await _base(provider, WINDOWS)
    image, reused = await provider.images.gpu_image(
        base, operating_system=WINDOWS, user="user", gpus=(L4,), storage_mb=None
    )
    assert not reused
    name = image.runtime_ref.rsplit("/", 1)[1]
    assert name == "orbit-gpu-" + image.prepared_identity.removeprefix("sha256:")[:40]
    # Used directly: still the disk the Task named, as an external reference.
    assert (image.source, image.resolved_reference) == ("external-ref", BASE)
    request = provider.requests[-1]
    assert (request.resources.gpus, request.resources.gpu_types) == (1, ("NVIDIA L4",))
    assert request.resources.storage_mb is None  # Windows' disk has room
    sandbox = provider.sandboxes[-1]
    (install,) = [argv for call, argv in sandbox.calls if call == "exec"]
    script = install[-1]
    assert images.GRID_URL in script and images.GRID_SHA256 in script
    assert "'-s','-noreboot','-clean'" in script and "nvidia-smi.exe" in script
    assert "reboot" not in [call for call, _ in sandbox.calls]
    assert sandbox.calls[-1] == ("save", (name, {MANAGED_LABEL: "true", IMAGE_LABEL: "gpu"}))


def test_a_build_vm_gets_the_fewest_gpus_of_the_model_gce_offers_first() -> None:
    assert builder_resources(None, ()) == Resources(cpus=2, memory_mb=4096)
    assert builder_resources(4096, (T4,)).gpus == builder_resources(4096, (L4,)).gpus == 1
    assert builder_resources(None, (H100,)).gpus == 8
    assert build_gpus(Resources(), LINUX) == ()
    # Built on whichever a zone has room for, in the Task's order, as the Sandbox is.
    either = builder_resources(None, build_gpus(Resources(gpus=1, gpu_types=("L4", "T4")), LINUX))
    assert (either.gpus, either.gpu_types) == (1, ("NVIDIA L4", "Tesla T4"))
    assert build_gpus(Resources(gpus=1), WINDOWS)[0] == T4
    # H100 has no machine of one GPU, so an image that may be built on another is.
    assert builder_resources(None, (H100, T4)).gpus == 1


# --- prepared images ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_prepared_image_is_checked_against_gce(host: SimpleNamespace) -> None:
    provider = FakeProvider()
    base, _ = await _base(provider)
    assert await provider.images.prepared(base) == base
    other = base.model_copy(update={"prepared_identity": "sha256:" + "e" * 64})
    with pytest.raises(ProviderStartError, match="was made from"):
        await provider.images.check(other)
    provider.api.images.clear()
    with pytest.raises(ProviderStartError, match="is missing"):
        await provider.images.check(base)
    local = base.model_copy(update={"runtime_ref": "/cache/vm-builds/disk.qcow2"})
    with pytest.raises(ProviderCapabilityError, match="images it prepared"):
        await provider.images.check(local)


@pytest.mark.asyncio
async def test_a_reference_is_prepared_through_its_task_for_its_system_and_account(
    host: SimpleNamespace,
) -> None:
    provider = FakeProvider()
    reference = ImageRef(kind=ImageKind.VM, reference=BASE)
    with pytest.raises(ProviderCapabilityError, match="through its Task"):
        await provider.images.prepared(reference)
    assert not provider.api.inserted
    with pytest.raises(ProviderCapabilityError, match="Linux and Windows VM images"):
        await provider.images.base_image(
            ImageRef(kind=ImageKind.CONTAINER, reference=BASE),
            operating_system=LINUX,
            user="user",
        )


def test_a_local_disk_is_named_by_its_path_again() -> None:
    pinned = "file:///images/a%20disk.qcow2"
    assert images._path(pinned) == "/images/a disk.qcow2"
    assert images._path(BASE) == BASE
