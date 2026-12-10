"""Host-only admission and settlement for an authorized native Antigravity model egress.

One Unix connection represents one logical model call. The peer is trusted to apply
the session's model, request policy and per-request limits, handle replay before
admission, and report the provider's usage. Possession of the socket grants this
authority. Never expose it to Work, or use an agent's own usage events as settlement.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

from orbit.core.trace import UpstreamError
from orbit.run.gateway.session import CallUsage, GatewaySession, LimitReached

_DIGEST = re.compile(r"[0-9a-f]{64}")
_PROVIDER_ID = re.compile(r"[A-Za-z0-9_.:/=+\-]{1,256}")
_USAGE = {"input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"}


async def _read(reader: asyncio.StreamReader) -> dict[str, Any]:
    raw = await reader.readline()
    if not raw.endswith(b"\n"):
        raise ValueError("incomplete frame")
    result = json.loads(raw.decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("invalid frame")
    return result


async def _reply(writer: asyncio.StreamWriter, **fields: str) -> None:
    writer.write(json.dumps(fields).encode() + b"\n")
    await writer.drain()


def _digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _usage(value: object) -> CallUsage:
    if (
        not isinstance(value, dict)
        or not {"input_tokens", "output_tokens"} <= value.keys() <= _USAGE
        or any(type(n) is not int or not 0 <= n <= 2**63 - 1 for n in value.values())
    ):
        raise ValueError("invalid usage")
    usage = CallUsage(**value)
    if usage.cache_read_tokens + usage.cache_write_tokens > usage.input_tokens:
        raise ValueError("invalid cache usage")
    return usage


@dataclass(frozen=True)
class _Outcome:
    status: int
    usage: CallUsage
    failure: UpstreamError | None
    response_digest: str | None
    provider_response_id: str | None


class AntigravityEgress:
    """Serve a trusted peer for one session's lifetime or a shorter managed scope."""

    def __init__(
        self,
        session: GatewaySession,
        resolve: Callable[[str], GatewaySession | None],
        revoke: Callable[[], None],
        record: Callable[..., None],
        failure_kind: Callable[[int, dict[str, Any], bool], UpstreamError | None],
    ) -> None:
        self.session = session
        self.resolve = resolve
        self.revoke = revoke
        self.record = record
        self.failure_kind = failure_kind
        self.server: asyncio.Server | None = None
        self.clients: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        self.closed = False

    async def start(self, path: Path) -> None:
        self.server = await asyncio.start_unix_server(
            self._accept, path=path, limit=4096, start_serving=False
        )
        os.chmod(path, 0o600)
        if not self.closed:
            await self.server.start_serving()

    def close(self) -> None:
        self.closed = True
        if self.server is not None:
            self.server.close()
        for writer in self.clients.values():
            writer.close()

    async def wait_closed(self) -> None:
        self.close()
        if self.server is not None:
            await self.server.wait_closed()
        if self.clients:
            await asyncio.gather(*tuple(self.clients), return_exceptions=True)

    def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.closed:
            writer.close()
            return
        task = asyncio.create_task(self._handle(reader, writer))
        self.clients[task] = writer
        task.add_done_callback(self.clients.pop)

    def _active(self) -> bool:
        return not self.closed and self.resolve(self.session.token) is self.session

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(10):
                request = await _read(reader)
            if not self._active():
                await _reply(writer, status="error", reason="inactive_session")
            elif (
                set(request) != {"model", "request_digest"}
                or request["model"] != self.session.model
                or not _digest(request["request_digest"])
            ):
                raise ValueError("invalid admission")
            else:
                await self._admit(reader, writer, request["request_digest"])
        except (OSError, ValueError, RecursionError):
            with contextlib.suppress(OSError):
                await _reply(writer, status="error", reason="invalid_exchange")
        finally:
            writer.close()

    async def _admit(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, digest: str
    ) -> None:
        session = self.session
        call_id = f"call_{uuid.uuid4().hex}"
        try:
            reservation = await session.reserve(native=True)
        except LimitReached as limit:
            session.refusal = session.refusal or limit
            self.record(session, request_digest=digest, call_id=call_id, refused=limit.limit)
            await _reply(writer, status="refused", limit=limit.limit)
            return
        if not self._active():
            await session.commit(reservation, answered=False)
            await _reply(writer, status="error", reason="inactive_session")
            return

        loop = asyncio.get_running_loop()
        started = loop.time()
        settled = False
        try:
            await _reply(writer, status="allowed", call_id=call_id)
            async with asyncio.timeout(1800):
                result = self._settlement(await _read(reader))
            failed = result.status >= 400 or result.failure is not None
            self.record(
                session,
                call_id=call_id,
                request_digest=digest,
                latency_ms=round((loop.time() - started) * 1000),
                usage=result.usage,
                disposition="failed" if failed else "forwarded",
                upstream_status=result.status if failed else None,
                upstream_error=result.failure,
                response_digest=result.response_digest,
                provider_response_id=result.provider_response_id,
            )
            await session.commit(reservation, result.usage, answered=result.failure is None)
            settled = True
            if not session.native_indeterminate:
                if result.failure is None:
                    session.upstream_answered()
                else:
                    reached = None if result.failure == "unreachable" else result.status
                    session.upstream_failed(result.failure, reached, loop.time())
        finally:
            if not settled:
                # Admission may already have reached the peer. No token count or successful
                # model call can be inferred in this case, and the remaining budget is unknown.
                self.revoke()
                session.upstream_failed("unreachable", None, loop.time())
                try:
                    self.record(
                        session,
                        call_id=call_id,
                        request_digest=digest,
                        disposition="failed",
                        upstream_error="unreachable",
                        latency_ms=round((loop.time() - started) * 1000),
                    )
                finally:
                    await session.commit(reservation, answered=False)
        await _reply(writer, status="recorded", call_id=call_id)

    def _settlement(self, result: dict[str, Any]) -> _Outcome:
        if not result.keys() <= {
            "status",
            "http_status",
            "upstream_error",
            "usage",
            "response_digest",
            "provider_response_id",
        }:
            raise ValueError("unknown settlement field")
        status = result.get("http_status")
        if type(status) is not int or not (200 <= status < 300 or 400 <= status <= 599):
            raise ValueError("invalid terminal HTTP status")
        digest = result.get("response_digest")
        response_id = result.get("provider_response_id")
        if "response_digest" in result and not _digest(digest):
            raise ValueError("invalid response digest")
        if "provider_response_id" in result and (
            not isinstance(response_id, str)
            or not _PROVIDER_ID.fullmatch(response_id)
            or any(
                secret and secret in response_id
                for secret in (self.session.token, *self.session.redacted)
            )
        ):
            raise ValueError("invalid provider response ID")
        failure = self.failure_kind(status, {}, False) if status >= 400 else None
        if "upstream_error" in result:
            kind = result["upstream_error"]
            if kind not in get_args(UpstreamError) or (
                400 <= status < 500 and status != 429 and kind != "quota"
            ):
                raise ValueError("invalid upstream failure")
            failure = kind
        if result.get("status") != ("answered" if failure is None else "failed"):
            raise ValueError("inconsistent settlement")
        usage = _usage(result["usage"]) if "usage" in result else None
        if usage is None and 200 <= status < 300:
            raise ValueError("missing usage")
        return _Outcome(status, usage or CallUsage(), failure, digest, response_id)
