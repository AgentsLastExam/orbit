"""Progressive guest output and bounded host previews."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import orbit.run.guestd.main as guestd_main
import orbit.run.transport as transport_module
from orbit.core.errors import OutputStreamError
from orbit.run.guestd.main import Handler, _Descriptor, _Server, _TCPHandler
from orbit.run.transport import GuestClient, StdioTransport

pytestmark = pytest.mark.unit


def test_tcp_guest_replies_without_client_eof() -> None:
    with _Server(("127.0.0.1", 0), _TCPHandler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with socket.create_connection(server.server_address, timeout=2) as client:
                client.settimeout(2)
                replies = client.makefile("rb")
                token = "t" * 43
                client.sendall(b'{"id":1,"op":"auth","params":{"token":"%s"}}\n' % token.encode())
                assert json.loads(replies.readline())["ok"] is True
                client.sendall(b'{"id":2,"op":"health","params":{}}\n')
                assert json.loads(replies.readline())["ok"] is True
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_guest_emits_output_before_the_process_finishes() -> None:
    events: list[dict[str, Any]] = []
    result: dict[str, Any] = {}
    handler = Handler(events.append)

    def run() -> None:
        result.update(
            handler.dispatch(
                1,
                "exec",
                {
                    "argv": [
                        sys.executable,
                        "-c",
                        "import time; print('first', flush=True); time.sleep(.4); print('last')",
                    ]
                },
            )
        )

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 1
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    assert events and thread.is_alive()
    thread.join(timeout=2)
    assert result["data"]["exit_code"] == 0


def test_guest_timeout_drains_output_and_returns_a_typed_outcome() -> None:
    events: list[dict[str, Any]] = []
    result = Handler(events.append).dispatch(
        1,
        "exec",
        {
            "argv": [
                sys.executable,
                "-c",
                "import time; print('before timeout', flush=True); time.sleep(10)",
            ],
            "timeout_sec": 0.1,
        },
    )
    assert result["data"] == {"exit_code": None, "timed_out": True}
    text = b"".join(
        base64.b64decode(item["data"]["b64"]) for item in events if item["event"] == "stdout_chunk"
    )
    assert b"before timeout" in text


def test_guest_timeout_still_applies_after_both_streams_close() -> None:
    result = Handler(lambda event: None).dispatch(
        1,
        "exec",
        {
            "argv": [
                sys.executable,
                "-c",
                "import os, time; os.close(1); os.close(2); time.sleep(1)",
            ],
            "timeout_sec": 0.2,
        },
    )
    assert result["data"] == {"exit_code": None, "timed_out": True}


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group cleanup")
def test_guest_timeout_reaps_children_after_launcher_exit() -> None:
    started = time.monotonic()
    result = Handler(lambda event: None).dispatch(
        1,
        "exec",
        {
            "argv": [
                sys.executable,
                "-c",
                "import subprocess,sys; "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)'])",
            ],
            "timeout_sec": 0.2,
        },
    )
    assert result["data"] == {"exit_code": None, "timed_out": True}
    assert time.monotonic() - started < 2


def test_guestd_skips_a_keepalive_without_a_reply() -> None:
    replies = io.StringIO()
    guestd_main.serve_stream(
        io.BytesIO(b'{"op":"keepalive"}\n{"id":1,"op":"health","params":{}}\n{"op":"keepalive"}\n'),
        replies,
    )
    answered = [json.loads(line) for line in replies.getvalue().splitlines()]
    assert [(reply["id"], reply["ok"]) for reply in answered] == [(1, True)]


@pytest.mark.skipif(sys.platform == "win32", reason="acknowledged output needs POSIX pipes")
def test_acknowledged_output_skips_a_keepalive_read_with_an_acknowledgement() -> None:
    events: list[dict[str, Any]] = []
    result: dict[str, Any] = {}
    read_end, write_end = os.pipe()
    handler = Handler(events.append, reader=os.fdopen(read_end, "rb"))
    command = {"argv": [sys.executable, "-c", "print('x')"], "output_ack": True}
    thread = threading.Thread(target=lambda: result.update(handler.dispatch(1, "exec", command)))
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not events and time.monotonic() < deadline:
            time.sleep(0.01)
        acknowledgement = {"id": 1, "op": "exec_output_ack", "seq": 1}
        os.write(write_end, b'{"op":"keepalive"}\n' + json.dumps(acknowledgement).encode() + b"\n")
        thread.join(timeout=5)
    finally:
        os.close(write_end)
    assert result["data"] == {"exit_code": 0, "timed_out": False}


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the session's requests arrive on a pipe")
@pytest.mark.parametrize("acknowledged", [False, True], ids=["plain", "acknowledged"])
async def test_keepalives_during_a_silent_command_leave_the_session_answering(
    monkeypatch: pytest.MonkeyPatch, acknowledged: bool
) -> None:
    """A relay may close a connection on which the Host has sent nothing for long, as IAP
    does after an hour, while an agent's command sends nothing back either."""
    monkeypatch.setattr(transport_module, "KEEPALIVE_SEC", 0.1)
    transport = StdioTransport([sys.executable, "-I", str(Path(guestd_main.__file__)), "--stdio"])
    sent: list[bytes] = []
    send = transport.send

    async def recording(data: bytes) -> None:
        sent.append(data)
        await send(data)

    monkeypatch.setattr(transport, "send", recording)
    await transport.start()
    client = GuestClient(transport, acknowledge_exec_output=acknowledged)
    try:
        silent = await client.exec([sys.executable, "-c", "import time; time.sleep(.6)"])
        after = await client.exec([sys.executable, "-c", "print('still connected')"])
    finally:
        await transport.close()
    assert silent == (0, "", "", False)
    assert after == (0, "still connected\n", "", False)
    assert sent.count(b'{"op":"keepalive"}\n') >= 3


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the session's requests arrive on a pipe")
async def test_a_command_killed_at_its_deadline_leaves_the_stdio_session_open() -> None:
    """A command that makes its stdin non-blocking, as Node does, and is killed before it
    can restore it must not touch the pipe guestd reads its requests from."""
    transport = StdioTransport([sys.executable, "-I", str(Path(guestd_main.__file__)), "--stdio"])
    await transport.start()
    client = GuestClient(transport)
    try:
        result = await asyncio.wait_for(
            client.exec(
                [sys.executable, "-c", "import os,time; os.set_blocking(0, False); time.sleep(60)"],
                timeout_sec=1,
            ),
            10,
        )
        assert result[3] is True
        # Let guestd wait for its next request, as it does between a Host's commands.
        await asyncio.sleep(0.5)
        assert (await asyncio.wait_for(client.health(), 5))["proto"] >= 2
    finally:
        await client.close()


