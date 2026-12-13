"""The IAP tunnel: gcloud on Orbit's interpreter, opened once its port accepts, tried again
while IAP says it is too early, started again when it dies, and ended with its group."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from orbit.core.errors import ConfigError, ProviderStartError
from orbit.run.providers.gce import iap
from orbit.run.providers.gce.iap import IapTunnel, gcloud_environment

pytestmark = pytest.mark.unit

#: A ``gcloud`` that plays one step of ``plan`` per start: fail as IAP does, hang, or listen
#: on its local port and echo, optionally dying after its second connection or starting a
#: child of its own first.
FAKE_GCLOUD = r"""
import json, os, socket, subprocess, sys, time

state = os.environ["FAKE_GCLOUD_STATE"]
with open(os.path.join(state, "calls"), "a") as log:
    log.write(json.dumps({
        "argv": sys.argv[1:],
        "python": os.environ.get("CLOUDSDK_PYTHON"),
        "site": os.environ.get("CLOUDSDK_PYTHON_SITEPACKAGES"),
        "pid": os.getpid(),
    }) + "\n")
with open(os.path.join(state, "plan")) as source:
    plan = json.load(source)
step = plan.pop(0) if len(plan) > 1 else plan[0]
with open(os.path.join(state, "plan"), "w") as sink:
    json.dump(plan, sink)
closes = {
    "lookup": "4047: 'Failed to lookup instance'",
    "backend": "4003: 'failed to connect to backend'",
    "denied": "4033: 'not authorized'",
}
if step in closes:
    sys.stderr.write("Testing if tunnel connection works.\n")
    sys.stderr.write(
        "ERROR: (gcloud.compute.start-iap-tunnel) While checking if a connection can be "
        f"made: Error while connecting [{closes[step]}].\n"
    )
    sys.exit(1)
if step == "hang":
    time.sleep(3600)
if step == "child":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3600)"])
    with open(os.path.join(state, "child"), "w") as note:
        note.write(str(child.pid))
port = int(next(a for a in sys.argv if a.startswith("--local-host-port=")).rsplit(":", 1)[1])
server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("127.0.0.1", port))
server.listen(8)
print(f"Listening on port [{port}].", flush=True)
served = 0
while True:
    connection, _ = server.accept()
    data = connection.recv(1024)
    if data:
        connection.sendall(b"echo:" + data)
    connection.close()
    served += 1
    if step == "die-after-use" and served >= 2:
        sys.stderr.write("ERROR: (gcloud.compute.start-iap-tunnel) connection lost\n")
        sys.exit(1)
"""


class FakeGcloud:
    def __init__(self, state: Path) -> None:
        self.state = state

    def plan(self, *steps: str) -> None:
        (self.state / "plan").write_text(json.dumps(list(steps)))

    @property
    def calls(self) -> list[dict[str, Any]]:
        path = self.state / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def gcloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGcloud]:
    bin_dir, state = tmp_path / "bin", tmp_path / "state"
    bin_dir.mkdir()
    state.mkdir()
    program = bin_dir / "gcloud"
    program.write_text(f"#!{sys.executable}\n{FAKE_GCLOUD}")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GCLOUD_STATE", str(state))
    monkeypatch.setattr(iap, "_BACKOFF_SEC", 0.01)
    yield FakeGcloud(state)


def _tunnel(ready_timeout_sec: float = 300.0) -> IapTunnel:
    return IapTunnel(
        project="orbit-evals",
        zone="us-central1-a",
        instance="orbit-a",
        port=7411,
        ready_timeout_sec=ready_timeout_sec,
    )


@contextlib.asynccontextmanager
async def _opened() -> AsyncIterator[IapTunnel]:
    """A tunnel, open until the block ends."""
    tunnel = _tunnel()
    await tunnel.open()
    try:
        yield tunnel
    finally:
        await tunnel.close()


async def _echo(port: int, text: bytes = b"ping") -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(text)
    await writer.drain()
    answer = await reader.read(1024)
    writer.close()
    await writer.wait_closed()
    return answer


async def _gone(pid: int, timeout: float = 5.0) -> bool:
    """Whether ``pid`` has ended: no such process, or one only its parent has yet to reap."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        stat = Path(f"/proc/{pid}/stat")
        # A child may be reaped between kill(0) and the read. Recheck its PID
        # on the next poll, just as on a Host without procfs.
        with contextlib.suppress(FileNotFoundError, ProcessLookupError):
            if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        await asyncio.sleep(0.05)
    return False


