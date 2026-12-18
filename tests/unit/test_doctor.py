"""Checkout diagnostics must work before a local runtime is configured."""

from pathlib import Path

import pytest
from scripts import doctor

pytestmark = pytest.mark.unit


def test_podman_can_be_fetched_without_a_daemon(monkeypatch):
    monkeypatch.setattr(doctor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        doctor.shutil,
        "which",
        lambda name: name if name in {"newuidmap", "newgidmap", "systemd-run"} else None,
    )
    monkeypatch.setattr(Path, "exists", lambda path: str(path) == "/dev/fuse")
    monkeypatch.setattr(doctor, "_run", lambda *args: pytest.fail(str(args)))
    results = {result.name: result for result in doctor.check_sandbox_backends()}
    assert results["docker"].status == doctor.WARN
    assert "fetch Podman" in results["rootless Podman"].detail


def test_unreachable_docker_does_not_hide_missing_rootless_tools(monkeypatch):
    monkeypatch.setattr(doctor.platform, "system", lambda: "Linux")
    monkeypatch.setattr(doctor.shutil, "which", lambda name: name if name == "docker" else None)
    monkeypatch.setattr(doctor, "_run", lambda *args: (1, "permission denied"))
    results = {result.name: result for result in doctor.check_sandbox_backends()}
    assert results["docker"].status == doctor.WARN
    assert "newuidmap" in results["rootless Podman"].detail
    assert "systemd-run" in results["rootless Podman"].detail


def test_mac_does_not_require_linux_tools(monkeypatch):
    monkeypatch.setattr(doctor.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(doctor.platform, "machine", lambda: "arm64")
    results = doctor.check_sandbox_backends()
    assert results[0].detail == "Darwin arm64"
    assert all(item.status != doctor.FAIL for item in results)