class FakeTransport:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = list(messages)
        self.read = 0

    async def send(self, line: str) -> None:
        return None

    async def recv(self) -> str:
        self.read += 1
        return json.dumps(self.messages.pop(0))

    async def close(self) -> None:
        return None


class PacedTransport(FakeTransport):
    """Messages that arrive ``gap_sec`` apart, and none after the last; what the Host
    writes is recorded."""

    def __init__(self, messages: list[dict[str, Any]], *, gap_sec: float) -> None:
        super().__init__(messages)
        self.gap_sec = gap_sec
        self.started = time.monotonic()
        self.sent: list[dict[str, Any]] = []

    async def send(self, line: bytes) -> None:  # type: ignore[override]
        self.sent.append(json.loads(line))

    async def recv(self) -> str:
        if not self.messages:
            await asyncio.Event().wait()
        await asyncio.sleep(self.started + self.gap_sec * (self.read + 1) - time.monotonic())
        return await super().recv()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunks", "gap_sec"), [(0, 0.5), (10, 0.05)], ids=["silent guest", "busy guest"]
)
async def test_the_host_writes_a_keepalive_whenever_it_wrote_nothing_for_a_while(
    monkeypatch: pytest.MonkeyPatch, chunks: int, gap_sec: float
) -> None:
    """The Host keeps writing on its own schedule, whatever the guest sends."""
    monkeypatch.setattr(transport_module, "KEEPALIVE_SEC", 0.12)
    transport = PacedTransport(
        [{"id": 1, "event": "chunk", "data": {}}] * chunks + [{"id": 1, "ok": True, "data": {}}],
        gap_sec=gap_sec,
    )
    _, events = await GuestClient(transport).call("health", timeout_sec=5)
    assert len(events) == chunks
    request, *keepalives = transport.sent
    assert request["op"] == "health"
    assert len(keepalives) >= 2
    assert all(line == {"op": "keepalive"} for line in keepalives)


