"""Where a Linux VM's volume script, run as the guest boots, finds the Sandbox's volumes."""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

import pytest
from tests.support import GceMetadata

from orbit.run.providers import guest_volumes

pytestmark = pytest.mark.unit

CONFIG = {"volumes": ["/home/user/data"]}
ATTRIBUTE = "/computeMetadata/v1/instance/attributes/orbit-volumes"


@pytest.fixture
def guest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The firmware files the script reads, under ``tmp_path``, as a machine that is
    neither QEMU's nor GCE's has them; ``modprobe`` does nothing."""
    monkeypatch.setattr(guest_volumes, "CONFIG", tmp_path / "fw_cfg" / "raw")
    monkeypatch.setattr(guest_volumes, "PRODUCT_NAME", tmp_path / "product_name")
    monkeypatch.setattr(guest_volumes.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(guest_volumes.time, "sleep", lambda seconds: None)
    (tmp_path / "product_name").write_text("Standard PC (Q35 + ICH9, 2009)\n")
    return tmp_path


def _on_gce(guest: Path) -> None:
    (guest / "product_name").write_text("Google Compute Engine\n")


def test_a_qemu_vm_reads_its_volumes_from_the_firmware_configuration(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (guest / "fw_cfg").mkdir()
    (guest / "fw_cfg" / "raw").write_text(json.dumps(CONFIG))
    _on_gce(guest)  # the firmware configuration comes first, whatever the machine
    with GceMetadata([(200, "{}")]) as metadata:
        monkeypatch.setattr(guest_volumes, "GCE_METADATA_URL", metadata.url("orbit-volumes"))
        assert guest_volumes._config() == CONFIG
    assert metadata.asked == []


@pytest.mark.parametrize("product", ["Standard PC (Q35 + ICH9, 2009)\n", None])
def test_any_other_machine_has_no_volumes_and_asks_no_network(
    guest: Path, monkeypatch: pytest.MonkeyPatch, product: str | None
) -> None:
    if product is None:
        (guest / "product_name").unlink()
    with GceMetadata([(200, json.dumps(CONFIG))]) as metadata:
        monkeypatch.setattr(guest_volumes, "GCE_METADATA_URL", metadata.url("orbit-volumes"))
        assert guest_volumes._config() == {}
    assert metadata.asked == []


@pytest.mark.parametrize(
    ("answers", "config"),
    [
        ([(200, json.dumps(CONFIG))], CONFIG),
        ([(404, "")], {}),  # the attribute is absent: no volumes
        # The metadata server is not reachable yet, then answers.
        ([(503, ""), (503, ""), (200, json.dumps(CONFIG))], CONFIG),
    ],
)
def test_a_gce_vm_reads_its_volumes_from_the_instance_metadata(
    guest: Path,
    monkeypatch: pytest.MonkeyPatch,
    answers: list[tuple[int, str]],
    config: dict[str, object],
) -> None:
    _on_gce(guest)
    with GceMetadata(answers) as metadata:
        monkeypatch.setattr(guest_volumes, "GCE_METADATA_URL", metadata.url("orbit-volumes"))
        assert guest_volumes._config() == config
    assert metadata.asked == [(ATTRIBUTE, "Google")] * len(answers)


def test_a_gce_vm_whose_metadata_server_never_answers_fails(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failing leaves no record of mounted volumes, which the Provider reports, where an
    empty answer would hand the agent a Sandbox without the volumes its Task declares."""
    _on_gce(guest)
    with socket.socket() as probe:  # a port where nothing listens
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    monkeypatch.setattr(guest_volumes, "GCE_METADATA_URL", f"http://127.0.0.1:{port}/")
    monkeypatch.setattr(guest_volumes, "METADATA_WAIT_SEC", 0.2)
    with pytest.raises(RuntimeError, match=r"did not answer within 0\.2s"):
        guest_volumes._config()


def test_a_boot_mounts_each_named_directory_and_records_it(
    guest: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = guest / "data"
    data.mkdir()
    (guest / "link").symlink_to(data)
    names = [str(data), str(guest / "missing"), str(guest / "link")]
    _on_gce(guest)
    mounted: list[tuple[str, list[str], str]] = []
    monkeypatch.setattr(guest_volumes, "_overlay", lambda *mount: mounted.append(mount))
    monkeypatch.setattr(guest_volumes, "MOUNTED", guest / "run" / "volumes.json")
    with GceMetadata([(200, json.dumps({"volumes": names}))]) as metadata:
        monkeypatch.setattr(guest_volumes, "GCE_METADATA_URL", metadata.url("orbit-volumes"))
        guest_volumes.boot()
    layer = f"{guest_volumes.VOLUMES}/{guest_volumes.volume_name(str(data))}"
    assert os.path.realpath(data) == str(data)
    assert mounted == [(str(data), [str(data)], layer)]
    assert json.loads((guest / "run" / "volumes.json").read_text()) == [str(data)]


def test_a_viewed_disk_without_its_serial_is_the_unmounted_one_that_holds_the_volumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloud's NVMe disk may not name its device name as its serial: once the serial has
    not appeared, the disk that holds no mounted file system and holds the volumes is it."""

    class Listing:
        stdout = json.dumps(
            {
                "blockdevices": [
                    {
                        "name": "/dev/nvme0n1",
                        "type": "disk",
                        "mountpoint": None,
                        "children": [{"name": "/dev/nvme0n1p1", "mountpoint": "/"}],
                    },
                    {"name": "/dev/nvme0n2", "type": "disk", "mountpoint": None},
                    {"name": "/dev/nvme0n3", "type": "disk", "mountpoint": None},
                    {"name": "/dev/sr0", "type": "rom", "mountpoint": None},
                ]
            }
        )

    monkeypatch.setattr(guest_volumes.subprocess, "run", lambda *args, **kwargs: Listing())
    assert guest_volumes._unmounted_disks() == ["/dev/nvme0n2", "/dev/nvme0n3"]

    tried: list[str] = []

    def root(disk: str) -> str | None:
        tried.append(disk)
        return "/opt/orbit/viewed/root" if disk == "/dev/nvme0n3" else None

    class NoLinks:
        def __init__(self, *_: object) -> None:
            pass

        def glob(self, _pattern: str) -> list[Path]:
            return []

    monkeypatch.setattr(guest_volumes, "Path", NoLinks)
    monkeypatch.setattr(guest_volumes, "SERIAL_WAIT_SEC", -1)
    monkeypatch.setattr(guest_volumes, "_mounted_volumes_root", root)
    monkeypatch.setattr(guest_volumes.time, "sleep", lambda seconds: None)
    assert guest_volumes._viewed_root("orbit-view") == "/opt/orbit/viewed/root"
    assert tried == ["/dev/nvme0n2", "/dev/nvme0n3"]
