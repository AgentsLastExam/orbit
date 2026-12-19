"""Screenshot policies using the Host Gateway and Orbit's stepwise desktop."""

from __future__ import annotations

import json
from typing import Literal

import aiohttp
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from orbit.core.env import TaskEnv
from orbit.core.errors import AgentError, ConfigError
from orbit.core.harness import HarnessSession, PolicyHarness
from orbit.core.taskspec import OperatingSystem
from orbit.run.recording import Redactor

from .._diagnostics import error_text
from .anthropic import Messages
from .chat import Chat, Family
from .common import Body
from .gemini import Gemini
from .openai import Responses


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    max_tokens: int = Field(default=2048, gt=0, strict=True)
    tools: Literal["native", "functions"] | None = None
    family: Family | None = None


async def ask(
    http: aiohttp.ClientSession, session: HarnessSession, path: str, payload: Body
) -> Body:
    headers = {"authorization": "Bearer " + session.token}
    if path == "/v1/messages":
        headers["anthropic-version"] = "2023-06-01"
    elif path.startswith("/v1beta/"):
        headers = {"x-goog-api-key": session.token}
    try:
        async with http.post(
            session.gateway_url.rstrip("/") + path,
            headers=headers,
            json=payload,
            allow_redirects=False,
        ) as response:
            body = await response.read()
            status = response.status
    except (aiohttp.ClientError, TimeoutError) as exc:
        raise AgentError("computer-use Gateway request failed") from exc
    try:
        reply = json.loads(body)
    except (ValueError, UnicodeError) as exc:
        raise AgentError(f"invalid model JSON (HTTP {status})") from exc
    if not isinstance(reply, dict):
        raise AgentError("computer-use response is not an object")
    if status != 200 or reply.get("type") == "error" or reply.get("error"):
        detail = Redactor((session.token,))(error_text(reply))[:1600]
        raise AgentError(f"computer-use model failed (HTTP {status}): {detail}")
    return reply


class ComputerUseHarness(PolicyHarness):
    name = "computer-use"
    supported_os = (OperatingSystem.LINUX, OperatingSystem.WINDOWS, OperatingSystem.MACOS)

    def __init__(
        self,
        model: str = "claude-opus-4-8",
        *,
        dialect: str = "anthropic",
        settings: Body | None = None,
    ):
        self.model = model
        self.dialect = dialect
        try:
            self.settings = Settings.model_validate(settings or {})
        except ValidationError as exc:
            raise ConfigError("invalid computer-use settings: " + str(exc)) from exc
        if dialect not in ("anthropic", "gemini", "openai-responses", "openai-chat-completions"):
            raise ConfigError("unsupported computer-use Gateway dialect")
        if (dialect == "openai-chat-completions") != bool(self.settings.family):
            raise ConfigError("choose computer-use family exactly for openai-chat-completions")
        if self.settings.tools and dialect != "openai-responses":
            raise ConfigError("computer-use tools selection requires openai-responses")

    def version(self) -> str:
        return "1"

    def integrity(self) -> str:
        return f"builtin:{self.name}:{self.version()}"

    def conversation(self) -> Messages | Gemini | Responses | Chat:
        limit = self.settings.max_tokens
        if self.settings.family:
            return Chat(self.model, limit, self.settings.family)
        if self.dialect == "anthropic":
            return Messages(self.model, limit)
        if self.dialect == "gemini":
            return Gemini(self.model, limit)
        return Responses(self.model, limit, native=self.settings.tools != "functions")

    async def rollout(self, env: TaskEnv, session: HarnessSession) -> str | None:
        chat = self.conversation()
        observation = await env.reset(screenshot=chat.automatic)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as http:
            while True:
                reply = await ask(http, session, chat.path, chat.request(observation))
                try:
                    decision = chat.parse(reply)
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    IndexError,
                    AttributeError,
                    OverflowError,
                    RecursionError,
                ) as exc:
                    raise AgentError("malformed computer-use response") from exc
                result = await env.step(
                    decision.actions,
                    message=decision.text,
                    response_id=decision.response_id,
                    screenshot=chat.automatic,
                )
                if result.info.get("applied", 0) < sum(
                    a.type != "screenshot" for a in decision.actions
                ):
                    raise AgentError("desktop did not dispatch the entire action batch")
                if result.done:
                    return None
                observation = result.observation