@pytest.mark.asyncio
async def test_keepalives_leave_a_call_its_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transport_module, "KEEPALIVE_SEC", 0.1)
    transport = PacedTransport([], gap_sec=0)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await GuestClient(transport).call("health", timeout_sec=0.35)
    assert 0.3 < time.monotonic() - started < 1
    assert transport.sent[1:] == [{"op": "keepalive"}] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("actions", "expected_timeout"),
    [
        ([{"type": "click"}], 120),
        ([{"type": "wait", "duration_ms": 0}], 120),
        ([{"type": "wait", "duration_ms": None}], 120.5),
        ([{"type": "wait", "duration_ms": 150_000}], 270),
        ([{"type": "wait", "duration_ms": 300_000}], 420),
        (
            [{"type": "wait", "duration_ms": 150_000}, {"type": "wait", "duration_ms": 300_000}],
            570,
        ),
    ],
)
async def test_input_timeout_allows_requested_waits(monkeypatch, actions, expected_timeout):
    timeouts = []
    call = GuestClient.call

    async def observe_timeout(self, op, params=None, *, timeout_sec=None, **kwargs):
        timeouts.append(timeout_sec)
        return await call(self, op, params, timeout_sec=timeout_sec, **kwargs)

    monkeypatch.setattr(GuestClient, "call", observe_timeout)
    transport = FakeTransport([{"id": 1, "ok": True, "data": {"applied": len(actions)}}])
    assert await GuestClient(transport).inject_input(actions) == len(actions)
    assert timeouts == [expected_timeout]