async def test_the_tunnel_runs_gcloud_on_orbits_interpreter(gcloud: FakeGcloud) -> None:
    gcloud.plan("serve")
    async with _opened() as tunnel:
        port = tunnel.local_port
        assert await _echo(port) == b"echo:ping"
        (call,) = gcloud.calls
    assert call["argv"] == [
        "compute",
        "start-iap-tunnel",
        "orbit-a",
        "7411",
        f"--local-host-port=127.0.0.1:{port}",
        "--zone=us-central1-a",
        "--project=orbit-evals",
    ]
    # gcloud masks its WebSocket frames with the NumPy of Orbit's own interpreter.
    assert (call["python"], call["site"]) == (sys.executable, "1")
    assert await _gone(call["pid"])
    with pytest.raises(ProviderStartError, match="is not open"):
        _ = tunnel.local_port
    await tunnel.close()  # idempotent


def test_gcloud_runs_on_this_interpreter_with_its_site_packages() -> None:
    environment = gcloud_environment()
    assert environment["CLOUDSDK_PYTHON"] == sys.executable
    assert environment["CLOUDSDK_PYTHON_SITEPACKAGES"] == "1"
    assert environment["PATH"] == os.environ["PATH"]


async def test_an_instance_iap_does_not_know_yet_is_tried_again(gcloud: FakeGcloud) -> None:
    """Right after a create IAP may not know the instance, and until guestd listens it
    cannot connect to it; gcloud exits either way."""
    gcloud.plan("lookup", "backend", "lookup", "serve")
    async with _opened() as tunnel:
        assert await _echo(tunnel.local_port) == b"echo:ping"
    assert len(gcloud.calls) == 4
    assert len({call["argv"][4] for call in gcloud.calls}) == 1  # one local port throughout


async def test_any_other_failure_is_not_tried_again_and_says_why(gcloud: FakeGcloud) -> None:
    gcloud.plan("denied")
    tunnel = _tunnel()
    with pytest.raises(ProviderStartError, match=r"(?s)did not open: .*4033: 'not authorized'"):
        await tunnel.open()
    assert len(gcloud.calls) == 1
    with pytest.raises(ProviderStartError, match="is not open"):
        _ = tunnel.local_port


async def test_too_early_for_too_long_fails_with_gclouds_words(gcloud: FakeGcloud) -> None:
    gcloud.plan("lookup")
    with pytest.raises(ProviderStartError, match=r"(?s)within 0\.5s: .*Failed to lookup instance"):
        await _tunnel(ready_timeout_sec=0.5).open()
    assert len(gcloud.calls) >= 2


async def test_a_gcloud_that_never_listens_is_ended(gcloud: FakeGcloud) -> None:
    gcloud.plan("hang")
    with pytest.raises(ProviderStartError, match=r"within 0\.5s: gcloud said nothing"):
        await _tunnel(ready_timeout_sec=0.5).open()
    (call,) = gcloud.calls
    assert await _gone(call["pid"])


async def test_a_tunnel_that_dies_in_use_is_started_again_on_its_port(
    gcloud: FakeGcloud, caplog: pytest.LogCaptureFixture
) -> None:
    gcloud.plan("die-after-use", "serve")
    caplog.set_level(logging.WARNING, logger="orbit.execution")
    async with _opened() as tunnel:
        port = tunnel.local_port
        assert await _echo(port, b"one") == b"echo:one"  # its second connection: it dies
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while len(gcloud.calls) < 2 and loop.time() < deadline:
            await asyncio.sleep(0.05)
        answer = b""
        while loop.time() < deadline:
            try:
                answer = await _echo(port, b"two")
            except OSError:
                await asyncio.sleep(0.05)
                continue
            if answer:
                break
        assert answer == b"echo:two"
        assert tunnel.local_port == port
    assert len(gcloud.calls) == 2
    assert "connection lost" in caplog.text and "starting it again" in caplog.text


async def test_closing_ends_gclouds_whole_process_group(gcloud: FakeGcloud) -> None:
    gcloud.plan("child")
    async with _opened():
        child = int((gcloud.state / "child").read_text())
        assert not await _gone(child, timeout=0.1)
    assert await _gone(child)
    assert await _gone(gcloud.calls[0]["pid"])


async def test_without_gcloud_there_is_no_tunnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(ConfigError, match="gcloud is not installed"):
        await _tunnel().open()
