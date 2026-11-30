"""The Gateway forwards a request as large as its dialect's provider accepts, and refuses,
and records, a larger one."""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from aiohttp import ClientSession, web
from pydantic import ValidationError

from orbit.core.trace import TransportCall, read_jsonl
from orbit.run.gateway import anthropic, gemini, openai_chat_completions, openai_responses
from orbit.run.gateway.server import REQUEST_PATHS, Gateway
from orbit.run.gateway.session import GatewaySession
from orbit.run.recording import EpisodeRecording

pytestmark = pytest.mark.unit

MODULES = {
    "anthropic": anthropic,
    "gemini": gemini,
    "openai-chat-completions": openai_chat_completions,
    "openai-responses": openai_responses,
}
GEMINI_PATH = "/v1beta/models/run-model:generateContent"


class Upstream:
    """Answers every dialect with a minimal completed response, counting what reached it."""

    def __init__(self) -> None:
        self.sizes: list[int] = []
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def start(self) -> None:
        app = web.Application(client_max_size=1024**3)
        for path in (*REQUEST_PATHS.values(), GEMINI_PATH):
            app.router.add_post(path, self._answer)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"  # type: ignore[union-attr]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _answer(self, request: web.Request) -> web.Response:
        self.sizes.append(len(await request.read()))
        return web.json_response({"id": "x", "usage": {}})


@pytest_asyncio.fixture
async def upstream() -> AsyncIterator[Upstream]:
    stub = Upstream()
    await stub.start()
    try:
        yield stub
    finally:
        await stub.stop()


def body(size: int) -> bytes:
    """A request body of exactly ``size`` bytes: one text message padded to fit."""
    empty = json.dumps({"max_tokens": 10, "messages": [{"role": "user", "content": ""}]})
    return empty.replace('""', json.dumps("x" * (size - len(empty)))).encode()


async def post(
    upstream: Upstream, tmp_path: Path, dialect: str, data: Any
) -> tuple[int, dict[str, str], dict[str, Any], list[dict[str, Any]]]:
    """Send ``data`` in ``dialect``; return its status, headers, body and trace calls."""
    gateway = Gateway(api_key="host-key", upstream=upstream.url, dialect=dialect, host="127.0.0.1")
    await gateway.start()
    recording = EpisodeRecording(tmp_path)
    session = gateway.open_session(
        GatewaySession(episode_id="episode", model="run-model"), recording.transport
    )
    path = GEMINI_PATH if dialect == "gemini" else REQUEST_PATHS[dialect]
    headers = {
        "authorization": f"Bearer {session.token}",
        "x-goog-api-key": session.token,
        "content-type": "application/json",
    }
    try:
        async with (
            ClientSession() as client,
            client.post(gateway.base_url + path, data=data, headers=headers) as response,
        ):
            reply = (response.status, dict(response.headers), await response.json())
    finally:
        await gateway.stop()
    calls = read_jsonl(recording.directory / "trace.transport.jsonl").records
    return (*reply, [call for call in calls if call["kind"] == "call"])


@pytest.mark.parametrize("dialect", sorted(MODULES))
async def test_a_body_larger_than_its_dialect_accepts_is_refused_and_recorded(
    upstream: Upstream, tmp_path: Path, dialect: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MODULES[dialect], "MAX_REQUEST_BYTES", 4096)
    sent = body(4097)

    status, headers, reply, calls = await post(upstream, tmp_path, dialect, sent)

    assert status == (400 if dialect == "gemini" else 413)
    assert headers["x-should-retry"] == "false", "a body does not shrink by waiting"
    assert "4097 bytes" in json.dumps(reply)
    assert upstream.sizes == []
    (call,) = calls
    assert (call["disposition"], call["refusal_limit"], call["request_bytes"]) == (
        "refused",
        "request_bytes",
        4097,
    )
    assert call["request_digest"] == "sha256:" + hashlib.sha256(sent).hexdigest()


@pytest.mark.parametrize("dialect", sorted(MODULES))
async def test_a_body_at_its_dialects_ceiling_is_forwarded(
    upstream: Upstream, tmp_path: Path, dialect: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(MODULES[dialect], "MAX_REQUEST_BYTES", 4096)

    status, _, _, calls = await post(upstream, tmp_path, dialect, body(4096))

    assert status == 200
    assert len(upstream.sizes) == 1
    assert [(call["disposition"], call.get("request_bytes")) for call in calls] == [
        ("forwarded", None)
    ]


async def test_a_body_sent_in_chunks_is_measured_to_its_end(
    upstream: Upstream, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A body without a Content-Length is still refused with its whole size."""
    monkeypatch.setattr(openai_responses, "MAX_REQUEST_BYTES", 4096)
    sent = body(20_000)

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(sent), 1000):
            yield sent[start : start + 1000]

    status, _, _, calls = await post(upstream, tmp_path, "openai-responses", chunks())

    assert status == 413
    (call,) = calls
    assert call["request_bytes"] == 20_000
    assert call["request_digest"] == "sha256:" + hashlib.sha256(sent).hexdigest()


async def test_a_request_above_64_mib_reaches_a_provider_that_accepts_it(
    upstream: Upstream, tmp_path: Path
) -> None:
    """OpenAI accepts 512 MB; an agent that sends many images is not stopped at 64 MiB."""
    status, _, _, calls = await post(upstream, tmp_path, "openai-responses", body(65 * 1024**2))

    assert status == 200
    assert upstream.sizes and upstream.sizes[0] > 64 * 1024**2
    assert [call["disposition"] for call in calls] == ["forwarded"]


def test_request_bytes_is_the_size_of_a_body_refused_for_its_size() -> None:
    call = {"episode_id": "e", "call_id": "c", "model": "m", "request_digest": "sha256:0"}
    TransportCall(**call, disposition="refused", refusal_limit="request_bytes", request_bytes=1)
    with pytest.raises(ValidationError):
        TransportCall(**call, disposition="refused", refusal_limit="request_bytes")
    with pytest.raises(ValidationError):
        TransportCall(**call, disposition="forwarded", request_bytes=1)
