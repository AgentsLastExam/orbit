"""The native egress shares the episode budget and owns no Sandbox access."""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession, Limits

pytestmark = [pytest.mark.unit, pytest.mark.skipif(os.name != "posix", reason="Host Unix socket")]

MODEL = "gemini-4-neon"


@asynccontextmanager
async def peer(path: Path):
    reader, writer = await asyncio.open_unix_connection(path)
    try:

        async def exchange(message):
            writer.write(json.dumps(message).encode() + b"\n")
            await writer.drain()
            return json.loads(await asyncio.wait_for(reader.readline(), timeout=2))

        yield exchange
    finally:
        writer.close()
        await writer.wait_closed()


def registration(gateway, *, calls=1):
    return gateway.open_session(
        GatewaySession(episode_id="work", model=MODEL, limits=Limits(max_model_calls=calls))
    )


def request(body):
    return {"model": MODEL, "request_digest": GatewaySession.digest(body)}


async def test_pending_admission_holds_last_call_and_socket_is_private():
    gateway = Gateway(host="127.0.0.1", dialect="gemini")
    session = registration(gateway)
    with TemporaryDirectory() as directory:
        async with gateway.antigravity_egress(session, Path(directory)) as path:
            assert path.stat().st_mode & 0o777 == 0o600
            assert path.parent.stat().st_mode & 0o777 == 0o700
            async with peer(path) as first, peer(path) as second:
                assert (await first(request(b"first")))["status"] == "allowed"
                with pytest.raises(RuntimeError, match="pending"):
                    session.accounting()
                assert await second(request(b"second")) == {
                    "status": "refused",
                    "limit": "max_model_calls",
                }
                assert (
                    await first(
                        {
                            "status": "answered",
                            "http_status": 200,
                            "usage": {"input_tokens": 7, "output_tokens": 2},
                        }
                    )
                )["status"] == "recorded"
        assert not path.parent.exists()
    assert session.accounting().usage.model_calls == 1


@pytest.mark.parametrize("settlement", [None, {"input_tokens": -1, "output_tokens": 1}])
async def test_missing_or_invalid_usage_revokes_only_affected_session(settlement):
    gateway = Gateway(host="127.0.0.1", dialect="gemini")
    session = registration(gateway)
    other = registration(gateway)
    with TemporaryDirectory() as directory:
        async with gateway.antigravity_egress(session, Path(directory)) as path, peer(path) as send:
            assert (await send(request(b"one")))["status"] == "allowed"
            if settlement is not None:
                response = await send(
                    {"status": "answered", "http_status": 200, "usage": settlement}
                )
                assert response["status"] == "error"
        assert gateway.sessions.resolve(session.token) is None
        with pytest.raises(RuntimeError, match="indeterminate"):
            session.accounting()
        with pytest.raises(RuntimeError, match="indeterminate"):
            session.restore(other.accounting())
        with pytest.raises(ValueError):
            gateway.open_session(session)
        with pytest.raises(ValueError):
            async with gateway.antigravity_egress(session, Path(directory)):
                pytest.fail("a lost receipt must not allow a fresh permit")
        assert gateway.sessions.resolve(other.token) is other


async def test_wrong_model_and_suspended_phase_cannot_spend_a_call():
    gateway = Gateway(host="127.0.0.1", dialect="gemini")
    session = registration(gateway)
    with TemporaryDirectory() as directory:
        async with gateway.antigravity_egress(session, Path(directory)) as path:
            async with peer(path) as send:
                assert (await send({**request(b"one"), "model": "different"}))["status"] == "error"
            session.suspended = True
            async with peer(path) as send:
                assert (await send(request(b"two")))["status"] == "error"
        assert session.accounting().usage.model_calls == 0


@pytest.mark.parametrize(
    ("settlement", "answered", "tokens", "failure"),
    [
        ({"status": "answered", "http_status": 400}, 1, 0, None),
        ({"status": "failed", "http_status": 503}, 0, 0, "server_error"),
        ({"status": "failed", "http_status": 429, "upstream_error": "quota"}, 0, 0, "quota"),
        (
            {
                "status": "failed",
                "http_status": 200,
                "upstream_error": "unreachable",
                "usage": {"input_tokens": 5, "output_tokens": 3},
            },
            0,
            8,
            "unreachable",
        ),
    ],
)
async def test_provider_failure_settles_measured_tokens(settlement, answered, tokens, failure):
    gateway = Gateway(host="127.0.0.1", dialect="gemini")
    session = registration(gateway)
    with TemporaryDirectory() as directory:
        async with gateway.antigravity_egress(session, Path(directory)) as path, peer(path) as send:
            permit = await send(request(b"generation"))
            assert permit["status"] == "allowed"
            assert await send(settlement) == {"status": "recorded", "call_id": permit["call_id"]}
    usage = session.accounting().usage
    assert usage.model_calls == answered
    assert usage.input_tokens + usage.output_tokens == tokens
    assert (session.failure.kind if session.failure else None) == failure