@pytest.mark.asyncio
async def test_long_input_wait_remains_cancellable():
    receiving = asyncio.Event()
    cancelled = asyncio.Event()

    class WaitingTransport(FakeTransport):
        async def recv(self) -> str:
            receiving.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
            raise AssertionError("unreachable")

    task = asyncio.create_task(
        GuestClient(WaitingTransport([])).inject_input([{"type": "wait", "duration_ms": 300_000}])
    )
    await asyncio.wait_for(receiving.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_host_streams_immediately_and_keeps_a_bounded_preview() -> None:
    block = b"x" * (40 * 1024)
    messages = [
        {
            "id": 1,
            "event": "stdout_chunk",
            "data": {"b64": base64.b64encode(block).decode()},
        },
        {
            "id": 1,
            "event": "stdout_chunk",
            "data": {"b64": base64.b64encode(block).decode()},
        },
        {"id": 1, "ok": True, "data": {"exit_code": 0, "timed_out": False}},
    ]
    seen = bytearray()

    async def sink(stream: str, data: bytes) -> None:
        assert stream == "stdout"
        seen.extend(data)

    code, stdout, stderr, timed_out = await GuestClient(FakeTransport(messages)).exec(
        ["demo"], output_sink=sink
    )
    assert code == 0 and not timed_out and not stderr
    assert len(seen) == 80 * 1024
    assert len(stdout.encode()) == 64 * 1024

    broken = FakeTransport([*messages[:1], messages[-1]])

    async def fail(stream: str, data: bytes) -> None:
        raise RuntimeError("disk full")

    with pytest.raises(OutputStreamError, match="disk full"):
        await GuestClient(broken).exec(["demo"], output_sink=fail)
    assert broken.read == 2


@pytest.mark.asyncio
async def test_cancellation_during_output_delivery_reaches_the_provider() -> None:
    transport = FakeTransport(
        [
            {"id": 1, "event": "stdout_chunk", "data": {"b64": "eA=="}},
            {"id": 1, "ok": True, "data": {"exit_code": 0}},
        ]
    )
    delivering = asyncio.Event()

    async def sink(stream: str, data: bytes) -> None:
        delivering.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(GuestClient(transport).exec(["demo"], output_sink=sink))
    await asyncio.wait_for(delivering.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_acknowledged_exec_waits_for_the_sink_and_drains_after_sink_error() -> None:
    sent = []
    delivered = asyncio.Event()
    release = asyncio.Event()

    class RecordingTransport(FakeTransport):
        async def send(self, line: bytes) -> None:
            sent.append(json.loads(line))

    transport = RecordingTransport(
        [
            {"id": 1, "event": "stdout_chunk", "data": {"b64": "eA==", "seq": 1}},
            {"id": 1, "event": "stderr_chunk", "data": {"b64": "eQ==", "seq": 2}},
            {"id": 1, "ok": True, "data": {"exit_code": 0, "timed_out": False}},
        ]
    )

    async def sink(stream: str, data: bytes) -> None:
        delivered.set()
        await release.wait()
        raise RuntimeError("disk full")

    client = GuestClient(transport, acknowledge_exec_output=True)
    task = asyncio.create_task(client.exec(["demo"], output_sink=sink))
    await asyncio.wait_for(delivered.wait(), 1)
    assert sent == [{"id": 1, "op": "exec", "params": {"argv": ["demo"], "output_ack": True}}]
    release.set()
    with pytest.raises(OutputStreamError, match="disk full"):
        await task
    assert sent[1:] == [
        {"id": 1, "op": "exec_output_ack", "seq": 1},
        {"id": 1, "op": "exec_output_ack", "seq": 2},
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Orchard output flow control uses POSIX pipes")
async def test_acknowledged_guest_streams_large_stdout_and_stderr() -> None:
    from pathlib import Path

    from orbit.run.guestd import main as guest_main
    from orbit.run.transport import StdioTransport

    transport = StdioTransport([sys.executable, str(Path(guest_main.__file__)), "--stdio"])
    await transport.start()
    client = GuestClient(transport, acknowledge_exec_output=True)
    seen = {"stdout": bytearray(), "stderr": bytearray()}

    async def sink(stream: str, block: bytes) -> None:
        assert len(block) <= 64 * 1024
        seen[stream].extend(block)

    try:
        result = await asyncio.wait_for(
            client.exec(
                [
                    sys.executable,
                    "-c",
                    "import os; os.write(1,b'x'*1048576); os.write(2,b'y'*131072)",
                ],
                timeout_sec=5,
                output_sink=sink,
            ),
            8,
        )
        assert result[0] == 0 and result[3] is False
        assert seen == {"stdout": b"x" * 1048576, "stderr": b"y" * 131072}
        assert len(result[1]) == len(result[2]) == 64 * 1024
        assert (await client.health())["proto"] >= 2
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Orchard output flow control uses POSIX pipes")
async def test_guest_timeout_interrupts_ack_wait_and_accepts_the_late_ack(tmp_path) -> None:
    import os
    from pathlib import Path

    from orbit.run.guestd import main as guest_main
    from orbit.run.transport import StdioTransport

    transport = StdioTransport([sys.executable, str(Path(guest_main.__file__)), "--stdio"])
    await transport.start()
    pidfile = tmp_path / "child.pid"
    script = (
        f"import os,time,pathlib; pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "print('ready',flush=True); time.sleep(20)"
    )
    try:
        await transport.send(
            json.dumps(
                {
                    "id": 1,
                    "op": "exec",
                    "params": {
                        "argv": [sys.executable, "-c", script],
                        "output_ack": True,
                        "timeout_sec": 0.2,
                    },
                }
            ).encode()
            + b"\n"
        )
        first = json.loads(await asyncio.wait_for(transport.recv(), 2))
        assert first["event"] == "stdout_chunk" and first["data"]["seq"] == 1
        final = json.loads(await asyncio.wait_for(transport.recv(), 2))
        assert final["data"] == {"exit_code": None, "timed_out": True}
        with pytest.raises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)
        await transport.send(b'{"id":1,"op":"exec_output_ack","seq":1}\n')
        await transport.send(b'{"id":2,"op":"health","params":{}}\n')
        healthy = json.loads(await asyncio.wait_for(transport.recv(), 2))
        assert healthy["id"] == 2 and healthy["ok"] is True
    finally:
        await transport.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="Orchard output flow control uses POSIX pipes")
@pytest.mark.parametrize("disconnect", [False, True])
async def test_ack_failure_terminates_the_child_without_an_orphan(tmp_path, disconnect) -> None:
    import os
    from pathlib import Path

    from orbit.core.errors import GuestUnreachableError
    from orbit.run.guestd import main as guest_main
    from orbit.run.transport import StdioTransport

    transport = StdioTransport([sys.executable, str(Path(guest_main.__file__)), "--stdio"])
    await transport.start()
    pidfile = tmp_path / "child.pid"
    script = (
        f"import os,time,pathlib; pathlib.Path({str(pidfile)!r}).write_text(str(os.getpid())); "
        "print('ready',flush=True); time.sleep(20)"
    )
    try:
        await transport.send(
            json.dumps(
                {
                    "id": 1,
                    "op": "exec",
                    "params": {
                        "argv": [sys.executable, "-c", script],
                        "output_ack": True,
                    },
                }
            ).encode()
            + b"\n"
        )
        first = json.loads(await asyncio.wait_for(transport.recv(), 2))
        assert first["data"]["seq"] == 1
        if disconnect:
            await transport.close()
        else:
            await transport.send(b'{"id":1,"op":"exec_output_ack","seq":99}\n')
            error = json.loads(await asyncio.wait_for(transport.recv(), 2))
            assert error["ok"] is False
            with pytest.raises(GuestUnreachableError, match="session closed"):
                await asyncio.wait_for(transport.recv(), 2)
        with pytest.raises(ProcessLookupError):
            os.kill(int(pidfile.read_text()), 0)
    finally:
        await transport.close()


@pytest.mark.asyncio
async def test_acknowledged_output_cancellation_does_not_ack_an_unconsumed_block() -> None:
    sent = []
    delivering = asyncio.Event()

    class RecordingTransport(FakeTransport):
        async def send(self, line: bytes) -> None:
            sent.append(json.loads(line))

    transport = RecordingTransport(
        [
            {"id": 1, "event": "stdout_chunk", "data": {"b64": "eA==", "seq": 1}},
        ]
    )

    async def sink(stream: str, data: bytes) -> None:
        delivering.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(
        GuestClient(transport, acknowledge_exec_output=True).exec(
            ["demo"],
            output_sink=sink,
        )
    )
    await asyncio.wait_for(delivering.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence", [None, 0, 2, True])
async def test_acknowledged_output_rejects_missing_or_wrong_sequence(sequence) -> None:
    from orbit.core.errors import GuestUnreachableError

    transport = FakeTransport(
        [
            {"id": 1, "event": "stdout_chunk", "data": {"b64": "eA==", "seq": sequence}},
        ]
    )
    with pytest.raises(GuestUnreachableError, match="acknowledgement sequence"):
        await GuestClient(transport, acknowledge_exec_output=True).exec(["demo"])


def test_a_stdio_reply_arrives_whole_when_a_pipe_takes_part_of_each_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pipe out of a gVisor sandbox takes at most 64 KiB a write, whatever the
    interpreter's buffering: the reply goes on until its last byte is taken."""
    real_write = os.write

    def short(descriptor: int, data: bytes | memoryview) -> int:
        return real_write(descriptor, bytes(data[: 64 * 1024]))

    monkeypatch.setattr("orbit.run.guestd.main.os.write", short)
    read_end, write_end = os.pipe()
    received = bytearray()

    def drain() -> None:
        while block := os.read(read_end, 1 << 20):
            received.extend(block)

    reader = threading.Thread(target=drain)
    reader.start()
    reply = "x" * (1 << 20) + "\n"
    _Descriptor(write_end).write(reply)
    os.close(write_end)
    reader.join(timeout=10)
    os.close(read_end)
    assert received.decode() == reply


def test_guestd_started_isolated_serves_whatever_python_variables_it_inherits() -> None:
    """Every Provider starts it with ``-I``: a ``PYTHONHOME`` an image sets, which a
    container's exec inherits, would otherwise keep its Python from starting at all."""
    main = Path(guestd_main.__file__)
    inherited = os.environ | {
        "PYTHONHOME": "/nonexistent",
        "PYTHONPATH": "/nonexistent",
        "PYTHONUNBUFFERED": "1",
    }
    request = json.dumps({"id": 1, "op": "health", "params": {}}) + "\n"

    def serve(*flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, *flags, str(main), "--stdio"],
            input=request,
            capture_output=True,
            text=True,
            env=inherited,
            timeout=60,
        )

    assert serve().returncode != 0
    isolated = serve("-I")
    assert json.loads(isolated.stdout.splitlines()[0])["ok"], isolated.stderr
