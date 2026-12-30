"""The GCE Provider against a Compute Engine and a guest that live in memory: what an
instance is asked for, where it is placed, how its egress opens and seals, how it is saved
and booted from, and what it is listed and destroyed by."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from orbit.core.capability import SandboxNeeds
from orbit.core.config import GceProviderConfig
from orbit.core.errors import (
    ConfigError,
    GuestUnreachableError,
    ProviderCapabilityError,
    ProviderCapacityError,
    ProviderStartError,
)
from orbit.core.sandbox import (
    DesktopResolution,
    PreparedTaskImage,
    ResolvedImage,
    ResourceAllocation,
    SandboxRequest,
    SandboxRole,
)
from orbit.core.taskspec import ImageKind, NetworkMode, NetworkPolicy, OperatingSystem, Resources
from orbit.run import guestd
from orbit.run.providers import runner
from orbit.run.providers.gce import provider as gce
from orbit.run.providers.gce.api import GceError
from orbit.run.providers.gce.machines import machines_for
from orbit.run.providers.gce.provider import GceProvider, GceSandbox
from orbit.run.providers.gce.setup import firewalls, missing_setup, set_up

pytestmark = pytest.mark.unit

PROJECT = "orbit-evals"
DIGEST = "sha256:" + "a" * 64
IMAGE = f"projects/{PROJECT}/global/images/orbit-task-1"


class Api:
    """A Compute Engine of one project, in memory, that records every change it is asked
    for."""

    def __init__(self) -> None:
        self.project = PROJECT
        self.changes: list[tuple[str, ...]] = []
        self.instances: dict[tuple[str, str], dict[str, Any]] = {}
        self.disks: dict[tuple[str, str], dict[str, Any]] = {}
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.images: dict[str, dict[str, Any]] = {
            "orbit-task-1": {"id": "4242", "status": "READY", "diskSizeGb": "64"}
        }
        self.accelerators: dict[str, tuple[str, ...]] = {}
        #: Zones whose next insert fails for capacity, and whether GCE made the instance
        #: first, as one it shows STAGING before the error.
        self.full: dict[str, bool] = {}
        self.refuse: GceError | None = None
        self.networks: dict[str, dict[str, Any]] = {}
        self.subnets: list[dict[str, Any]] = []
        self.firewalls: dict[str, dict[str, Any]] = {}
        self.dns: dict[str, dict[str, Any]] = {}
        self.buckets: dict[str, dict[str, Any]] = {}
        self.serial = ""
        #: How many clones GCE refuses next for the rate of clones of their source.
        self.clones_too_soon = 0
        self.read_only: set[str] = set()
        #: Whether each instance deletion waited for GCE to finish it.
        self.deletes_waited: list[bool] = []
        #: The disks attached to each instance that GCE deletes with it.
        self.goes_with: dict[tuple[str, str], list[str]] = {}
        self.attached: dict[tuple[str, str, str], str] = {}
        #: How long GCE takes to make a disk once it has the call, whatever becomes of the
        #: caller meanwhile.
        self.disk_lag = 0.0
        #: Errors the next deletions of instances and of disks raise, in turn.
        self.instance_delete_errors: list[BaseException] = []
        self.disk_delete_errors: list[BaseException] = []

    # --- instances
    async def get_project(self) -> dict[str, Any]:
        return {"name": PROJECT}

    async def insert_instance(
        self, zone: str, body: dict[str, Any], *, request_id: str, timeout_sec: float
    ) -> dict[str, Any]:
        self.changes.append(("insert_instance", zone, body["name"]))
        if self.refuse is not None:
            raise self.refuse
        name = body["name"]
        boot = body["disks"][0]
        if "initializeParams" in boot:
            self.disks[(zone, name)] = {
                "id": f"disk-{name}",
                "sizeGb": boot["initializeParams"]["diskSizeGb"],
                "labels": dict(boot["initializeParams"]["labels"]),
                "labelFingerprint": "fp",
                "sourceImageId": "4242",
                "type": "pd-balanced",
            }
        if zone in self.full:
            if self.full[zone]:
                self.instances[(zone, name)] = {"status": "STAGING", "name": name}
            raise GceError(400, ["ZONE_RESOURCE_POOL_EXHAUSTED"], "no room")
        self.instances[(zone, name)] = {
            **body,
            "zone": f"https://compute/zones/{zone}",
            "status": "RUNNING",
            "tags": {**body["tags"], "fingerprint": "t0"},
            "disks": [{"boot": True, "source": f"zones/{zone}/disks/{name}"}],
        }
        return {}

    async def get_instance(self, zone: str, name: str) -> dict[str, Any] | None:
        return self.instances.get((zone, name))

    async def delete_instance(
        self, zone: str, name: str, *, timeout_sec: float = 600, wait: bool = True
    ) -> None:
        self.changes.append(("delete_instance", zone, name))
        if self.instance_delete_errors:
            raise self.instance_delete_errors.pop(0)
        self.deletes_waited.append(wait)
        instance = self.instances.pop((zone, name), None)
        disk = self.disks.get((zone, name))
        if instance is not None and disk is not None and not disk.get("kept"):
            del self.disks[(zone, name)]
        if instance is not None:
            for attached in self.goes_with.pop((zone, name), ()):
                self.disks.pop((zone, attached), None)

    async def list_instances(self, labels: Mapping[str, str]) -> list[dict[str, Any]]:
        return [
            instance
            for instance in self.instances.values()
            if all((instance.get("labels") or {}).get(k) == v for k, v in labels.items())
        ]

    async def set_instance_labels(
        self, zone: str, name: str, labels: Mapping[str, str], *, fingerprint: str
    ) -> None:
        self.changes.append(("set_instance_labels", name, labels.get("orbit-run-retention", "")))
        self.instances[(zone, name)]["labels"] = dict(labels)

    async def set_tags(self, zone: str, name: str, tags: list[str], *, fingerprint: str) -> None:
        self.changes.append(("set_tags", *tags))
        instance = self.instances[(zone, name)]
        assert fingerprint == instance["tags"]["fingerprint"]
        instance["tags"] = {"items": list(tags), "fingerprint": fingerprint + "'"}

    async def add_access_config(self, zone: str, name: str, *, access_config: str) -> None:
        self.changes.append(("add_access_config", access_config))
        interface = self.instances[(zone, name)]["networkInterfaces"][0]
        interface["accessConfigs"] = [{"name": access_config, "type": "ONE_TO_ONE_NAT"}]

    async def delete_access_config(self, zone: str, name: str, *, access_config: str) -> None:
        self.changes.append(("delete_access_config", access_config))
        self.instances[(zone, name)]["networkInterfaces"][0]["accessConfigs"] = []

    async def attach_disk(
        self, zone: str, name: str, *, disk: str, device_name: str, read_only: bool = False
    ) -> None:
        self.changes.append(("attach_disk", disk, device_name, str(read_only)))
        self.attached[(zone, name, device_name)] = disk
        if read_only:
            self.read_only.add(device_name)

    async def set_disk_auto_delete(
        self, zone: str, name: str, *, device_name: str, auto_delete: bool
    ) -> None:
        self.changes.append(("set_disk_auto_delete", device_name, str(auto_delete)))
        if device_name in self.read_only:
            raise GceError(
                400, ["UNSUPPORTED_OPERATION"], "Only read-write disk can be set to auto-delete."
            )
        if device_name == gce.BOOT_DEVICE:
            self.disks[(zone, name)]["kept"] = not auto_delete
        elif auto_delete:
            self.goes_with.setdefault((zone, name), []).append(
                self.attached[(zone, name, device_name)]
            )

    async def serial_port_output(
        self, zone: str, name: str, *, port: int = 1, start: int = 0
    ) -> tuple[str, int]:
        return self.serial, len(self.serial)

    # --- disks, snapshots, images
    async def get_disk(self, zone: str, name: str) -> dict[str, Any] | None:
        return self.disks.get((zone, name))

    async def insert_disk(self, zone: str, name: str, **kwargs: Any) -> None:
        source = kwargs.get("disk") or kwargs.get("snapshot")
        self.changes.append(("insert_disk", zone, name, str(source)))
        if kwargs.get("disk") and self.clones_too_soon:
            self.clones_too_soon -= 1
            raise GceError(
                403,
                ["RESOURCE_OPERATION_RATE_EXCEEDED"],
                "Too frequent operations from the source resource.",
            )
        if self.disk_lag:
            loop = asyncio.get_running_loop()
            loop.call_later(self.disk_lag, self._make_disk, zone, name, kwargs)
            await asyncio.sleep(self.disk_lag * 2)
        else:
            self._make_disk(zone, name, kwargs)

    def _make_disk(self, zone: str, name: str, kwargs: dict[str, Any]) -> None:
        self.disks[(zone, name)] = {
            "id": f"disk-{name}",
            "sizeGb": str(kwargs.get("size_gb") or 64),
            "labels": dict(kwargs["labels"]),
            "labelFingerprint": "fp",
            "type": kwargs["disk_type"],
            "sourceDiskId": f"disk-{kwargs['disk']}" if kwargs.get("disk") else None,
        }

    async def delete_disk(self, zone: str, name: str, *, timeout_sec: float = 600) -> None:
        self.changes.append(("delete_disk", zone, name))
        if self.disk_delete_errors:
            raise self.disk_delete_errors.pop(0)
        self.disks.pop((zone, name), None)

    async def set_disk_labels(
        self, zone: str, name: str, labels: Mapping[str, str], *, fingerprint: str
    ) -> None:
        self.changes.append(("set_disk_labels", name))
        self.disks[(zone, name)]["labels"] = dict(labels)

    async def insert_snapshot(self, name: str, *, zone: str, disk: str, labels: Any) -> None:
        self.changes.append(("insert_snapshot", name, zone, disk))
        self.snapshots[name] = {
            "status": "READY",
            "sourceDiskId": self.disks[(zone, disk)]["id"],
            "labels": dict(labels),
        }

    async def get_snapshot(self, name: str) -> dict[str, Any] | None:
        return self.snapshots.get(name)

    async def delete_snapshot(self, name: str, *, timeout_sec: float = 600) -> None:
        self.changes.append(("delete_snapshot", name))
        self.snapshots.pop(name, None)

    async def insert_image(self, name: str, **kwargs: Any) -> None:
        self.changes.append(("insert_image", name, kwargs["zone"], kwargs["disk"]))
        self.images[name] = {
            "id": "77",
            "status": "READY",
            "description": kwargs["description"],
            "labels": dict(kwargs["labels"]),
        }

    async def get_image(self, name: str) -> dict[str, Any] | None:
        return self.images.get(name)

    async def accelerator_types(self, zone: str) -> tuple[str, ...]:
        return self.accelerators.get(zone, ("nvidia-tesla-t4", "nvidia-tesla-t4-vws"))

    # --- the network
    async def get_network(self, name: str) -> dict[str, Any] | None:
        return self.networks.get(name)

    async def insert_network(self, body: Mapping[str, Any]) -> None:
        self.changes.append(("insert_network", body["name"]))
        self.networks[body["name"]] = dict(body)

    async def subnetworks(self, network: str) -> list[dict[str, Any]]:
        return [item for item in self.subnets if item["network"].endswith(f"/{network}")]

    async def insert_subnetwork(self, region: str, body: Mapping[str, Any]) -> None:
        self.changes.append(("insert_subnetwork", body["name"], body["ipCidrRange"]))
        self.subnets.append(dict(body))

    async def get_firewall(self, name: str) -> dict[str, Any] | None:
        return self.firewalls.get(name)

    async def insert_firewall(self, body: Mapping[str, Any]) -> None:
        self.changes.append(("insert_firewall", body["name"]))
        self.firewalls[body["name"]] = dict(body)

    async def call(self, method: str, url: str, **kwargs: Any) -> Any:
        """Cloud DNS's policies and Cloud Storage's buckets."""
        body = kwargs.get("body") or {}
        if "/policies" in url:
            if method == "POST":
                self.changes.append(("insert_dns_policy", body["name"]))
                self.dns[body["name"]] = dict(body)
                return body
            name = url.rsplit("/", 1)[-1]
            if name == "policies":
                return {"policies": list(self.dns.values())}
            if name not in self.dns:
                raise GceError(404, ["notFound"], "no policy")
            return self.dns[name]
        if method == "POST":
            self.changes.append(("insert_bucket", body["name"], body["location"]))
            self.buckets[body["name"]] = dict(body)
            return body
        name = url.rsplit("/", 1)[-1]
        if name not in self.buckets:
            raise GceError(404, ["notFound"], "no bucket")
        return self.buckets[name]


class Guest:
    """A guestd that answers as a booted VM of ``os`` does, and whose network is open while
    its instance has an external address and the open tag."""

    def __init__(self, api: Api, os: OperatingSystem, *, gpus: str = "") -> None:
        self.api = api
        self.os = os
        self.gpus = gpus
        #: Paths the guest has none of.
        self.missing: set[str] = set()
        self.commands: list[list[str]] = []
        self.relays: list[str | None] = []
        self.closed = 0
        #: Seconds the canary's connection lives on once the address is gone.
        self.canary_survives = 0
        self.canary_crashes = False
        #: How many canaries GCE refuses a connection to next, open or not.
        self.canary_drops = 0
        #: Whether the canary's guestd connection is lost once the address is gone, before
        #: the canary sees its own connection break.
        self.canary_lost = False
        #: What the next handshakes say, whatever the network is.
        self.flaps: list[str] = []
        #: What its root holds as it boots, what it wrote since, and Orbit's reserve, in MiB.
        self.used_mb = 3000
        self.written_mb = 0
        self.reserve_mb = 0

    def _open(self) -> bool:
        return any(
            instance["networkInterfaces"][0].get("accessConfigs")
            and gce.OPEN_TAG in instance["tags"]["items"]
            for instance in self.api.instances.values()
            if "networkInterfaces" in instance
        )

    async def health(self) -> dict[str, Any]:
        home = r"C:\Users\user" if self.os is OperatingSystem.WINDOWS else "/home/user"
        return {"os": self.os.value, "agent_user": "user", "agent_home": home, "gui": True}

    async def exists(self, path: str) -> bool:
        return path not in self.missing

    async def disk_usage(self, path: str) -> tuple[int, int, int]:
        """The root of the instance made last, which fills its boot disk, holding
        ``used_mb`` and ``written_mb`` more."""
        assert path == ("C:\\" if self.os is OperatingSystem.WINDOWS else "/")
        zone, name = list(self.api.instances)[-1]
        total = int(self.api.disks[(zone, name)]["sizeGb"]) << 30
        used = (self.used_mb + self.written_mb + self.reserve_mb) << 20
        return total, used, total - used

    async def reserve(self, free_mb: int) -> int:
        """As guestd sizes Orbit's reserve: the agent keeps ``free_mb`` free."""
        root = "C:\\" if self.os is OperatingSystem.WINDOWS else "/"
        _, _, free = await self.disk_usage(root)
        self.reserve_mb = max(0, self.reserve_mb + (free >> 20) - free_mb)
        return (await self.disk_usage(root))[2] >> 20

    async def release_reserve(self) -> int:
        released, self.reserve_mb = self.reserve_mb, 0
        return released << 20

    async def screenshot(self) -> bytes:
        return b"not a flat image"

    async def screen_size(self) -> tuple[int, int]:
        return 1024, 768

    async def egress_relay(self, proxy: str | None, **_: Any) -> str | None:
        self.relays.append(proxy)
        return "127.0.0.1:41999" if proxy else None

    async def close(self) -> None:
        self.closed += 1

    async def exec(self, argv: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        self.commands.append(list(argv))
        script = " ".join(argv)
        if "wrap_socket" in script and "HEAD /" in script:  # the canary
            # The script reads an address, the name it serves, and how long to live.
            _, _, _, _, address, name, lifetime = argv
            assert address.endswith(":443") and name and float(lifetime) > 90
            sink = kwargs["output_sink"]
            if self.canary_crashes:
                return 1, "", "SyntaxError: invalid syntax", False
            if not self._open() or self.canary_drops:
                self.canary_drops = max(self.canary_drops - 1, 0)
                await sink("stdout", b"unconnected timed out\n")
                return 0, "", "", False
            await sink("stdout", b"connected\n")
            while self._address():
                await asyncio.sleep(0.01)
            if self.canary_lost:
                raise GuestUnreachableError("guest connection lost")
            await asyncio.sleep(self.canary_survives)
            await sink("stdout", b"broken timed out\n")
            return 0, "", "", False
        if "wrap_socket" in script:
            attempts = argv[-1]  # each made at once
            if self.flaps:
                return 0, self.flaps.pop(0), "", False
            return 0, attempts if self._open() else "0", "", False
        if argv[0].endswith("nvidia-smi") or argv[0].endswith("nvidia-smi.exe"):
            return 0, self.gpus, "", False
        if "ChangeDisplaySettingsExW" in script:
            return 0, json.dumps({"display": "D1", "modes": [[1024, 768]], "result": 0}), "", False
        if "xrandr" in script:
            report = {"output": "Virtual-1", "modes": ["1360x768", "1024x768"], "code": 0}
            return 0, json.dumps({**report, "stderr": ""}), "", False
        if "IsInRole" in script:
            return 0, "0" if kwargs.get("run_as") else "1", "", False
        if argv[:1] == ["cat"]:
            return 0, '["/work"]', "", False
        if "views" in argv:
            return 0, argv[-1], "", False
        if "poweroff" in argv or argv[:2] == ["shutdown.exe", "/s"]:
            for instance in self.api.instances.values():
                instance["status"] = "TERMINATED"
        return 0, "", "", False

    def _address(self) -> bool:
        return any(
            instance["networkInterfaces"][0].get("accessConfigs")
            for instance in self.api.instances.values()
            if "networkInterfaces" in instance
        )


class Iap:
    """An IAP tunnel that opens at once."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.closed = False

    async def open(self) -> int:
        return 41411

    @property
    def local_port(self) -> int:
        return 41411

    async def close(self) -> None:
        self.closed = True


class Tunnel:
    """A Gateway tunnel that starts at once."""

    def __init__(self, endpoint: Any, *, listeners: Any, targets: Any) -> None:
        self.listeners = listeners

    async def start(self, timeout_sec: float = 120) -> None:
        pass

    async def close(self) -> None:
        pass


def config(**overrides: Any) -> GceProviderConfig:
    return GceProviderConfig(
        **{
            "project": PROJECT,
            "zones": ("us-central1-a", "us-central1-b", "us-east1-c"),
            "vpc_network": "orbit-net",
            **overrides,
        }
    )


def prepared() -> PreparedTaskImage:
    return PreparedTaskImage(
        kind=ImageKind.VM,
        source="external-ref",
        input_identity=DIGEST,
        runtime_ref=IMAGE,
        prepared_identity=DIGEST,
        resolved_reference=f"gce://{IMAGE}",
    )


def request(**overrides: Any) -> SandboxRequest:
    return SandboxRequest(
        **{
            "episode_id": "Episode-1",
            "os": OperatingSystem.LINUX,
            "prepared_image": prepared(),
            "resources": Resources(cpus=2, memory_mb=4096, storage_mb=100_000),
            "network": NetworkPolicy(mode=NetworkMode.BLOCK),
            **overrides,
        }
    )


@pytest.fixture
def api() -> Api:
    return Api()


@pytest.fixture
def provider(api: Api, tmp_path: Path) -> GceProvider:
    return GceProvider(config(), api=api, cache_dir=tmp_path / "gce")  # type: ignore[arg-type]


@pytest.fixture
def guest(api: Api, monkeypatch: pytest.MonkeyPatch) -> Guest:
    """The guest every connection of a Sandbox reaches."""
    shared = Guest(api, OperatingSystem.LINUX)

    async def connect(port: int, token: str, **_: Any) -> Guest:
        assert port == 41411 and len(token) >= 32
        return shared

    async def elevated(client: Any, request: SandboxRequest, user: str) -> None:
        client.commands.append(["elevation", user, str(request.sudo)])

    monkeypatch.setattr(gce, "connect_guest", connect)
    monkeypatch.setattr(gce, "IapTunnel", Iap)
    monkeypatch.setattr(gce, "GatewayTunnel", Tunnel)
    monkeypatch.setattr(gce, "set_and_prove_elevation", elevated)
    monkeypatch.setattr(gce, "_PROBE_INTERVAL_SEC", 0.01)
    monkeypatch.setattr(gce, "_STEADY_SEC", 0.05)
    return shared


# --- what an instance is asked for --------------------------------------------------


def test_a_sealed_linux_instance_has_no_way_out_and_no_identity(provider: GceProvider) -> None:
    (machine,) = machines_for(Resources(cpus=2, memory_mb=4096), OperatingSystem.LINUX)
    boot = gce._Boot(resolved=None, image=IMAGE, image_gb=64, snapshot=None)  # type: ignore[arg-type]
    body = provider._instance_body(
        request(), "us-central1-a", "orbit-e1", machine, boot, None, 99, {"volumes": ["/work"]}
    )
    assert body["tags"] == {"items": ["orbit-sandbox"]}
    (interface,) = body["networkInterfaces"]
    assert interface == {
        "subnetwork": "regions/us-central1/subnetworks/orbit-net-us-central1",
        "nicType": "VIRTIO_NET",
        "accessConfigs": [],
    }
    assert body["serviceAccounts"] == []
    assert body["scheduling"] == {
        "onHostMaintenance": "TERMINATE",
        "automaticRestart": False,
        "provisioningModel": "STANDARD",
        "maxRunDuration": {"seconds": str(24 * 3600)},
        "instanceTerminationAction": "DELETE",
    }
    assert body["displayDevice"] == {"enableDisplay": True}
    assert body["metadata"]["items"] == [
        {"key": "orbit-sudo", "value": "0"},
        {"key": "orbit-volumes", "value": '{"volumes": ["/work"]}'},
    ]
    assert body["labels"] == {
        "orbit-run-managed": "true",
        "orbit-run-episode": "episode-1",
        "orbit-run-role": "solver",
        "orbit-run-retention": "destroy",
    }
    (disk,) = body["disks"]
    assert disk["deviceName"] == gce.BOOT_DEVICE and disk["autoDelete"] is True
    assert disk["initializeParams"] == {
        "diskName": "orbit-e1",
        "sourceImage": IMAGE,
        "diskType": "zones/us-central1-a/diskTypes/pd-balanced",
        "diskSizeGb": "99",
        "labels": body["labels"],
    }
    assert "guestAccelerators" not in body


def test_an_open_kept_windows_gpu_instance_draws_on_its_gpu(provider: GceProvider) -> None:
    resources = Resources(cpus=4, memory_mb=16384, gpus=1, gpu_types=("T4",))
    (machine,) = machines_for(resources, OperatingSystem.WINDOWS)
    boot = gce._Boot(resolved=None, image=IMAGE, image_gb=64, snapshot=None)  # type: ignore[arg-type]
    body = provider._instance_body(
        request(
            os=OperatingSystem.WINDOWS,
            resources=resources,
            network=NetworkPolicy(mode=NetworkMode.OPEN),
            retention="keep",
            sudo=True,
        ),
        "us-central1-a",
        "orbit-e1",
        machine,
        boot,
        None,
        64,
        {"volumes": []},
    )
    assert body["tags"] == {"items": ["orbit-sandbox", "orbit-egress-open"]}
    assert body["networkInterfaces"][0]["accessConfigs"] == [
        {"type": "ONE_TO_ONE_NAT", "name": "orbit-egress"}
    ]
    # Measured: GCE's display beside the GPU's is a second monitor.
    assert body["displayDevice"] == {"enableDisplay": False}
    assert body["scheduling"]["maxRunDuration"] == {"seconds": str(72 * 3600)}
    assert body["metadata"]["items"][0] == {"key": "orbit-sudo", "value": "1"}
    assert body["guestAccelerators"] == [
        {
            "acceleratorType": (
                f"projects/{PROJECT}/zones/us-central1-a/acceleratorTypes/nvidia-tesla-t4-vws"
            ),
            "acceleratorCount": 1,
        }
    ]


def test_a_series_that_needs_gvnic_gets_it_and_a_linux_gpu_vm_keeps_its_display(
    provider: GceProvider,
) -> None:
    resources = Resources(cpus=48, memory_mb=184320, gpus=1, gpu_types=("RTX PRO 6000",))
    (machine,) = machines_for(resources, OperatingSystem.LINUX)
    boot = gce._Boot(resolved=None, image=IMAGE, image_gb=64, snapshot=None)  # type: ignore[arg-type]
    body = provider._instance_body(
        request(resources=resources), "us-central1-b", "orbit-e1", machine, boot, None, 64, {}
    )
    assert body["networkInterfaces"][0]["nicType"] == "GVNIC"
    assert body["displayDevice"] == {"enableDisplay": True}
    assert body["disks"][0]["initializeParams"]["diskType"].endswith("/hyperdisk-balanced")
    # Its machine type brings its GPU.
    assert "guestAccelerators" not in body


def _boot(image_gb: int, used_mb: int | None = None) -> gce._Boot:
    """What a Sandbox boots from: an image, or a snapshot's disk, of ``image_gb``, whose root
    held ``used_mb`` as it was saved."""
    return gce._Boot(resolved=None, image=IMAGE, image_gb=image_gb, snapshot=None, used_mb=used_mb)  # type: ignore[arg-type]


#: Windows base 0.1.5 with Google's display driver, a 20 GiB image whose root held 17370 MiB
#: as it was built; a snapshot of a 20480 MiB Sandbox of it that wrote 3084 MiB, on the 39 GiB
#: disk it got; a Linux Task image built with 64 GiB of room on the Linux base, 75 GiB, its
#: root 6000 MiB; and a snapshot of a 16384 MiB Sandbox of it that wrote 3084 MiB.
_WINDOWS, _WINDOWS_SNAPSHOT = _boot(20, 17370), _boot(39, 17370 + 3084)
_BUILT, _BUILT_SNAPSHOT = _boot(75, 6000), _boot(75, 6000 + 3084)


@pytest.mark.parametrize(
    ("boot", "room_mb", "disk_type", "size_gb"),
    [
        # An image Orbit imported, with no record of its root: its size and the room.
        (_boot(7), 20480, "pd-balanced", 29),
        (_boot(1), 0, "hyperdisk-balanced", 4),  # GCE's smallest of the type
        # What the root holds and the room, no smaller than the image or the snapshot's disk.
        (_WINDOWS, 20480, "pd-balanced", 39),
        (_WINDOWS_SNAPSHOT, 20480 - 3084, "pd-balanced", 39),
        (_WINDOWS_SNAPSHOT, 28672 - 3084, "pd-balanced", 48),
        (_WINDOWS_SNAPSHOT, 0, "pd-balanced", 39),  # 1024 MiB, which the snapshot fills
        # A built image's room is its disk's: neither boot adds another.
        (_BUILT, 16384, "pd-balanced", 75),
        (_BUILT_SNAPSHOT, 16384 - 3084, "pd-balanced", 75),
    ],
)
def test_a_boot_disk_is_made_for_what_its_source_holds_and_the_room(
    boot: gce._Boot, room_mb: int, disk_type: str, size_gb: int
) -> None:
    assert gce._disk_gb(boot, room_mb, disk_type) == size_gb


# --- placement ---------------------------------------------------------------------


async def test_a_zone_without_the_accelerator_is_skipped_and_one_full_after_staging_is_cleaned(
    provider: GceProvider, api: Api
) -> None:
    api.accelerators["us-central1-a"] = ("nvidia-l4",)
    api.full["us-central1-b"] = True  # the instance showed STAGING, then capacity failed it
    resources = Resources(cpus=4, memory_mb=16384, gpus=1, gpu_types=("T4",))
    req = request(resources=resources)
    boot = await provider._boot_source(req)
    placed = await provider._place(
        req, machines_for(resources, OperatingSystem.LINUX), boot, "orbit-e1", {}, None
    )
    assert placed.zone == "us-east1-c"
    assert ("us-central1-b", "orbit-e1") not in api.instances
    assert ("us-central1-b", "orbit-e1") not in api.disks
    assert [change for change in api.changes if change[0] == "insert_instance"] == [
        ("insert_instance", "us-central1-b", "orbit-e1"),
        ("insert_instance", "us-east1-c", "orbit-e1"),
    ]


async def test_every_zone_full_is_a_capacity_error_naming_each(
    provider: GceProvider, api: Api
) -> None:
    for zone in ("us-central1-a", "us-central1-b", "us-east1-c"):
        api.full[zone] = False
    req = request()
    boot = await provider._boot_source(req)
    with pytest.raises(ProviderCapacityError) as refused:
        await provider._place(
            req, machines_for(req.resources, OperatingSystem.LINUX), boot, "orbit-e1", {}, None
        )
    for zone in ("us-central1-a", "us-central1-b", "us-east1-c"):
        assert f"{zone} has no n2-custom-2-4096 now (ZONE_RESOURCE_POOL_EXHAUSTED" in str(
            refused.value
        )


async def test_a_gpu_no_zone_offers_is_refused_as_a_capability(
    provider: GceProvider, api: Api
) -> None:
    for zone in ("us-central1-a", "us-central1-b", "us-east1-c"):
        api.accelerators[zone] = ()
    resources = Resources(cpus=4, memory_mb=16384, gpus=1, gpu_types=("T4",))
    req = request(resources=resources)
    boot = await provider._boot_source(req)
    with pytest.raises(ProviderCapabilityError, match="offers no nvidia-tesla-t4") as refused:
        await provider._place(
            req, machines_for(resources, OperatingSystem.LINUX), boot, "orbit-e1", {}, None
        )
    assert not isinstance(refused.value, ProviderCapacityError)


async def test_any_other_refusal_is_raised_at_once_and_leaves_nothing(
    provider: GceProvider, api: Api
) -> None:
    api.refuse = GceError(400, ["invalid"], "bad machine type")
    req = request()
    boot = await provider._boot_source(req)
    with pytest.raises(GceError, match="bad machine type"):
        await provider._place(
            req, machines_for(req.resources, OperatingSystem.LINUX), boot, "orbit-e1", {}, None
        )
    assert [change[1] for change in api.changes if change[0] == "insert_instance"] == [
        "us-central1-a"
    ]
    assert not api.instances and not api.disks


async def test_an_image_another_project_holds_is_refused(provider: GceProvider) -> None:
    image = prepared().model_copy(update={"runtime_ref": "projects/other/global/images/x"})
    with pytest.raises(ProviderCapabilityError, match="prepared in orbit-evals"):
        await provider._boot_source(request(prepared_image=image))


# --- a whole start ---------------------------------------------------------------------


async def test_a_linux_sandbox_starts_ready_for_its_task(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    sandbox = await provider.create(request(volumes=("/work",)))
    try:
        assert sandbox.zone == "us-central1-a"
        assert sandbox.handle is None  # no reattach
        assert sandbox.volumes == ("/work",)
        assert sandbox.allocation.cpus == 2 and sandbox.allocation.memory_mb == 4096
        assert sandbox.allocation.desktop_resolution is not None
        assert sandbox.allocation.provider == sandbox.allocation.leaf == "gce"
        assert sandbox.resolved_image == ResolvedImage(
            kind=ImageKind.VM,
            prepared_identity=DIGEST,
            observed_identity=DIGEST,
            observed_ref="4242",
        )
        assert ["elevation", "user", "False"] in guest.commands
        named = next(i for i, c in enumerate(guest.commands) if "127.0.1.1" in " ".join(c))
        assert named < guest.commands.index(["elevation", "user", "False"])
        xrandr = next(command for command in guest.commands if "xrandr" in " ".join(command))
        assert xrandr[-2:] == ["1024", "768"]
        kept = (provider.cache_dir / "sandboxes" / "us-central1-a" / sandbox.name).iterdir()
        assert sorted(path.name for path in kept) == ["guestd-token", "storage.json"]
        # Its disk was made for its 64 GiB image and the 100,000 MB it may write.
        assert api.disks[("us-central1-a", sandbox.name)]["sizeGb"] == "166"
        # Exactly what it may write: Orbit's reserve holds the rest.
        assert sandbox.allocation.storage_mb == 100_000
        assert guest.reserve_mb == 166 * 1024 - 3000 - 100_000
    finally:
        await sandbox.destroy()
        await sandbox.destroy()  # idempotent
    assert not api.instances
    assert not (provider.cache_dir / "sandboxes" / "us-central1-a" / sandbox.name).exists()


async def test_a_sandbox_of_a_built_image_is_sized_by_what_its_root_held(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    api.images["orbit-task-1"].update(diskSizeGb="75", labels={gce.USED_LABEL: "6000"})
    sandbox = await provider.create(request())
    try:
        # Its root's 6000 MiB and the 100,000 MB it may write, over the image's 75 GiB.
        assert api.disks[("us-central1-a", sandbox.name)]["sizeGb"] == "108"
    finally:
        await sandbox.destroy()


async def test_a_windows_gpu_sandbox_records_its_gpus_and_warns_of_a_larger_machine(
    provider: GceProvider, api: Api, guest: Guest, caplog: pytest.LogCaptureFixture
) -> None:
    guest.os = OperatingSystem.WINDOWS
    guest.gpus = "GPU-1a2b3c4d-0000-0000-0000-000000000000, NVIDIA L4, 00000000:00:03.0, 621.40\n"
    api.accelerators = dict.fromkeys(
        ("us-central1-a", "us-central1-b", "us-east1-c"), ("nvidia-l4-vws",)
    )
    resources = Resources(cpus=2, memory_mb=8192, gpus=1, gpu_types=("L4",))
    with caplog.at_level(logging.WARNING, logger="orbit.execution"):
        sandbox = await provider.create(request(os=OperatingSystem.WINDOWS, resources=resources))
    try:
        assert "g2-standard-4 gives 4 vCPUs for 2 and 16384 MB of memory for 8192" in caplog.text
        allocation = sandbox.allocation
        assert (allocation.cpus, allocation.memory_mb) == (4, 16384)
        assert allocation.gpu is not None
        assert allocation.gpu.provider_addresses == ("nvidia-l4-vws",)
        assert allocation.gpu.runtime_identity == "gce/us-central1-a/g2-standard-4"
        assert [device.model for device in allocation.gpu.observed_devices] == ["NVIDIA L4"]
        assert any(
            command[0] == r"C:\Windows\System32\nvidia-smi.exe" for command in guest.commands
        )
        dns = next(
            command for command in guest.commands if "Set-DnsClientServerAddress" in command[-1]
        )
        assert "8.8.8.8" in dns[-1] and "1.1.1.1" in dns[-1]
        body = api.instances[(sandbox.zone, sandbox.name)]
        assert body["displayDevice"] == {"enableDisplay": False}
    finally:
        await sandbox.destroy()


async def test_a_sandbox_with_the_wrong_gpu_is_destroyed(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    guest.gpus = "GPU-1a2b3c4d-0000-0000-0000-000000000000, Tesla T4, 00000000:00:04.0, 595.91\n"
    resources = Resources(cpus=4, memory_mb=16384, gpus=2, gpu_types=("T4",))
    with pytest.raises(ProviderStartError, match="attached 1 GPUs"):
        await provider.create(request(resources=resources))
    assert not api.instances and not api.disks
    assert not list((provider.cache_dir / "sandboxes").glob("*/*"))


async def test_a_gpu_sandbox_whose_image_has_no_driver_is_refused_and_destroyed(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    guest.missing.add("/usr/bin/nvidia-smi")
    resources = Resources(cpus=4, memory_mb=16384, gpus=1, gpu_types=("T4",))
    with pytest.raises(ProviderCapabilityError, match="has no NVIDIA driver"):
        await provider.create(request(resources=resources))
    assert not api.instances and not api.disks


async def test_destroying_a_sandbox_does_not_wait_for_its_guest_to_shut_down(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """GCE deletes an instance it has begun to, whoever waits; it took 45 to 80 s."""
    sandbox = await provider.create(request())
    await sandbox.destroy()
    await sandbox.destroy()
    assert api.deletes_waited == [False] and not api.instances


async def test_a_cancelled_destroy_leaves_no_token_on_the_host(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = await provider.create(request())

    async def cancelled(*args: Any, **kwargs: Any) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(api, "delete_instance", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await sandbox.destroy()
    assert not list((provider.cache_dir / "sandboxes").glob("*/*"))


async def test_a_destroy_whose_delete_failed_is_done_again(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    sandbox = await provider.create(request())
    api.instance_delete_errors = [GceError(503, ["backendError"], "try again")]
    with pytest.raises(GceError, match="try again"):
        await sandbox.destroy()
    assert api.instances
    await sandbox.destroy()
    await sandbox.destroy()
    assert not api.instances and api.deletes_waited == [False]


async def test_a_builder_checks_neither_gpus_nor_desktop(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    resources = Resources(cpus=4, memory_mb=16384, gpus=1, gpu_types=("T4",))
    sandbox = await provider.create_builder(
        request(resources=resources, network=NetworkPolicy(mode=NetworkMode.OPEN), sudo=True)
    )
    try:
        assert not any("nvidia-smi" in command[0] for command in guest.commands)
        assert not any("xrandr" in " ".join(command) for command in guest.commands)
        assert sandbox.allocation.gpu is None and sandbox.allocation.desktop_resolution is None
    finally:
        await sandbox.destroy()


async def test_a_build_vm_with_gpus_gets_the_fewest_of_the_model_a_zone_has_room_for(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """Built on whichever model a zone has room for, as the Sandbox is placed, but with as
    few of it as GCE attaches: an H100 machine's eight when no zone has a T4."""
    api.accelerators = {
        "us-central1-a": ("nvidia-h100-80gb",),
        "us-central1-b": ("nvidia-h100-80gb",),
        "us-east1-c": ("nvidia-tesla-t4", "nvidia-h100-80gb"),
    }
    api.full["us-east1-c"] = False
    resources = Resources(cpus=2, memory_mb=4096, gpus=1, gpu_types=("T4", "H100"))
    sandbox = await provider.create_builder(
        request(resources=resources, network=NetworkPolicy(mode=NetworkMode.OPEN), sudo=True)
    )
    try:
        inserted = [change[1] for change in api.changes if change[0] == "insert_instance"]
        assert inserted == ["us-east1-c", "us-central1-a"]
        assert sandbox.allocation.node == "us-central1-a/a3-highgpu-8g"
        assert api.instances[("us-central1-a", sandbox.name)]["machineType"].endswith(
            "/a3-highgpu-8g"
        )
    finally:
        await sandbox.destroy()


async def test_a_lost_linux_guest_is_explained_by_its_serial_console(api: Api) -> None:
    api.serial = "[ 41.5] Out of memory: Killed process 2210 (python3) total-vm:1kB\n"
    provider = GceProvider(config(), api=api)  # type: ignore[arg-type]
    console = provider._console("us-central1-a", "orbit-e1", request())
    assert console is not None
    assert "Out of memory: Killed process 2210 (python3)" in (await console.oom_killed() or "")
    assert (
        provider._console("us-central1-a", "orbit-e1", request(os=OperatingSystem.WINDOWS)) is None
    )
    api.serial = "[ 6.2] Started orbit-guestd.service\n"
    assert await console.oom_killed() is None


async def test_a_console_that_cannot_be_read_explains_nothing() -> None:
    async def unread() -> None:
        return None

    assert await runner.Console(unread, 4096).oom_killed() is None


# --- egress ------------------------------------------------------------------------------


async def started(provider: GceProvider, **overrides: Any) -> GceSandbox:
    return await provider.create(request(**overrides))


async def test_opening_gives_an_address_and_the_tag_and_waits_for_the_network(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    sandbox = await started(provider)
    try:
        api.changes.clear()
        await sandbox.open_egress()
        assert api.changes == [
            ("add_access_config", "orbit-egress"),
            ("set_tags", "orbit-sandbox", "orbit-egress-open"),
        ]
        assert guest._open()
        await sandbox.open_egress()  # opening an open one changes nothing
        assert len(api.changes) == 2
    finally:
        await sandbox.destroy()


async def test_opening_waits_until_handshakes_go_through_in_a_row(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """Measured: right after an opening, GCE let some connections through and not others."""
    sandbox = await started(provider)
    try:
        guest.flaps = ["8", "8", "7", "8"]  # all through, then for a while only some
        await sandbox.open_egress()
        probes = [command for command in guest.commands if "wrap_socket" in " ".join(command)]
        # Every one through for the steady time, counted again after the round that dropped.
        assert not guest.flaps and len(probes) > 4
        assert {probe[-1] for probe in probes} == {"8"}
    finally:
        await sandbox.destroy()


async def test_sealing_waits_for_a_connection_opened_while_open_to_die(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    policy = NetworkPolicy(mode=NetworkMode.ALLOWLIST, allowed_hosts=("example.com",))
    sandbox = await started(provider, network=policy, proxy_url="http://127.0.0.1:7413")
    try:
        await sandbox.open_egress()
        api.changes.clear()
        guest.relays.clear()
        await sandbox.close_egress()
        # The canary connected before anything changed; the tag went before the address.
        canary = next(index for index, c in enumerate(guest.commands) if "HEAD /" in " ".join(c))
        assert canary >= 0
        assert api.changes == [
            ("set_tags", "orbit-sandbox"),
            ("delete_access_config", "orbit-egress"),
        ]
        assert not guest._open()
        # What it resolved while open is forgotten.
        assert "resolvectl flush-caches" in " ".join(guest.commands[-1])
        assert guest.relays == [f"http://127.0.0.1:{gce.PROXY_PORT}"]
        assert sandbox._sealed and sandbox._relay == "127.0.0.1:41999"
        # Sealing a sealed one changes nothing outside and starts its relay again.
        api.changes.clear()
        await sandbox.close_egress()
        assert api.changes == [] and len(guest.relays) == 2
        # Opening stops the relay first.
        await sandbox.open_egress()
        assert guest.relays[-1] is None and not sandbox._sealed
    finally:
        await sandbox.destroy()


async def test_a_seal_whose_old_connections_live_on_fails(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gce, "_SEAL_TIMEOUT_SEC", 0.2)
    guest.canary_survives = 30
    sandbox = await started(provider)
    try:
        await sandbox.open_egress()
        with pytest.raises(ProviderStartError, match="a connection it opened while open"):
            await sandbox.close_egress()
    finally:
        await sandbox.destroy()


async def test_a_seal_whose_canary_does_not_start_fails(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """A canary that never held a connection proves nothing about the old ones."""
    guest.canary_crashes = True
    sandbox = await started(provider)
    try:
        await sandbox.open_egress()
        with pytest.raises(ProviderStartError, match=r"canary .* did not start: SyntaxError"):
            await sandbox.close_egress()
    finally:
        await sandbox.destroy()


async def test_a_canary_the_network_refuses_is_started_again(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """Open, GCE still refused a new connection now and then, the canary's among them."""
    guest.canary_drops = gce._CANARY_STARTS - 1
    sandbox = await started(provider)
    try:
        await sandbox.open_egress()
        await sandbox.close_egress()
        canaries = [command for command in guest.commands if "HEAD /" in " ".join(command)]
        assert len(canaries) == gce._CANARY_STARTS
        assert not guest._open() and sandbox._sealed
    finally:
        await sandbox.destroy()


async def test_a_seal_whose_canary_never_connects_fails_before_it_changes_anything(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """Without a connection to watch, the seal could not tell the old ones dead."""
    guest.canary_drops = gce._CANARY_STARTS
    sandbox = await started(provider)
    try:
        await sandbox.open_egress()
        api.changes.clear()
        with pytest.raises(ProviderStartError, match=r"opened no connection in 3 starts"):
            await sandbox.close_egress()
        assert api.changes == [] and guest._open() and not sandbox._sealed
    finally:
        await sandbox.destroy()


async def test_a_seal_cut_short_is_done_again_from_an_open_network(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """A seal cancelled while it waited, or one that took the tag and left the address,
    may leave connections no canary saw die, and a canary cannot connect without the tag:
    the next seal opens the network again first."""
    guest.canary_survives = 30
    sandbox = await started(provider)
    try:
        await sandbox.open_egress()
        sealing = asyncio.ensure_future(sandbox.close_egress())
        while guest._address():
            await asyncio.sleep(0.01)
        sealing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sealing
        guest.canary_survives = 0
        api.changes.clear()
        await sandbox.close_egress()
        assert api.changes == [
            ("add_access_config", "orbit-egress"),
            ("set_tags", "orbit-sandbox", "orbit-egress-open"),
            ("set_tags", "orbit-sandbox"),
            ("delete_access_config", "orbit-egress"),
        ]
        await sandbox.open_egress()
        await sandbox._set_tags(remove=gce.OPEN_TAG)
        api.changes.clear()
        await sandbox.close_egress()
        assert api.changes == [
            ("set_tags", "orbit-sandbox", "orbit-egress-open"),
            ("set_tags", "orbit-sandbox"),
            ("delete_access_config", "orbit-egress"),
        ]
        assert not guest._open() and sandbox._sealed
    finally:
        await sandbox.destroy()


async def test_a_canary_lost_before_its_connection_broke_fails_the_seal(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    guest.canary_lost = True
    sandbox = await started(provider)
    try:
        await sandbox.open_egress()
        with pytest.raises(
            ProviderStartError, match=r"ended before its connection broke \(guest connection lost"
        ):
            await sandbox.close_egress()
        assert not sandbox._sealed
    finally:
        await sandbox.destroy()


async def test_an_open_sandbox_is_never_sealed(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    sandbox = await started(provider, network=NetworkPolicy(mode=NetworkMode.OPEN))
    try:
        assert guest._open()
        api.changes.clear()
        await sandbox.close_egress()
        await sandbox.open_egress()
        assert api.changes == [] and guest._open()
    finally:
        await sandbox.destroy()


# --- snapshots ---------------------------------------------------------------------------


async def test_a_snapshot_keeps_the_boot_disk_and_boots_clones_of_it(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    solver = await started(provider, volumes=("/work",))
    saved = await solver.snapshot(roles=("solver",), reason="for its verifier")
    await solver.destroy()
    zone, disk = "us-central1-a", solver.name
    assert saved.handle == f"gce:snapshot:{zone}/{disk}"
    assert (zone, disk) in api.disks and not api.instances
    assert api.disks[(zone, disk)]["labels"]["orbit-run-retention"] == "snapshot"
    assert ("set_disk_auto_delete", gce.BOOT_DEVICE, "False") in api.changes
    record = provider.snapshot_record(saved.handle)
    assert record["volumes"] == ["/work"] and record["disk"] == disk

    api.changes.clear()
    verifier = await provider.create(
        request(
            snapshot=saved.handle,
            role=SandboxRole.VERIFIER,
            resources=Resources(cpus=2, memory_mb=4096),
        )
    )
    try:
        assert verifier.zone == zone
        assert ("insert_disk", zone, verifier.name, disk) in api.changes
        body = api.instances[(zone, verifier.name)]
        assert body["disks"][0]["source"] == f"zones/{zone}/disks/{verifier.name}"
        assert json.loads(body["metadata"]["items"][1]["value"]) == {"volumes": ["/work"]}
        assert verifier.resolved_image.observed_ref == f"disk-{disk}"
    finally:
        await verifier.destroy()
    assert (zone, disk) in api.disks  # the snapshot outlives what booted from it

    await provider.destroy_retained(saved.handle)
    assert (zone, disk) not in api.disks
    with pytest.raises(ProviderStartError, match="does not exist"):
        provider.snapshot_record(saved.handle)


async def test_a_snapshot_records_what_it_holds_and_a_vm_booted_from_it_has_the_rest(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    solver = await started(provider)
    guest.written_mb = 5000
    saved = await solver.snapshot(roles=("solver",), reason="for its verifier")
    await solver.destroy()
    assert provider.snapshot_record(saved.handle)["written_mb"] == 5000

    def booted(storage_mb: int) -> SandboxRequest:
        resources = Resources(cpus=2, memory_mb=4096, storage_mb=storage_mb)
        return request(snapshot=saved.handle, role=SandboxRole.VERIFIER, resources=resources)

    # What its root holds, by which a disk booted from it is sized: 3000 MiB and 5000 more.
    assert provider.snapshot_record(saved.handle)["used_mb"] == 8000
    # Each boots from a copy of the snapshot's 166 GiB disk, which has room enough for what
    # it may write over what the snapshot holds, and the agent has exactly that.
    with pytest.raises(ProviderStartError, match=r"requires 5000 MiB.*storage_mb is 4096"):
        await provider.create(booted(4096))
    for storage_mb, room_mb in ((100_000, 95_000), (110_000, 105_000), (5000, 0)):
        verifier = await provider.create(booted(storage_mb))
        try:
            assert api.disks[(verifier.zone, verifier.name)]["sizeGb"] == "166"
            assert verifier.allocation.storage_mb == room_mb
        finally:
            await verifier.destroy()


async def test_a_private_disk_returns_space_to_the_next_boot_after_a_deletion(
    provider: GceProvider, guest: Guest
) -> None:
    solver = await started(provider)
    guest.written_mb = 5000
    first = await solver.snapshot(roles=("solver",), reason="first")
    await solver.destroy()
    resumed = await provider.create(request(snapshot=first.handle))
    guest.written_mb = 1000
    second = await resumed.snapshot(roles=("solver",), reason="second")
    await resumed.destroy()
    assert provider.snapshot_record(second.handle)["written_mb"] == 1000
    assert provider.snapshot_record(first.handle)["written_mb"] == 5000
    await provider.destroy_retained(first.handle)
    await provider.destroy_retained(second.handle)


async def test_a_snapshot_boots_elsewhere_from_a_standard_snapshot_when_its_zone_is_full(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    solver = await started(provider)
    saved = await solver.snapshot(roles=("solver",), reason="kept")
    await solver.destroy()
    api.full["us-central1-a"] = False
    api.changes.clear()
    verifier = await provider.create(request(snapshot=saved.handle))
    try:
        portable = gce._portable_name(solver.name)
        assert verifier.zone == "us-central1-b"
        assert api.changes[:4] == [
            ("insert_disk", "us-central1-a", verifier.name, solver.name),
            ("insert_instance", "us-central1-a", verifier.name),
            ("delete_disk", "us-central1-a", verifier.name),
            ("insert_snapshot", portable, "us-central1-a", solver.name),
        ]
        assert ("insert_disk", "us-central1-b", verifier.name, portable) in api.changes
        assert ("us-central1-a", verifier.name) not in api.disks
    finally:
        await verifier.destroy()
        await provider.destroy_retained(saved.handle)
    assert portable not in api.snapshots


async def test_sandboxes_booted_at_once_from_a_snapshot_take_turns_to_clone_it(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GCE clones a disk once every 30 s and refuses a clone meanwhile."""
    monkeypatch.setattr(gce, "_CLONE_RETRY_SEC", 0)
    solver = await started(provider)
    saved = await solver.snapshot(roles=("solver",), reason="for two forks")
    await solver.destroy()
    api.clones_too_soon = 2
    api.changes.clear()
    fork = await provider.create(request(snapshot=saved.handle))
    try:
        assert fork.zone == "us-central1-a"
        clones = [change for change in api.changes if change[0] == "insert_disk"]
        assert clones == [("insert_disk", "us-central1-a", fork.name, solver.name)] * 3
    finally:
        await fork.destroy()
        await provider.destroy_retained(saved.handle)


async def test_a_snapshot_of_another_image_is_refused(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    solver = await started(provider)
    saved = await solver.snapshot(roles=("solver",), reason="kept")
    await solver.destroy()
    other = prepared().model_copy(update={"prepared_identity": "sha256:" + "b" * 64})
    with pytest.raises(ProviderCapabilityError, match="not taken from the Task's prepared"):
        await provider.create(request(snapshot=saved.handle, prepared_image=other))


async def test_a_failed_save_keeps_nothing(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    solver = await started(provider)

    async def refused(*args: Any, **kwargs: Any) -> None:
        raise GceError(412, ["conditionNotMet"], "labels changed")

    monkeypatch.setattr(api, "set_disk_labels", refused)
    with pytest.raises(GceError, match="labels changed"):
        await solver.snapshot(roles=("solver",), reason="kept")
    await solver.destroy()
    assert not api.disks and not api.instances
    assert not list((provider.cache_dir / "snapshots").glob("*/*.json"))


async def test_a_failed_save_whose_disk_could_not_be_deleted_keeps_its_record(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """The disk was to outlive its instance, and neither could be deleted when the save
    failed: the record still lists the disk, which destroying the snapshot deletes."""
    solver = await started(provider)
    later = GceError(503, ["backendError"], "later")
    api.instance_delete_errors = [later, later]
    api.disk_delete_errors = [GceError(400, ["resourceInUseByAnotherResource"], "in use")]
    with pytest.raises(GceError, match="later"):
        await solver.snapshot(roles=("solver",), reason="kept")
    handle = f"gce:snapshot:{solver.zone}/{solver.name}"
    assert provider.snapshot_record(handle)["disk"] == solver.name
    assert [record["handle"] for record in await provider.list_retained()] == [handle]
    await solver.destroy()
    await provider.destroy_retained(handle)
    assert not api.disks and not api.instances
    assert await provider.list_retained() == []


async def test_destroying_a_snapshot_deletes_only_the_disk_it_recorded(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """Its disk deleted by hand, and another made under its name, is not the snapshot's,
    nor a standard snapshot of that one."""
    solver = await started(provider)
    saved = await solver.snapshot(roles=("solver",), reason="kept")
    await solver.destroy()
    zone, disk, portable = "us-central1-a", solver.name, gce._portable_name(solver.name)
    api.disks[(zone, disk)] = {"id": "another", "labels": {"orbit-run-managed": "true"}}
    api.snapshots[portable] = {"status": "READY", "sourceDiskId": "another", "labels": {}}
    await provider.destroy_retained(saved.handle)
    assert (zone, disk) in api.disks and portable in api.snapshots
    with pytest.raises(ProviderStartError, match="does not exist"):
        provider.snapshot_record(saved.handle)


async def test_a_snapshot_another_project_holds_is_destroyed_there(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its record names its project, which this Host's configuration may no longer."""
    solver = await started(provider)
    saved = await solver.snapshot(roles=("solver",), reason="kept")
    await solver.destroy()
    provider.record_snapshot(
        saved.handle, {**provider.snapshot_record(saved.handle), "project": "another"}
    )
    elsewhere = Api()
    elsewhere.project = "another"
    elsewhere.disks = {key: dict(value) for key, value in api.disks.items()}
    asked: list[str] = []

    def project_api(project: str) -> Api:
        asked.append(project)
        return elsewhere

    monkeypatch.setattr(gce, "GceApi", project_api)
    await provider.destroy_retained(saved.handle)
    assert asked == ["another"]
    assert not elsewhere.disks and (solver.zone, solver.name) in api.disks
    assert await provider.list_retained() == []


async def test_a_cancelled_copy_of_a_snapshots_disk_leaves_no_disk(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    """GCE may still make a disk whose create the caller gave up on."""
    solver = await started(provider)
    saved = await solver.snapshot(roles=("solver",), reason="kept")
    await solver.destroy()
    api.disk_lag = 0.05
    api.changes.clear()
    creating = asyncio.ensure_future(provider.create(request(snapshot=saved.handle)))
    while not any(change[0] == "insert_disk" for change in api.changes):
        await asyncio.sleep(0)
    creating.cancel()
    with pytest.raises(asyncio.CancelledError):
        await creating
    assert set(api.disks) == {("us-central1-a", solver.name)}
    await provider.destroy_retained(saved.handle)


async def test_a_separate_verifier_views_a_clone_attached_once_it_is_up(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    solver = await started(provider, volumes=("/work",))
    saved = await solver.snapshot(roles=("solver",), reason="for views")
    await solver.destroy()
    api.changes.clear()
    verifier = await provider.create(request(volumes_from=saved.handle, role=SandboxRole.VERIFIER))
    try:
        view = gce.resource_name(f"{verifier.sandbox_id}-view")
        assert api.changes.index(("insert_instance", "us-central1-a", verifier.name)) < (
            api.changes.index(("attach_disk", view, "orbit-view", "False"))
        )
        # Attached read-write, as GCE deletes only such a disk with its instance.
        assert ("set_disk_auto_delete", "orbit-view", "True") in api.changes
        assert ("insert_disk", "us-central1-a", view, solver.name) in api.changes
        assert verifier.volumes == ("/work",)
        views = next(command for command in guest.commands if "views" in command)
        assert views[-2:] == ["orbit-view", '["/work"]']
    finally:
        await verifier.destroy()
        await provider.destroy_retained(saved.handle)
    assert ("us-central1-a", view) not in api.disks  # gone with the instance


async def test_save_image_powers_off_and_makes_an_image_of_the_boot_disk(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    builder = await provider.create_builder(
        request(network=NetworkPolicy(mode=NetworkMode.OPEN), sudo=True)
    )
    image = await builder.save_image("orbit-task-2", labels={"a": "b"}, description="{}")
    await builder.destroy()
    # Labelled with what its root holds, by which a Sandbox's disk of it is sized.
    assert image["id"] == "77" and image["labels"] == {"a": "b", gce.USED_LABEL: "3000"}
    assert ("insert_image", "orbit-task-2", builder.zone, builder.name) in api.changes
    assert ["systemctl", "poweroff", "--no-block"] in guest.commands
    assert not api.instances and not api.disks


# --- retention and handles ---------------------------------------------------------------


async def test_a_kept_sandbox_is_listed_attached_and_destroyed_by_its_handle(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    sandbox = await started(provider, retention="keep")
    retained = await sandbox.retain(roles=("solver",), reason="kept")
    assert retained.handle == f"gce:us-central1-a/{sandbox.name}"
    assert [record["handle"] for record in await provider.list_retained()] == [retained.handle]

    allocation = ResourceAllocation(
        cpus=2,
        memory_mb=4096,
        storage_mb=sandbox.allocation.storage_mb,
        sudo=False,
        network_mode=NetworkMode.BLOCK,
        provider="gce",
        leaf="gce",
    )
    attached = await provider.attach_retained(
        retained.handle, request(), allocation, sandbox.resolved_image
    )
    assert attached.request.role is SandboxRole.SOLVER and attached._sealed
    other = sandbox.resolved_image.model_copy(update={"observed_ref": "999"})
    with pytest.raises(ProviderCapabilityError, match="does not run the expected image"):
        await provider.attach_retained(retained.handle, request(), allocation, other)

    await provider.destroy_retained(retained.handle)
    assert not api.instances
    with pytest.raises(ProviderStartError, match="does not exist"):
        await provider.destroy_retained(retained.handle)


async def test_a_sandbox_created_to_be_destroyed_is_listed_once_kept(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As one a verifier stage failed in is: relabeled kept, so `orbit sandbox list` and
    `destroy` find it."""
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    sandbox = await started(provider, retention="destroy", role=SandboxRole.VERIFIER)
    assert await provider.list_retained() == []
    retained = await sandbox.retain(roles=("verifier",), reason="kept as tests/ left it")
    assert ("set_instance_labels", sandbox.name, "keep") in api.changes
    assert [record["handle"] for record in await provider.list_retained()] == [retained.handle]
    await provider.destroy_retained(retained.handle)
    assert not api.instances


async def test_only_orbits_kept_instances_are_destroyed_by_handle(
    provider: GceProvider, api: Api, guest: Guest
) -> None:
    sandbox = await started(provider)
    with pytest.raises(ProviderCapabilityError, match="not an Orbit-retained GCE sandbox"):
        await provider.destroy_retained(f"gce:{sandbox.zone}/{sandbox.name}")
    await sandbox.destroy()
    for handle in ("gce:", "gce:us-central1-a", "gce:a/b/c", "qemu:x"):
        with pytest.raises(ProviderCapabilityError, match="not a GCE sandbox handle"):
            await provider.destroy_retained(handle)
    for handle in ("gce:snapshot:zone", "gce:snapshot:../x/y"):
        with pytest.raises(ProviderCapabilityError, match="not a GCE snapshot handle"):
            await provider.destroy_retained(handle)


async def test_without_a_project_only_this_hosts_snapshots_are_listed(tmp_path: Path) -> None:
    provider = GceProvider(GceProviderConfig(), cache_dir=tmp_path)
    assert await provider.list_retained() == []
    with pytest.raises(ConfigError, match=r"sandbox\.gce\.project"):
        provider.api  # noqa: B018


# --- profiles and preflight --------------------------------------------------------------


async def test_profiles_offer_windows_only_the_gpus_it_draws_on(provider: GceProvider) -> None:
    linux, windows = await provider.profiles()
    assert linux.os is OperatingSystem.LINUX and windows.os is OperatingSystem.WINDOWS
    assert linux.snapshot and linux.volumes and linux.max_saves is None
    assert frozenset(NetworkMode) == linux.network_modes == windows.network_modes
    assert [model.name for model in windows.gpu_models] == ["Tesla T4", "NVIDIA L4"]
    assert len(linux.gpu_models) > len(windows.gpu_models)


def test_a_machine_gce_has_none_of_is_a_refusal(provider: GceProvider) -> None:
    needs = SandboxNeeds(
        kind=ImageKind.VM,
        os=OperatingSystem.LINUX,
        arch="x86_64",
        network_mode=NetworkMode.BLOCK,
        resources=Resources(cpus=200, memory_mb=4096),
    )
    (reason,) = provider.refusals(needs, user="user", role=SandboxRole.SOLVER)
    assert "at most 80 vCPUs" in reason


async def test_preflight_names_what_setup_makes_that_is_missing(
    provider: GceProvider, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    with pytest.raises(
        ProviderCapabilityError, match="lacks what `orbit gce setup` makes: the network orbit-net"
    ):
        await provider.preflight()
    await set_up(api, provider.config)  # type: ignore[arg-type]
    assert await provider.preflight() is None
    del api.firewalls["orbit-net-deny-egress"]
    with pytest.raises(ProviderCapabilityError, match="the firewall rule orbit-net-deny-egress"):
        await provider.preflight()


async def test_preflight_needs_gcloud(
    provider: GceProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ProviderStartError, match="gcloud is not installed"):
        await provider.preflight()


async def test_preflight_needs_a_zone_that_offers_an_accepted_gpu(
    provider: GceProvider, api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    await set_up(api, provider.config)  # type: ignore[arg-type]
    api.accelerators = dict.fromkeys(provider.config.zones, ("nvidia-tesla-t4",))
    needs = SandboxNeeds(
        kind=ImageKind.VM,
        os=OperatingSystem.WINDOWS,
        arch="x86_64",
        network_mode=NetworkMode.BLOCK,
        resources=Resources(cpus=4, memory_mb=16384, gpus=1, gpu_types=("T4",)),
    )
    with pytest.raises(ProviderCapabilityError, match="offers nvidia-tesla-t4-vws"):
        await provider.preflight([needs])
    api.accelerators["us-east1-c"] = ("nvidia-tesla-t4-vws",)
    provider._accelerators.clear()
    assert await provider.preflight([needs]) is None


# --- setup -------------------------------------------------------------------------------


async def test_setup_makes_everything_once_and_then_nothing(api: Api) -> None:
    settings = config(image_staging_bucket="orbit-stage")
    said: list[str] = []
    await set_up(api, settings, said=said.append)  # type: ignore[arg-type]
    assert api.changes == [
        ("insert_network", "orbit-net"),
        ("insert_subnetwork", "orbit-net-us-central1", "10.80.0.0/20"),
        ("insert_subnetwork", "orbit-net-us-east1", "10.80.16.0/20"),
        ("insert_firewall", "orbit-net-allow-iap-guestd"),
        ("insert_firewall", "orbit-net-deny-egress"),
        ("insert_firewall", "orbit-net-allow-egress-open"),
        ("insert_dns_policy", "orbit-net-no-metadata-dns"),
        ("insert_bucket", "orbit-stage", "us-central1"),
    ]
    assert api.networks["orbit-net"]["mtu"] == 1500
    rules = api.firewalls
    assert rules["orbit-net-allow-iap-guestd"]["sourceRanges"] == ["35.235.240.0/20"]
    assert rules["orbit-net-allow-iap-guestd"]["allowed"] == [
        {"IPProtocol": "tcp", "ports": ["7411"]}
    ]
    assert (
        rules["orbit-net-allow-egress-open"]["priority"]
        < rules["orbit-net-deny-egress"]["priority"]
    )
    target = api.dns["orbit-net-no-metadata-dns"]["alternativeNameServerConfig"]
    assert target == {
        "targetNameServers": [{"ipv4Address": "10.95.255.254", "forwardingPath": "private"}]
    }
    assert await missing_setup(api, settings) == []  # type: ignore[arg-type]

    api.changes.clear()
    await set_up(api, settings, said=said.append)  # type: ignore[arg-type]
    assert api.changes == []
    assert "the firewall rule orbit-net-deny-egress exists" in said


async def test_setup_takes_ranges_no_subnetwork_holds_and_leaves_what_differs(api: Api) -> None:
    api.networks["orbit-net"] = {"name": "orbit-net", "mtu": 1500}
    api.subnets.append(
        {"name": "theirs", "network": "global/networks/orbit-net", "ipCidrRange": "10.80.0.0/19"}
    )
    api.firewalls["orbit-net-deny-egress"] = {
        **next(rule for rule in firewalls("orbit-net") if rule["name"] == "orbit-net-deny-egress"),
        "network": "https://compute/projects/p/global/networks/orbit-net",
        "priority": 2000,
    }
    api.dns["someone-elses"] = {
        "name": "someone-elses",
        "networks": [{"networkUrl": "https://x/projects/p/global/networks/orbit-net"}],
    }
    with pytest.raises(ConfigError) as differs:
        await set_up(api, config())  # type: ignore[arg-type]
    assert "orbit-net-deny-egress has priority 2000, not 1000" in str(differs.value)
    assert "has the DNS policy someone-elses, not Orbit's orbit-net-no-metadata-dns" in str(
        differs.value
    )
    assert ("insert_subnetwork", "orbit-net-us-central1", "10.80.32.0/20") in api.changes
    assert api.firewalls["orbit-net-deny-egress"]["priority"] == 2000  # left as it is


async def test_a_dns_policy_of_orbits_name_that_forwards_to_a_resolver_differs(
    api: Api,
) -> None:
    """Forwarded privately to a resolver that answers, a sealed guest would resolve names
    through the metadata server."""
    await set_up(api, config())  # type: ignore[arg-type]
    policy = api.dns["orbit-net-no-metadata-dns"]
    for targets in (
        [{"ipv4Address": "10.80.0.53", "forwardingPath": "private"}],
        [
            {"ipv4Address": "10.95.255.254", "forwardingPath": "private"},
            {"ipv4Address": "10.80.0.53", "forwardingPath": "private"},
        ],
        [{"ipv4Address": "10.95.255.254", "forwardingPath": "default"}],
    ):
        policy["alternativeNameServerConfig"] = {"targetNameServers": targets}
        (problem,) = await missing_setup(api, config())  # type: ignore[arg-type]
        assert problem == (
            "the DNS policy orbit-net-no-metadata-dns does not forward every query "
            "privately to 10.95.255.254 alone"
        )
        with pytest.raises(ConfigError, match=r"privately to 10\.95\.255\.254 alone"):
            await set_up(api, config())  # type: ignore[arg-type]


def test_the_setup_command_needs_a_project_and_zones_and_says_why_it_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typer.testing import CliRunner

    from orbit.run.cli.main import EXIT_PROVIDER, app
    from orbit.run.cli.tasks import EXIT_BAD_REFERENCE
    from orbit.run.providers.gce import setup

    monkeypatch.delenv("ORBIT_RUN_CONFIG", raising=False)
    made: list[tuple[str, tuple[str, ...]]] = []
    failure: list[Exception] = []

    async def set_up(api: Any, settings: GceProviderConfig, *, said: Any) -> None:
        made.append((api.project, settings.zones))
        if failure:
            raise failure[0]
        said("made the network orbit-sandboxes")

    monkeypatch.setattr(setup, "set_up", set_up)
    zones = 'sandbox.gce.zones=["us-central1-a"]'
    for options in (["--set", zones], ["--set", f"sandbox.gce.project={PROJECT}"]):
        result = CliRunner().invoke(app, ["gce", "setup", *options])
        assert result.exit_code == EXIT_BAD_REFERENCE, result.output
        assert "set sandbox.gce.project and sandbox.gce.zones" in result.output
    assert made == []

    both = ["--set", f"sandbox.gce.project={PROJECT}", "--set", zones]
    result = CliRunner().invoke(app, ["gce", "setup", *both])
    assert result.exit_code == 0, result.output
    assert "made the network orbit-sandboxes" in result.output
    assert f"{PROJECT} is ready for the gce Provider" in result.output
    assert made == [(PROJECT, ("us-central1-a",))]

    failure.append(ConfigError("these exist under Orbit's names but differ"))
    result = CliRunner().invoke(app, ["gce", "setup", *both])
    assert result.exit_code == EXIT_PROVIDER
    assert "exist under Orbit's names but differ" in result.output


# --- the guest ---------------------------------------------------------------------------


async def test_a_linux_mode_the_display_does_not_offer_is_refused_with_those_it_does(
    api: Api,
) -> None:
    guest = Guest(api, OperatingSystem.LINUX)
    with pytest.raises(
        ProviderCapabilityError, match="Virtual-1 offers no 1920x1080 mode; it offers 1360x768"
    ):
        await gce._set_linux_resolution(guest, "user", DesktopResolution(width=1920, height=1080))  # type: ignore[arg-type]
    await gce._set_linux_resolution(guest, "user", DesktopResolution(width=1024, height=768))  # type: ignore[arg-type]
    assert guest.commands[-1][-2:] == ["1024", "768"]


async def test_the_canary_reads_its_lines_as_they_come() -> None:
    canary = gce._Canary()
    await canary.sink("stdout", b"conn")
    assert not canary.connected.is_set()
    await canary.sink("stdout", b"ected\nbroken [Errno 110] timed out\n")
    await canary.sink("stderr", b"connected\n")
    assert canary.connected.is_set() and canary.broken.is_set()
    assert canary.said == "broken [Errno 110] timed out"


async def test_a_reboot_waits_for_the_guest_to_come_back(
    provider: GceProvider, api: Api, guest: Guest, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = await provider.create_builder(
        request(network=NetworkPolicy(mode=NetworkMode.OPEN), sudo=True)
    )
    # The guest still going down, then lost as it answers, then the new one.
    uptimes = iter(("8000.5", None, "0.0"))
    answered = Guest(api, OperatingSystem.LINUX)

    async def uptime(argv: list[str], **kwargs: Any) -> tuple[int, str, str, bool]:
        answered.commands.append(list(argv))
        if "uptime" not in " ".join(argv):
            return 0, "", "", False
        if (said := next(uptimes)) is None:
            raise GuestUnreachableError("guest closed the connection")
        return 0, said, "", False

    answered.exec = uptime  # type: ignore[method-assign]
    connections = iter((guest, answered, answered, answered, answered))

    async def connect(port: int, token: str, **_: Any) -> Guest:
        return next(connections)

    async def no_wait(_seconds: float) -> None:
        pass

    monkeypatch.setattr(gce, "connect_guest", connect)
    monkeypatch.setattr(gce.asyncio, "sleep", no_wait)
    try:
        await sandbox.reboot()
        assert guest.commands[-2:] == [["sync"], ["systemctl", "reboot", "--no-block"]]
        assert sandbox._client is answered
        assert sum("uptime" in " ".join(command) for command in answered.commands) == 3
        assert answered.closed == 2
    finally:
        monkeypatch.undo()
        await sandbox.destroy()


class _ExecClient:
    """A guestd client that answers each command with the next of ``answers``."""

    def __init__(self, *answers: tuple[int, str, str, bool]) -> None:
        self.answers = list(answers)
        self.commands: list[tuple[list[str], dict[str, Any]]] = []

    async def exec(self, argv: list[str], **options: Any) -> tuple[int, str, str, bool]:
        self.commands.append((list(argv), options))
        return self.answers.pop(0) if self.answers else (0, "", "", False)


# --- a Windows desktop's resolution, set from inside the guest ------------------------


class _User32:
    """``user32`` as the resolution script calls it: a primary display, attached second,
    that offers ``modes`` and answers a change with ``result``."""

    def __init__(self, modes: list[tuple[int, int]], result: int = 0) -> None:
        self.modes = modes
        self.result = result
        self.changes: list[tuple[str, int, int, int, int]] = []

    def EnumDisplayDevicesW(self, adapter: None, index: int, device: Any, flags: int) -> int:
        if index > 1:
            return 0
        device._obj.name = rf"\\.\DISPLAY{index + 1}"
        device._obj.flags = 0x1 | 0x4 if index == 1 else 0x1  # attached; the second primary
        return 1

    def EnumDisplaySettingsW(self, name: str, index: int, mode: Any) -> int:
        assert name == r"\\.\DISPLAY2"
        if index >= 2 * len(self.modes):
            return 0
        # Each size at two refresh rates, as a display lists them.
        mode._obj.width, mode._obj.height = self.modes[index // 2]
        return 1

    def ChangeDisplaySettingsExW(
        self, name: str, mode: Any, window: None, flags: int, extra: None
    ) -> int:
        change = mode._obj
        self.changes.append((name, change.width, change.height, change.fields, flags))
        return self.result


def _run_resolution_script(
    monkeypatch: pytest.MonkeyPatch, user32: _User32, width: int, height: int
) -> dict[str, Any]:
    """Run the script the guest runs, against ``user32``; what it prints."""
    import contextlib
    import ctypes
    import io
    import sys

    monkeypatch.setattr(ctypes, "WinDLL", lambda name: user32, raising=False)
    monkeypatch.setattr(sys, "argv", ["-c", str(width), str(height)])
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed), contextlib.suppress(SystemExit):
        exec(compile(gce._WINDOWS_RESOLUTION, "<resolution>", "exec"), {})
    return json.loads(printed.getvalue())


def test_the_resolution_script_sets_an_offered_size_on_the_primary_display(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user32 = _User32([(1024, 768), (1920, 1080)])
    report = _run_resolution_script(monkeypatch, user32, 1920, 1080)
    assert report == {
        "display": r"\\.\DISPLAY2",
        "modes": [[1024, 768], [1920, 1080]],
        "result": 0,
    }
    # Width and height alone, kept in the registry as well.
    assert user32.changes == [(r"\\.\DISPLAY2", 1920, 1080, 0x80000 | 0x100000, 0x1)]


def test_the_resolution_script_changes_nothing_for_a_size_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user32 = _User32([(1024, 768)])
    report = _run_resolution_script(monkeypatch, user32, 1920, 1080)
    assert report["result"] is None and user32.changes == []


def test_the_resolution_script_needs_a_primary_display(monkeypatch: pytest.MonkeyPatch) -> None:
    user32 = _User32([(1024, 768)])
    monkeypatch.setattr(user32, "EnumDisplayDevicesW", lambda *args: 0)
    assert "no display" in _run_resolution_script(monkeypatch, user32, 1024, 768)["error"]


def _answer(report: dict[str, Any]) -> tuple[int, str, str, bool]:
    return 0, json.dumps(report) + "\r\n", "", False


async def test_a_windows_desktop_is_set_to_an_offered_resolution() -> None:
    client = _ExecClient(
        _answer({"display": r"\\.\DISPLAY1", "modes": [[1024, 768], [1920, 1080]], "result": 0})
    )
    await gce._set_windows_resolution(client, DesktopResolution(width=1920, height=1080))  # type: ignore[arg-type]
    ((argv, options),) = client.commands
    assert argv[:3] == [guestd.PYTHON["windows"], "-I", "-c"]
    assert argv[3] == gce._WINDOWS_RESOLUTION and argv[4:] == ["1920", "1080"]
    assert options.get("run_as") is None  # guestd's own account, in the agent's session


async def test_a_resolution_the_display_does_not_offer_is_refused_with_those_it_does() -> None:
    client = _ExecClient(
        _answer({"display": "d", "modes": [[1280, 1024], [1024, 768]], "result": None})
    )
    with pytest.raises(
        ProviderCapabilityError, match="offers no 1920x1080 mode; it offers 1024x768, 1280x1024"
    ):
        await gce._set_windows_resolution(client, DesktopResolution(width=1920, height=1080))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("answer", "failure", "message"),
    [
        (
            _answer({"display": "d", "modes": [[1024, 768]], "result": -2}),
            ProviderStartError,
            "returned -2 for d",
        ),
        (_answer({"error": "no display is attached"}), ProviderCapabilityError, "no display"),
        ((1, "", "Traceback: OSError", False), ProviderStartError, "Traceback: OSError"),
        ((0, "not json", "", False), ProviderStartError, "not json"),
    ],
)
async def test_a_resolution_windows_would_not_set_fails_with_why(
    answer: tuple[int, str, str, bool], failure: type[Exception], message: str
) -> None:
    client = _ExecClient(answer)
    with pytest.raises(failure, match=message):
        await gce._set_windows_resolution(client, DesktopResolution(width=1024, height=768))  # type: ignore[arg-type]
