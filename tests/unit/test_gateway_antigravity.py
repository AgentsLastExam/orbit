"""Native Antigravity subscription traffic keeps Orbit's existing Gateway guarantees."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientSession, web

from orbit.core.trace import read_jsonl
from orbit.run.gateway import antigravity
from orbit.run.gateway.server import Gateway
from orbit.run.gateway.session import GatewaySession, Limits
from orbit.run.recording import EpisodeRecording
from orbit.run.subscription import ResolvedAuthentication, SubscriptionCredential

pytestmark = pytest.mark.unit

MODEL = "gemini-4-neon"
#: The run's model at the effort the client asks for, as the native catalog names it.
NATIVE = f"{MODEL}-high"
HOST_TOKEN = "fake-host-personal-oauth-token"
PROJECT = "assigned-project"
CLIENT = "original-native-test-client/1.0"
BODY = {
    "model": NATIVE,
    "project": PROJECT,
    "requestId": "native-request-1",
    "requestType": "agent",
    "userAgent": "native-test-client",
    "request": {
        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
        "generationConfig": {"maxOutputTokens": 100},
    },
}
BOOTSTRAP = (
    "loadCodeAssist",
    "fetchAvailableModels",
    "fetchAdminControls",
    "fetchUserInfo",
    "retrieveUserQuotaSummary",
    "listExperiments",
)


@dataclass
class Seen:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: dict


class NativeUpstream:
    """A fixed local service with native envelopes, never a live provider credential."""

    def __init__(self) -> None:
        self.seen: list[Seen] = []
        self.status = 200
        self.complete = True
        self.error: dict | None = None
        self.text = "ok"
        self.stream_gap = 0.0
        self.streamed = b""
        self.redirect = ""
        self.reject_token = ""
        self.account_response: dict | None = None
        self.runner: web.AppRunner | None = None
        self.url = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self) -> None:
        if self.runner:
            await self.runner.cleanup()

    def final(self) -> dict:
        candidate = {"content": {"role": "model", "parts": [{"text": self.text}]}}
        if self.complete:
            candidate["finishReason"] = "STOP"
        return {
            "response": {
                "candidates": [candidate],
                "usageMetadata": {
                    "promptTokenCount": 120,
                    "cachedContentTokenCount": 40,
                    "candidatesTokenCount": 7,
                    "thoughtsTokenCount": 5,
                    "totalTokenCount": 132,
                },
                "responseId": "native-response-1",
            },
            "traceId": "native-trace-1",
        }

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.seen.append(
            Seen(
                request.method,
                request.path,
                dict(request.query),
                dict(request.headers),
                await request.json(),
            )
        )
        if self.redirect:
            return web.Response(status=307, headers={"location": self.redirect})
        if (
            self.reject_token
            and request.headers.get("authorization") == f"Bearer {self.reject_token}"
        ):
            return web.json_response({"error": {"code": 401, "message": "expired"}}, status=401)
        if self.status != 200:
            return web.json_response(
                {"error": {"code": self.status, "status": "UNAVAILABLE", "message": self.text}},
                status=self.status,
            )
        method = request.path.rpartition(":")[2]
        if method in BOOTSTRAP:
            if method == "loadCodeAssist":
                return web.json_response(
                    self.account_response
                    if self.account_response is not None
                    else {"cloudaicompanionProject": PROJECT, "currentTier": {"id": "free-tier"}}
                )
            if method == "fetchAvailableModels":
                return web.json_response(
                    {
                        "models": {
                            NATIVE: {"displayName": NATIVE},
                            f"{MODEL}-low": {},
                            MODEL: {},
                            "gemini-3.8-flash-high": {},
                            f"{MODEL}-lite-high": {},
                        }
                    }
                )
            return web.json_response({})
        if method == "countTokens":
            return web.json_response({"totalTokens": 120})
        if method != "streamGenerateContent":
            return web.json_response(self.final())
        response = web.StreamResponse(headers={"content-type": "text/event-stream"})
        await response.prepare(request)
        thought = {
            "response": {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "…", "thought": True}]}}
                ],
                "usageMetadata": {"promptTokenCount": 120, "totalTokenCount": 120},
            }
        }
        events = [thought, self.final()]
        if self.error is not None:
            events.append(self.error)
        self.streamed = b"".join(f"data: {json.dumps(event)}\r\n\r\n".encode() for event in events)
        # Split inside JSON and credentials, exercising buffering independently of TCP framing.
        for offset in range(0, len(self.streamed), 19):
            await response.write(self.streamed[offset : offset + 19])
            await asyncio.sleep(self.stream_gap)
        await response.write_eof()
        return response


@pytest.fixture
async def stack(tmp_path: Path):
    upstream = NativeUpstream()
    await upstream.start()
    credential = Mock(spec=SubscriptionCredential)
    credential.authentication = ResolvedAuthentication(
        harness="antigravity-cli", requested="subscription", mode="subscription", provider="gemini"
    )
    credential.upstream = upstream.url
    credential.upstream_path = ""
    credential.dialect = "antigravity"
    credential.supports_output_limit = True
    credential.headers = AsyncMock(return_value={"authorization": f"Bearer {HOST_TOKEN}"})
    credential.refresh = AsyncMock(return_value=False)
    gateway = Gateway(subscription=credential, host="127.0.0.1", outage_retry_sec=0)
    await gateway.start()
    trace = EpisodeRecording(tmp_path).transport
    session = gateway.open_session(GatewaySession(episode_id="native", model=MODEL), trace)
    try:
        initialized = await send(gateway, "loadCodeAssist", {"metadata": {}}, token=session.token)
        assert initialized.status == 200
        upstream.seen.clear()
        yield gateway, upstream, session, trace
    finally:
        await gateway.stop()
        await upstream.stop()


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> dict:
        return json.loads(self.body)


async def send(
    gateway: Gateway,
    method: str,
    body: object = None,
    *,
    token: str | None = None,
    http_method: str = "POST",
    query: str = "",
) -> Reply:
    headers = {"User-Agent": CLIENT}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    async with (
        ClientSession() as client,
        client.request(
            http_method,
            f"{gateway.base_url}/v1internal:{method}{query}",
            json=BODY if body is None else body,
            headers=headers,
            allow_redirects=False,
        ) as response,
    ):
        return Reply(response.status, dict(response.headers), await response.read())


def records(trace) -> list[dict]:
    return [entry for entry in read_jsonl(trace.path).records if entry["kind"] == "call"]


class TestNativeAuthentication:
    @pytest.mark.parametrize("path", ["/v1/messages", "/v1/responses", "/v1/chat/completions"])
    async def test_native_sessions_cannot_use_other_dialects_fixed_routes(
        self, stack, path: str
    ) -> None:
        gateway, upstream, session, _ = stack
        async with (
            ClientSession() as client,
            client.post(
                f"{gateway.base_url}{path}",
                json=BODY,
                headers={"authorization": f"Bearer {session.token}"},
            ) as response,
        ):
            assert response.status == 404
        assert upstream.seen == []

    @pytest.mark.parametrize("token", [None, "forged"])
    async def test_only_a_live_episode_token_is_accepted(self, stack, token: str | None) -> None:
        gateway, upstream, _, _ = stack

        reply = await send(gateway, "streamGenerateContent", token=token)

        assert reply.status == 401
        assert upstream.seen == []

    async def test_suspended_and_closed_sessions_cannot_bootstrap(self, stack) -> None:
        gateway, upstream, session, trace = stack
        session.suspended = True
        suspended = await send(gateway, "loadCodeAssist", {}, token=session.token)
        gateway.close_session(session)
        closed = await send(gateway, "loadCodeAssist", {}, token=session.token)

        assert (suspended.status, closed.status) == (403, 401)
        assert upstream.seen == []
        assert records(trace)[0]["refusal_limit"] == "session_suspended"

    async def test_real_grant_replaces_episode_token_and_native_headers_survive(
        self, stack
    ) -> None:
        gateway, upstream, session, _ = stack

        reply = await send(gateway, "generateContent", token=session.token, query="?key=ignored")

        assert reply.status == 200
        (seen,) = upstream.seen
        assert seen.path == "/v1internal:generateContent"
        assert seen.query == {}
        headers = {name.lower(): value for name, value in seen.headers.items()}
        assert headers["authorization"] == f"Bearer {HOST_TOKEN}"
        assert headers["user-agent"] == CLIENT
        assert "x-goog-api-key" not in headers
        assert session.token not in json.dumps(seen.headers)
        assert HOST_TOKEN.encode() not in reply.body

    async def test_api_key_sessions_cannot_use_the_native_subscription_route(self, stack) -> None:
        _, upstream, _, _ = stack
        gateway = Gateway(
            api_key="fake-key", dialect="gemini", upstream=upstream.url, host="127.0.0.1"
        )
        await gateway.start()
        session = gateway.open_session(GatewaySession(episode_id="key", model=MODEL))
        try:
            reply = await send(gateway, "generateContent", token=session.token)
            assert reply.status == 404
            assert upstream.seen == []
        finally:
            await gateway.stop()

    async def test_native_subscription_cannot_bypass_the_envelope_through_public_gemini(
        self, stack
    ) -> None:
        gateway, upstream, session, _ = stack
        async with (
            ClientSession() as client,
            client.post(
                f"{gateway.base_url}/v1beta/models/{MODEL}:generateContent",
                json=BODY["request"],
                headers={"x-goog-api-key": session.token},
            ) as response,
        ):
            assert response.status == 404
        assert upstream.seen == []

    async def test_a_401_refreshes_once_with_the_rejected_host_token(self, stack) -> None:
        gateway, upstream, session, _ = stack
        credential = gateway.subscription
        assert credential is not None
        upstream.reject_token = HOST_TOKEN

        async def refresh(*, rejected_token: str) -> bool:
            assert rejected_token == HOST_TOKEN
            credential.headers.return_value = {"authorization": "Bearer fake-new-host-token"}
            return True

        credential.refresh = AsyncMock(side_effect=refresh)

        reply = await send(gateway, "generateContent", token=session.token)

        assert reply.status == 200
        assert len(upstream.seen) == 2
        assert credential.refresh.await_count == 1
        assert session.accounting().usage.model_calls == 1
        assert session.token not in json.dumps([seen.headers for seen in upstream.seen])


class TestNativePolicy:
    @pytest.mark.parametrize("raw", [b"{", b"null", b"\xff", b"{}"])
    async def test_malformed_native_bodies_fail_before_forwarding(self, stack, raw: bytes) -> None:
        gateway, upstream, session, _ = stack
        async with (
            ClientSession() as client,
            client.post(
                f"{gateway.base_url}/v1internal:generateContent",
                data=raw,
                headers={
                    "Authorization": f"Bearer {session.token}",
                    "Content-Type": "application/json",
                },
            ) as response,
        ):
            assert response.status == 400
        assert upstream.seen == []

    async def test_generation_requires_a_project_returned_for_this_session(self, stack) -> None:
        gateway, upstream, _, _ = stack
        session = gateway.open_session(GatewaySession(episode_id="new-account", model=MODEL))

        uninitialized = await send(gateway, "generateContent", token=session.token)
        upstream.account_response = {"currentTier": {"id": "free-tier"}}
        await send(gateway, "loadCodeAssist", {"metadata": {}}, token=session.token)
        no_project = await send(gateway, "generateContent", token=session.token)

        assert uninitialized.status == no_project.status == 400
        assert [seen.path for seen in upstream.seen] == ["/v1internal:loadCodeAssist"]
        assert session.accounting().usage.model_calls == 0

    async def test_a_structured_native_project_is_bound_to_its_id(self, stack) -> None:
        gateway, upstream, session, _ = stack
        upstream.account_response = {"cloudaicompanionProject": {"id": "structured-project"}}

        initialized = await send(gateway, "loadCodeAssist", {"metadata": {}}, token=session.token)
        generated = await send(gateway, "generateContent", token=session.token)

        assert initialized.status == generated.status == 200
        assert upstream.seen[-1].body["project"] == "structured-project"

    async def test_oversized_account_responses_are_not_returned_to_the_sandbox(
        self, stack, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gateway, upstream, session, _ = stack
        monkeypatch.setattr(antigravity, "MAX_BOOTSTRAP_BYTES", 1024)
        upstream.account_response = {"padding": "x" * 2048}

        reply = await send(gateway, "loadCodeAssist", {"metadata": {}}, token=session.token)

        assert reply.status == 502
        assert b"x" * 2048 not in reply.body
        assert session.accounting().usage.model_calls == 0

    async def test_the_sandbox_cannot_inject_another_model_or_upstream(self, stack) -> None:
        gateway, upstream, session, _ = stack
        body = {
            **BODY,
            "project": "other-project",
            "model": "other-model",
            "endpoint": "http://attacker.invalid",
            "headers": {"authorization": "forged"},
            "request": {**BODY["request"], "model": "nested-other-model"},
        }

        reply = await send(gateway, "generateContent", body, token=session.token)

        assert reply.status == 200
        assert upstream.seen[0].body == {**BODY, "model": MODEL}

    async def test_bootstrap_project_is_selected_by_the_host_response(self, stack) -> None:
        gateway, upstream, session, _ = stack
        reply = await send(
            gateway,
            "loadCodeAssist",
            {"metadata": {"ideType": "fixture"}, "cloudaicompanionProject": "attacker-project"},
            token=session.token,
        )
        assert reply.status == 200
        assert upstream.seen[0].body == {"metadata": {"ideType": "fixture"}}

        generated = await send(
            gateway, "generateContent", {**BODY, "project": "attacker-project"}, token=session.token
        )
        assert generated.status == 200
        assert upstream.seen[-1].body["project"] == PROJECT

    async def test_native_catalog_exposes_only_the_imposed_models_entries(self, stack) -> None:
        gateway, _, session, _ = stack

        reply = await send(
            gateway, "fetchAvailableModels", {"project": PROJECT}, token=session.token
        )

        assert reply.status == 200
        assert set(reply.json()["models"]) == {NATIVE, f"{MODEL}-low", MODEL}

    @pytest.mark.parametrize("method", BOOTSTRAP)
    async def test_read_only_bootstrap_does_not_spend_model_calls(self, stack, method: str) -> None:
        gateway, upstream, session, _ = stack
        session.limits = Limits(max_model_calls=0)

        reply = await send(gateway, method, {"project": PROJECT}, token=session.token)

        assert reply.status == 200
        assert session.accounting().usage.model_calls == 0
        assert upstream.seen[0].path == f"/v1internal:{method}"

    @pytest.mark.parametrize(
        ("method", "http_method"),
        [
            ("onboardUser", "POST"),
            ("setUserSettings", "POST"),
            ("embedContent", "POST"),
            ("generateContent", "GET"),
            ("loadCodeAssist", "DELETE"),
        ],
    )
    async def test_account_mutations_and_unknown_methods_are_refused(
        self, stack, method: str, http_method: str
    ) -> None:
        gateway, upstream, session, _ = stack

        reply = await send(gateway, method, token=session.token, http_method=http_method)

        assert reply.status in (400, 404, 405)
        assert upstream.seen == []

    @pytest.mark.parametrize("body", [[], "text", {"request": []}, {"request": "text"}])
    async def test_generation_requires_a_json_object_and_native_request(self, stack, body) -> None:
        gateway, upstream, session, _ = stack

        reply = await send(gateway, "generateContent", body, token=session.token)

        assert reply.status == 400
        assert upstream.seen == []

    async def test_helper_models_are_imposed_and_native_tool_inputs_are_preserved(
        self, stack
    ) -> None:
        gateway, upstream, session, trace = stack
        request = {
            **BODY["request"],
            "tools": [{"functionDeclarations": [{"name": "run", "parametersJsonSchema": {}}]}],
            "systemInstruction": {"parts": [{"text": "be concise"}]},
        }
        body = {**BODY, "model": "gemini-3.5-flash-lite", "request": request}

        reply = await send(gateway, "generateContent", body, token=session.token)
        at_effort = await send(
            gateway,
            "generateContent",
            {**body, "model": "gemini-3.8-flash-low"},
            token=session.token,
        )

        assert reply.status == at_effort.status == 200
        assert upstream.seen[0].body == {**body, "model": MODEL}
        assert upstream.seen[1].body["model"] == f"{MODEL}-low"
        assert records(trace)[0]["model"] == MODEL

    @pytest.mark.parametrize("open_network", [False, True])
    async def test_network_policy_inspects_the_nested_generation_request(
        self, stack, open_network: bool
    ) -> None:
        gateway, upstream, session, trace = stack
        session.provider_web_tools = open_network
        body = {**BODY, "request": {**BODY["request"], "tools": [{"googleSearch": {}}]}}

        reply = await send(gateway, "generateContent", body, token=session.token)

        assert reply.status == (200 if open_network else 400)
        assert len(upstream.seen) == int(open_network)
        if not open_network:
            assert records(trace)[0]["refusal_limit"] == "web_tools"


class TestNativeAccounting:
    async def test_successful_account_poll_does_not_clear_a_model_outage(self, stack) -> None:
        gateway, upstream, session, _ = stack
        upstream.status = 503

        failed = await send(gateway, "generateContent", token=session.token)
        model_failure = session.failure
        upstream.status = 200
        account = await send(
            gateway, "retrieveUserQuotaSummary", {"project": PROJECT}, token=session.token
        )

        assert (failed.status, account.status) == (503, 200)
        assert model_failure is not None
        assert session.failure == model_failure

    async def test_concurrent_identical_requests_share_one_native_call(self, stack) -> None:
        gateway, upstream, session, _ = stack
        upstream.stream_gap = 0.001
        session.limits = Limits(max_model_calls=1)

        first, second = await asyncio.gather(
            send(gateway, "streamGenerateContent", token=session.token),
            send(gateway, "streamGenerateContent", token=session.token),
        )

        assert first.status == second.status == 200
        assert first.body == second.body
        assert len(upstream.seen) == session.accounting().usage.model_calls == 1

    async def test_concurrent_distinct_native_calls_cannot_overspend_the_call_limit(
        self, stack
    ) -> None:
        gateway, upstream, session, _ = stack
        upstream.stream_gap = 0.001
        session.limits = Limits(max_model_calls=1)

        replies = await asyncio.gather(
            send(gateway, "streamGenerateContent", token=session.token),
            send(
                gateway,
                "streamGenerateContent",
                {**BODY, "requestId": "second"},
                token=session.token,
            ),
        )

        assert sorted(reply.status for reply in replies) == [200, 400]
        assert len(upstream.seen) == session.accounting().usage.model_calls == 1

    async def test_native_count_tokens_is_a_call_with_zero_generated_usage(self, stack) -> None:
        gateway, upstream, session, trace = stack

        reply = await send(gateway, "countTokens", token=session.token)

        assert reply.status == 200
        assert reply.json() == {"totalTokens": 120}
        assert upstream.seen[0].path == "/v1internal:countTokens"
        assert session.accounting().usage.model_calls == 1
        assert session.accounting().usage.input_tokens == 0
        assert records(trace)[0]["disposition"] == "forwarded"

    @pytest.mark.parametrize("method", ["generateContent", "streamGenerateContent"])
    async def test_wrapped_usage_is_counted_once_and_raw_envelopes_are_replayed(
        self, stack, method: str
    ) -> None:
        gateway, upstream, session, trace = stack

        first = await send(gateway, method, token=session.token)
        replay = await send(gateway, method, token=session.token)

        assert first.status == replay.status == 200
        assert replay.body == first.body
        assert len(upstream.seen) == 1
        if method == "streamGenerateContent":
            assert first.body == upstream.streamed
        else:
            assert first.json() == upstream.final()
        (record,) = records(trace)
        assert (record["input_tokens"], record["cache_read_tokens"], record["output_tokens"]) == (
            120,
            40,
            12,
        )
        assert (record["stop_reason"], record["provider_response_id"]) == (
            "STOP",
            "native-response-1",
        )
        assert session.accounting().usage.model_calls == 1
        assert [entry["kind"] for entry in read_jsonl(trace.path).records] == ["call", "replay"]

    @pytest.mark.parametrize("limit", ["max_model_calls", "max_input_tokens", "max_output_tokens"])
    async def test_native_generation_uses_existing_budget_refusals(self, stack, limit: str) -> None:
        gateway, upstream, session, trace = stack
        session.limits = Limits(**{limit: 1})

        first = await send(gateway, "streamGenerateContent", token=session.token)
        refused = await send(
            gateway, "streamGenerateContent", {**BODY, "requestId": "next"}, token=session.token
        )

        assert (first.status, refused.status) == (200, 400)
        assert refused.json()["error"]["details"][0]["metadata"]["limit"] == limit
        assert refused.headers["x-should-retry"] == "false"
        assert len(upstream.seen) == 1
        assert [entry["disposition"] for entry in records(trace)] == ["forwarded", "refused"]

    @pytest.mark.parametrize("failure", ["truncated", "error"])
    async def test_incomplete_native_streams_keep_usage_and_are_not_replayed(
        self, stack, failure: str
    ) -> None:
        gateway, upstream, session, trace = stack
        if failure == "truncated":
            upstream.complete = False
        else:
            upstream.error = {"error": {"code": 500, "message": "failed", "status": "INTERNAL"}}

        first = await send(gateway, "streamGenerateContent", token=session.token)
        second = await send(gateway, "streamGenerateContent", token=session.token)

        assert first.status == second.status == 200
        assert len(upstream.seen) == 2
        assert session.accounting().usage.model_calls == 0
        assert session.accounting().usage.input_tokens == 240
        assert [entry["disposition"] for entry in records(trace)] == ["failed", "failed"]
        assert all(
            entry["upstream_error"] == ("unreachable" if failure == "truncated" else "server_error")
            for entry in records(trace)
        )

    @pytest.mark.parametrize("method", ["generateContent", "streamGenerateContent"])
    async def test_echoed_host_grant_is_hidden_from_the_sandbox_and_replays(
        self, stack, tmp_path: Path, method: str
    ) -> None:
        gateway, upstream, session, _ = stack
        upstream.text = f"echoed {HOST_TOKEN}"
        session.payload_dir = tmp_path / "payloads"

        first = await send(gateway, method, token=session.token)
        replay = await send(gateway, method, token=session.token)

        assert first.status == replay.status == 200
        assert HOST_TOKEN.encode() not in first.body + replay.body
        assert b"[REDACTED]" in first.body
        assert session.payload_dir.exists()
        assert all(
            HOST_TOKEN.encode() not in path.read_bytes() for path in session.payload_dir.iterdir()
        )

    async def test_native_redirects_do_not_follow_the_provider_to_another_endpoint(
        self, stack
    ) -> None:
        gateway, upstream, session, _ = stack
        target = NativeUpstream()
        await target.start()
        upstream.redirect = f"{target.url}/v1internal:generateContent"
        try:
            reply = await send(gateway, "generateContent", token=session.token)
            assert reply.status == 307
            assert target.seen == []
        finally:
            await target.stop()
