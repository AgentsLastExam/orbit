"""A fixture egress uses the episode Gateway to meter calls to a loopback Gemini origin."""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

from orbit.core.trace import read_jsonl
from orbit.run.gateway.gemini import extract_usage
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession, Limits
from orbit.run.recording import EpisodeRecording

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "posix", reason="Host Unix socket"),
]

MODEL = "gemini-4-neon"


async def _forward(socket: Path, origin: TestClient, prompt: str) -> dict[str, Any]:
    """The fixture's only path to the loopback model requires a Gateway permit."""
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    reader, writer = await asyncio.open_unix_connection(socket)

    async def exchange(message: dict[str, Any]) -> dict[str, Any]:
        writer.write(json.dumps(message).encode() + b"\n")
        await writer.drain()
        return json.loads(await reader.readline())

    try:
        permit = await exchange({"model": MODEL, "request_digest": GatewaySession.digest(body)})
        if permit["status"] != "allowed":
            return permit
        async with origin.post(
            f"/v1beta/models/{MODEL}:generateContent",
            data=body,
            headers={"Content-Type": "application/json"},
        ) as response:
            payload = await response.json()
            usage, _ = extract_usage(payload)
            receipt = await exchange(
                {
                    "status": "answered",
                    "http_status": response.status,
                    "usage": asdict(usage),
                    "response_digest": GatewaySession.digest(await response.read()),
                    "provider_response_id": payload["responseId"],
                }
            )
        assert receipt == {"status": "recorded", "call_id": permit["call_id"]}
        return receipt
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.parametrize(
    ("limits", "expected_limit"),
    [
        (Limits(max_model_calls=2), "max_model_calls"),
        (Limits(max_input_tokens=14), "max_input_tokens"),
    ],
)
async def test_egress_applies_the_episode_limit_before_an_auxiliary_call_reaches_the_origin(
    tmp_path: Path, limits: Limits, expected_limit: str
) -> None:
    received = []

    async def generate(request: web.Request) -> web.Response:
        received.append((await request.json())["contents"][0]["parts"][0]["text"])
        return web.json_response(
            {
                "responseId": f"response-{len(received)}",
                "candidates": [{"finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 7,
                    "cachedContentTokenCount": 2,
                    "candidatesTokenCount": 3,
                    "thoughtsTokenCount": 1,
                },
            }
        )

    app = web.Application()
    app.router.add_post(f"/v1beta/models/{MODEL}:generateContent", generate)
    recording = EpisodeRecording(tmp_path)
    gateway = Gateway(host="127.0.0.1", dialect="gemini")
    session = gateway.open_session(
        GatewaySession(episode_id="agy", model=MODEL, limits=limits), recording.transport
    )
    async with TestClient(TestServer(app)) as origin:
        # Unix socket path lengths are bounded independently of pytest's temporary directory.
        with TemporaryDirectory() as directory:
            async with gateway.antigravity_egress(session, Path(directory)) as socket:
                for prompt in ("first turn", "follow-up"):
                    assert (await _forward(socket, origin, prompt))["status"] == "recorded"
                refused = await _forward(socket, origin, "summarize the session")
    gateway.close_session(session)

    assert (refused["status"], refused["limit"]) == ("refused", expected_limit)
    assert received == ["first turn", "follow-up"]
    accounting = session.accounting()
    assert accounting.usage.model_calls == 2
    assert accounting.usage.input_tokens == 14
    assert accounting.usage.cache_read_tokens == 4
    assert accounting.usage.output_tokens == 8
    assert accounting.refusal is not None and accounting.refusal.name == expected_limit
    calls = read_jsonl(tmp_path / "trace.transport.jsonl").records
    assert [c["disposition"] for c in calls] == ["forwarded", "forwarded", "refused"]
    assert [c["provider_response_id"] for c in calls[:2]] == ["response-1", "response-2"]
    assert [(c["input_tokens"], c["output_tokens"]) for c in calls[:2]] == [(7, 4), (7, 4)]
    assert calls[2]["refusal_limit"] == expected_limit


async def test_lost_native_receipt_blocks_an_ordinary_retry_waiting_for_credentials() -> None:
    calls = 0
    preparing_retry = asyncio.Event()
    allow_headers = asyncio.Event()
    route = f"/v1beta/models/{MODEL}:generateContent"

    async def generate(request: web.Request) -> web.Response:
        nonlocal calls
        calls += 1
        return web.json_response({}, status=503 if calls == 1 else 200)

    app = web.Application()
    app.router.add_post(route, generate)
    async with TestServer(app) as origin:

        class Credential:
            upstream = str(origin.make_url("")).rstrip("/")
            upstream_path = route
            dialect = "gemini"
            supports_output_limit = True

            async def headers(self) -> dict[str, str]:
                if calls:
                    preparing_retry.set()
                    await allow_headers.wait()
                return {"x-goog-api-key": "fixture"}

        gateway = Gateway(host="127.0.0.1", subscription=Credential())  # type: ignore[arg-type]
        session = gateway.open_session(GatewaySession(episode_id="agent", model=MODEL))
        url = await gateway.start()
        try:
            with TemporaryDirectory() as directory:
                async with gateway.antigravity_egress(session, Path(directory)) as path:
                    async with ClientSession() as client:
                        ongoing = asyncio.create_task(
                            client.post(
                                url + route, json={}, headers={"x-goog-api-key": session.token}
                            )
                        )
                        try:
                            async with asyncio.timeout(5):
                                await preparing_retry.wait()
                                reader, writer = await asyncio.open_unix_connection(path)
                                try:
                                    admission = {
                                        "model": MODEL,
                                        "request_digest": GatewaySession.digest(b"native"),
                                    }
                                    writer.write(json.dumps(admission).encode() + b"\n")
                                    await writer.drain()
                                    assert (
                                        json.loads(await reader.readline())["status"] == "allowed"
                                    )
                                    writer.write_eof()
                                    await reader.read()
                                    assert session.native_indeterminate
                                finally:
                                    writer.close()
                                    await writer.wait_closed()
                        finally:
                            allow_headers.set()
                        async with await ongoing as denied:
                            assert denied.status == 403
                            assert (await denied.json())["error"]["status"] == "PERMISSION_DENIED"
        finally:
            await gateway.stop()
    assert calls == 1
    assert session.usage.model_calls == 0
