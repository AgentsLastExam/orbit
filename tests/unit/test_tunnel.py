"""The sandbox tunnel: streams in both directions over one pipe, bounded and contained, and
its pipe over one of guestd's TCP connections."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import socket
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field

import pytest

from orbit.core.errors import ProviderStartError
from orbit.run.guestd.main import Handler, ProtocolError, _Server, _TCPHandler
from orbit.run.guestd.tunnel import CHUNK_BYTES, WINDOW_BYTES, Mux
from orbit.run.providers.tunnel import GatewayTunnel, GuestdEndpoint
from orbit.run.transport import TcpTransport

pytestmark = pytest.mark.unit


@dataclass
class Rig:
    host: Mux
    guest: Mux
    ports: dict[int, int]
    dialed: list[int] = field(default_factory=list)
    listening: dict[int, int] = field(default_factory=dict)


async def _end(sock: socket.socket) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(sock=sock)


@contextlib.asynccontextmanager
async def rig(targets: dict[int, int], *, max_streams: int = 256) -> AsyncIterator[Rig]:
    """A listener (the sandbox) wired to a dialer (the Host) by a socket pair."""
    left, right = socket.socketpair()
    guest_reader, guest_writer = await _end(left)
    host_reader, host_writer = await _end(right)
    state = Rig(host=None, guest=None, ports=targets)  # type: ignore[arg-type]

    async def dial(index: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        state.dialed.append(index)
        return await asyncio.open_connection("127.0.0.1", targets[index])

    state.host = Mux(host_reader, host_writer, dial=dial, max_streams=max_streams)
    state.guest = Mux(guest_reader, guest_writer)
    runners = [asyncio.ensure_future(state.host.run()), asyncio.ensure_future(state.guest.run())]
    servers: list[asyncio.Server] = []

    async def listen(target: int) -> int:
        server = await state.guest.listen(0, target)
        servers.append(server)
        port = server.sockets[0].getsockname()[1]
        state.listening[target] = port
        return port

    state.listen = listen  # type: ignore[attr-defined]
    try:
        yield state
    finally:
        for server in servers:
            server.close()
        for writer in (host_writer, guest_writer):
            writer.close()
        for runner in runners:
            runner.cancel()
        await asyncio.gather(*runners, return_exceptions=True)


async def serve(handler) -> tuple[asyncio.Server, int]:  # type: ignore[no-untyped-def]
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def echo(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    writer.close()


async def test_a_stream_carries_bytes_both_ways() -> None:
    server, port = await serve(echo)
    async with rig({0: port}) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        writer.write(b"hello through the tunnel")
        await writer.drain()
        assert await asyncio.wait_for(reader.readexactly(24), 5) == b"hello through the tunnel"
        writer.close()
    server.close()


async def test_large_transfers_in_both_directions_arrive_intact_under_flow_control() -> None:
    size = 12 * 1024 * 1024
    upload, download = os.urandom(size), os.urandom(size)
    received = bytearray()
    done = asyncio.Event()

    async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async def drain() -> None:
            while data := await reader.read(65536):
                received.extend(data)
                await asyncio.sleep(0)  # a consumer slower than the producer
            done.set()

        reading = asyncio.ensure_future(drain())
        for start in range(0, size, 1 << 20):
            writer.write(download[start : start + (1 << 20)])
            await writer.drain()
        await reading
        writer.close()

    server, port = await serve(target)
    async with rig({0: port}) as r, asyncio.timeout(60):
        local = await r.listen(0)  # type: ignore[attr-defined]
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        got = bytearray()

        async def pull() -> None:
            while len(got) < size:
                got.extend(await reader.read(65536))

        pulling = asyncio.ensure_future(pull())
        for start in range(0, size, 1 << 20):
            writer.write(upload[start : start + (1 << 20)])
            await writer.drain()
        writer.write_eof()
        await asyncio.gather(pulling, done.wait())
        assert hashlib.sha256(got).digest() == hashlib.sha256(download).digest()
        assert hashlib.sha256(received).digest() == hashlib.sha256(upload).digest()
    server.close()


async def test_many_streams_run_at_once_without_mixing_their_bytes() -> None:
    server, port = await serve(echo)
    async with rig({0: port}) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]

        async def one(index: int) -> bool:
            reader, writer = await asyncio.open_connection("127.0.0.1", local)
            payload = os.urandom(200_000) + str(index).encode()
            writer.write(payload)
            await writer.drain()
            echoed = await asyncio.wait_for(reader.readexactly(len(payload)), 30)
            writer.close()
            return echoed == payload

        assert all(await asyncio.gather(*(one(index) for index in range(64))))
    server.close()


async def test_half_close_reaches_the_target_and_the_reply_still_returns() -> None:
    async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.read()  # until the client's EOF
        writer.write(b"reply to " + request)
        await writer.drain()
        writer.close()

    server, port = await serve(target)
    async with rig({0: port}) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        writer.write(b"request")
        writer.write_eof()
        assert await asyncio.wait_for(reader.read(), 5) == b"reply to request"
    server.close()


async def test_a_target_that_cannot_be_dialed_closes_the_local_connection() -> None:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    refused = probe.getsockname()[1]
    probe.close()  # nothing listens here any more
    async with rig({0: refused}) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        writer.write(b"anyone there?")
        assert await asyncio.wait_for(reader.read(), 5) == b""


async def test_the_sandbox_cannot_make_the_host_dial_an_address_it_names() -> None:
    reached: list[bytes] = []

    async def decoy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reached.append(await reader.read(1))
        writer.close()

    server, port = await serve(decoy)
    async with rig({0: port}) as r:
        local = await r.listen(5)  # type: ignore[attr-defined]  # an index the Host never listed
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        writer.write(b"x")
        assert await asyncio.wait_for(reader.read(), 5) == b""
        assert r.dialed == [5]  # asked for, and the Host's own table had no such entry
    assert reached == []
    server.close()


async def test_a_target_that_hangs_up_ends_the_stream() -> None:
    async def hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.close()

    server, port = await serve(hang_up)
    async with rig({0: port}) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]
        reader, _ = await asyncio.open_connection("127.0.0.1", local)
        assert await asyncio.wait_for(reader.read(), 5) == b""
    server.close()


async def test_streams_beyond_the_limit_are_refused() -> None:
    server, port = await serve(echo)
    async with rig({0: port}, max_streams=2) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]
        kept = []
        for _ in range(2):
            reader, writer = await asyncio.open_connection("127.0.0.1", local)
            writer.write(b"ping")
            await asyncio.wait_for(reader.readexactly(4), 5)
            kept.append((reader, writer))
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        writer.write(b"ping")
        assert await asyncio.wait_for(reader.read(), 5) == b""
        for _, held in kept:
            held.close()
    server.close()


async def test_the_pipe_ending_closes_every_stream_and_stops_the_mux() -> None:
    server, port = await serve(echo)
    async with rig({0: port}) as r:
        local = await r.listen(0)  # type: ignore[attr-defined]
        reader, writer = await asyncio.open_connection("127.0.0.1", local)
        writer.write(b"ping")
        await asyncio.wait_for(reader.readexactly(4), 5)
        r.host._writer.close()  # the SSH session dies
        assert await asyncio.wait_for(reader.read(), 5) == b""
        await asyncio.wait_for(r.guest.closed.wait(), 5)
        await asyncio.wait_for(r.host.closed.wait(), 5)
    server.close()


def test_a_window_holds_several_frames() -> None:
    assert WINDOW_BYTES >= 2 * CHUNK_BYTES


# --- over one of guestd's own TCP connections -------------------------------------

TOKEN = "t" * 43


@contextlib.contextmanager
def guestd() -> Iterator[tuple[str, int]]:
    """guestd's TCP server, as a VM runs it, on the loopback."""
    with _Server(("127.0.0.1", 0), _TCPHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address  # type: ignore[misc]
        finally:
            server.shutdown()
            thread.join(timeout=2)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _request(
    address: tuple[str, int], op: str, **params: object
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict[str, object]]:
    """A connection that authenticated and sent ``op``, with guestd's answer to it."""
    reader, writer = await asyncio.open_connection(*address)
    for line in (
        {"id": 1, "op": "auth", "params": {"token": TOKEN}},
        {"id": 2, "op": op, "params": params},
    ):
        writer.write(json.dumps(line).encode() + b"\n")
        await writer.drain()
        reply = json.loads(await asyncio.wait_for(reader.readline(), 10))
    return reader, writer, reply


async def ask(port: int, message: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(message)
    await writer.drain()
    reply = await asyncio.wait_for(reader.read(65536), 10)
    writer.close()
    return reply


async def test_a_guestd_connection_becomes_the_sandbox_end_of_the_tunnel() -> None:
    server, target = await serve(echo)
    sandbox_port = free_port()
    with guestd() as address:
        reader, writer, reply = await _request(address, "tunnel", listen=[[sandbox_port, 0]])
        assert reply == {"id": 2, "ok": True, "data": {}}

        async def dial(index: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            return await asyncio.open_connection("127.0.0.1", [target][index])

        host = Mux(reader, writer, dial=dial)
        running = asyncio.ensure_future(host.run())
        await asyncio.wait_for(host.ready.wait(), 10)
        assert await ask(sandbox_port, b"through guestd") == b"through guestd"

        writer.close()  # the Host leaves: guestd stops listening
        await asyncio.wait_for(running, 10)
        for _ in range(50):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", sandbox_port)) != 0:
                    break
            await asyncio.sleep(0.1)
        else:
            pytest.fail("guestd kept listening after its tunnel ended")
    server.close()


async def test_a_tunnel_names_ports_and_targets_guestd_can_listen_for() -> None:
    with guestd() as address:
        for listen in ([], [[0, 0]], [[7412, 256]], [[7412]], [["7412", 0]], None):
            reader, writer, reply = await _request(address, "tunnel", listen=listen)
            assert reply["ok"] is False and reply["error"]["code"] == "bad_request"  # type: ignore[index]
            # The connection still serves requests.
            writer.write(b'{"id": 3, "op": "health", "params": {}}\n')
            assert json.loads(await asyncio.wait_for(reader.readline(), 10))["ok"] is True
            writer.close()


async def test_a_port_guestd_cannot_listen_on_ends_the_request_and_the_connection() -> None:
    with socket.socket() as taken, guestd() as address:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        free = free_port()
        reader, _, reply = await _request(address, "tunnel", listen=[[free, 0], [port, 1]])
        assert reply["ok"] is False
        assert f"cannot listen on port {port}" in reply["error"]["message"]  # type: ignore[index]
        assert await asyncio.wait_for(reader.read(), 10) == b""
        with socket.socket() as probe:  # and the port it had is given back
            assert probe.connect_ex(("127.0.0.1", free)) != 0


def test_a_tunnel_takes_a_tcp_connection_of_its_own() -> None:
    replies: list[dict[str, object]] = []
    with pytest.raises(ProtocolError, match="TCP connection of its own"):
        Handler(replies.append).dispatch(1, "tunnel", {"listen": [[7412, 0]]})


async def test_the_host_tunnel_runs_over_guestd_and_reconnects_when_its_connection_drops() -> None:
    server, target = await serve(echo)
    sandbox_port = free_port()
    with guestd() as (host, port):
        # The framework's first connection claims guestd, as a Provider's does.
        claimant = TcpTransport(host, port, token=TOKEN)
        await claimant.start(timeout_sec=10)
        tunnel = GatewayTunnel(
            GuestdEndpoint(host, port, TOKEN),
            listeners=[(sandbox_port, 0)],
            targets=[("127.0.0.1", target)],
        )
        await tunnel.start(timeout_sec=30)
        try:
            assert await ask(sandbox_port, b"over guestd") == b"over guestd"

            first = tunnel._pipe
            assert first is not None and first.process is None
            first.writer.transport.abort()  # the forwarded connection drops
            for _ in range(100):
                try:
                    assert await ask(sandbox_port, b"after the drop") == b"after the drop"
                    break
                except (OSError, AssertionError):
                    await asyncio.sleep(0.3)
            else:
                pytest.fail("the tunnel did not come back")
            assert tunnel._pipe is not first
        finally:
            await tunnel.close()
            await claimant.close()
    server.close()


async def test_a_host_tunnel_whose_guestd_cannot_listen_fails_the_start_with_its_reason() -> None:
    with socket.socket() as taken, guestd() as (host, port):
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        tunnel = GatewayTunnel(
            GuestdEndpoint(host, port, TOKEN),
            listeners=[(taken.getsockname()[1], 0)],
            targets=[("127.0.0.1", 1)],
        )
        try:
            with pytest.raises(ProviderStartError, match="cannot listen on port"):
                await tunnel.start(timeout_sec=60)
        finally:
            await tunnel.close()


async def test_a_tunnel_replaces_an_older_one_whose_connection_does_not_end_when_shut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows a receive pending on a connection that is shut down never completes, so
    the older tunnel's own event loop is asked to end it, and its ports are given back."""
    monkeypatch.setattr(socket.socket, "shutdown", lambda self, how: None)
    sandbox_port = free_port()
    with guestd() as address:
        old_reader, old_writer, reply = await _request(
            address, "tunnel", listen=[[sandbox_port, 0]]
        )
        assert reply["ok"] is True
        _, new_writer, reply = await _request(address, "tunnel", listen=[[sandbox_port, 0]])
        assert reply == {"id": 2, "ok": True, "data": {}}
        await asyncio.wait_for(old_reader.read(), 10)
        assert old_reader.at_eof()
        new_writer.close()
        old_writer.close()


async def test_a_tunnel_for_ports_an_older_one_holds_replaces_it() -> None:
    """An IAP connection may be lost without its VM side closing: the Host's next tunnel
    ends the older one, and listens on the ports it held."""
    server, target = await serve(echo)
    sandbox_port, other_port = free_port(), free_port()
    with guestd() as address:
        old_reader, old_writer, reply = await _request(
            address, "tunnel", listen=[[sandbox_port, 0], [other_port, 0]]
        )
        assert reply["ok"] is True
        new_reader, new_writer, reply = await _request(
            address, "tunnel", listen=[[sandbox_port, 0]]
        )
        assert reply == {"id": 2, "ok": True, "data": {}}
        # The older connection was ended, after its READY, and the port it alone held given
        # back.
        await asyncio.wait_for(old_reader.read(), 10)
        assert old_reader.at_eof()
        with socket.socket() as probe:
            assert probe.connect_ex(("127.0.0.1", other_port)) != 0

        async def dial(index: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            return await asyncio.open_connection("127.0.0.1", [target][index])

        host = Mux(new_reader, new_writer, dial=dial)
        running = asyncio.ensure_future(host.run())
        await asyncio.wait_for(host.ready.wait(), 10)
        assert await ask(sandbox_port, b"the newest tunnel") == b"the newest tunnel"
        new_writer.close()
        old_writer.close()
        await asyncio.wait_for(running, 10)
    server.close()


async def test_the_sandbox_end_listens_on_the_loopback_address_it_is_given() -> None:
    """Sandboxes that share a machine's network each take the Gateway's port on an address
    of their own."""
    from orbit.run.guestd.tunnel import open_listeners

    left, right = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=left)
    servers = await open_listeners(Mux(reader, writer), [(0, 0)], "127.0.0.3")
    try:
        assert servers[0].sockets[0].getsockname()[0] == "127.0.0.3"
    finally:
        for server in servers:
            server.close()
        writer.close()
        right.close()


async def test_a_host_tunnel_listens_at_the_sandboxs_own_loopback_address() -> None:
    """Sandboxes that share a machine each take the Gateway's port at an address of their
    own; one that names no loopback address is refused."""
    server, target = await serve(echo)
    sandbox_port = free_port()
    with guestd() as (host, port):
        claimant = TcpTransport(host, port, token=TOKEN)
        await claimant.start(timeout_sec=10)
        tunnel = GatewayTunnel(
            GuestdEndpoint(host, port, TOKEN, bind="127.79.0.1"),
            listeners=[(sandbox_port, 0)],
            targets=[("127.0.0.1", target)],
        )
        await tunnel.start(timeout_sec=30)
        try:
            reader, writer = await asyncio.open_connection("127.79.0.1", sandbox_port)
            writer.write(b"at its own address")
            await writer.drain()
            assert await asyncio.wait_for(reader.read(65536), 10) == b"at its own address"
            writer.close()
            with socket.socket() as probe:
                assert probe.connect_ex(("127.0.0.1", sandbox_port)) != 0
        finally:
            await tunnel.close()
            await claimant.close()
        _, _, reply = await _request(
            (host, port), "tunnel", listen=[[free_port(), 0]], bind="10.0.0.1"
        )
        assert reply["ok"] is False and "loopback" in str(reply["error"])
    server.close()
