"""DeepSeek Harness configuration and invocation."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import PurePosixPath
from typing import Any

from pydantic import BaseModel

from orbit.core.errors import AgentUnsupportedError, ConfigError
from orbit.core.harness import EffectiveAgentResources, HarnessSession, TrajectoryParseContext
from orbit.core.sandbox import Identity, Sandbox
from orbit.core.taskspec import StdioMcpServer
from orbit.core.trajectory import AtifTrajectory
from orbit.run.harnesses._agent import agent_env, agent_path, is_windows
from orbit.run.harnesses.base import (
    LOG_ROOT,
    CliCommand,
    CliHarness,
    NativeResult,
    http_headers,
    install_skills,
)
from orbit.run.tools import CUA_DESKTOP_NAME, stage_cua_desktop

from . import trajectory
from .settings import DshSettings

DEFAULT_CLI_VERSION = "0.2.2-rc.5"
#: The provider route every model call goes through.
_ROUTE = "orbit"
#: pi-ai's API for each Gateway dialect, as for Pi. The Anthropic client appends
#: ``/v1/messages`` to its base URL itself; the OpenAI clients append only the endpoint.
_APIS = {
    "anthropic": ("anthropic-messages", ""),
    "openai-chat-completions": ("openai-completions", "/v1"),
    "openai-responses": ("openai-responses", "/v1"),
}
#: Rows of dsh's composition turned off: DeepSeek's own model routes, account, login and
#: credential store, its search backends, the session-log upload, the title and goal
#: features, which make model calls or start turns of their own, and live reload.
_DISABLED = (
    "llm-deepseek",
    "llm-deepseek-account",
    "deepseek-account",
    "deepseek-llm-api-extensions",
    "plugin-package-inventory-deepseek",
    "credentials",
    "authorization",
    "web-search-deepseek",
    "web-deepseek-api",
    "session-log-deepseek",
    "session-title-llm",
    "goal",
    "goal-round-driver",
    "command-goal",
    "tool-goal",
    "hmr",
)
#: What dsh accepts as an MCP server's ``serverName``, less a ``__`` or a final ``_``,
#: which would make ``mcp__<server>__<tool>`` split at another place.
_SERVER_NAME = re.compile(r"(?!.*__)[A-Za-z0-9_-]{0,31}[A-Za-z0-9-]")
#: dsh starts every child process without the variables whose names hold KEY, PASSWORD,
#: SECRET or TOKEN in any case. This JavaScript, run in dsh, gives back those of its own
#: environment but its ``DSH_*`` facts and the episode token, which stays out of the agent's
#: commands as dsh means it to.
_DROPPED = (
    "Object.fromEntries(Object.entries(globalThis.process.env).filter(([name]) =>"
    " /KEY|PASSWORD|SECRET|TOKEN/i.test(name) && !/^DSH_/i.test(name)"
    " && name.toUpperCase() !== 'ORBIT_GATEWAY_TOKEN'))"
)
#: The dsh plugin, under ``DSH_HOME``, that passes ``_DROPPED`` to every process dsh's
#: subprocess service starts, the agent's commands in Bash or PowerShell among them.
PLUGIN = "orbit-env.mjs"
_PLUGIN = f"""\
export const name = "orbit-env";
export const inject = ["subprocess"];
export function apply(ctx) {{
  const dropped = {_DROPPED};
  const spawn = ctx.subprocess.spawn;
  // A process's own variables win.
  ctx.subprocess.spawn = function (spec) {{
    return spawn.call(this, {{ ...spec, env: {{ ...dropped, ...spec.env }} }});
  }};
}}
"""


class DshHarness(CliHarness):
    """Runs dsh's headless profile with the prompt on stdin and one exact native session."""

    name = "dsh"
    package = "@deepseek-ai/dsh"
    binary = "dsh"
    default_version = DEFAULT_CLI_VERSION
    node = "24.15.0"
    #: dsh's MCP client speaks stdio and Streamable HTTP only.
    mcp_sse = False
    settings_type = DshSettings
    settings: DshSettings
    logs = (LOG_ROOT, trajectory.SESSIONS, trajectory.ATTACHMENTS)

    def __init__(
        self,
        *,
        cli_version: str | None = None,
        gateway_dialect: str = "openai-chat-completions",
        settings: BaseModel | dict[str, Any] | None = None,
    ) -> None:
        if gateway_dialect not in _APIS:
            raise ConfigError(f"dsh does not support gateway dialect {gateway_dialect!r}")
        self.gateway_dialect = gateway_dialect
        super().__init__(cli_version=cli_version, settings=settings)
        if self.settings.catalog != "default" and gateway_dialect != "openai-chat-completions":
            raise ConfigError(
                f"dsh's {self.settings.catalog} catalog speaks only openai-chat-completions"
            )
        if gateway_dialect == "anthropic" and self.settings.reasoning_effort in {"xhigh", "max"}:
            # pi-ai gives Messages the thinking budget of `high` for both.
            raise ConfigError(
                f"dsh sends reasoning_effort {self.settings.reasoning_effort!r} to Anthropic "
                "Messages as 'high'"
            )

    def validate_resources(self, resources: EffectiveAgentResources) -> None:
        super().validate_resources(resources)
        for resolved in resources.mcp_servers:
            if not _SERVER_NAME.fullmatch(resolved.name):
                raise AgentUnsupportedError(
                    f"MCP server {resolved.name}: dsh names a server with at most 32 letters, "
                    "digits, '_' or '-', and Orbit with no '__' and no final '_'"
                )

    async def install_resources(
        self,
        sandbox: Sandbox,
        session: HarnessSession,
        resources: EffectiveAgentResources,
    ) -> None:
        home = agent_path(session.home)
        dsh_home = home / trajectory.HOME
        skills_root = dsh_home / "skills"
        await sandbox.exec(
            ["mkdir", "-p", str(skills_root), str(home / trajectory.SESSIONS)],
            identity=Identity.AGENT,
        )
        await install_skills(sandbox, session, resources, skills_root)
        await sandbox.write_file(str(dsh_home / PLUGIN), _PLUGIN.encode(), identity=Identity.AGENT)

        api, suffix = _APIS[self.gateway_dialect]
        # A catalog's route gives pi-ai's entry for the model: its wire format, reasoning
        # levels and limits, beneath what the settings declare.
        catalog = self.settings.catalog != "default"
        key = self.settings.catalog if catalog else _ROUTE
        model: dict[str, Any] = {"id": session.model}
        route: dict[str, Any] = {
            # Read from the launch environment on each request; the file keeps the name.
            "apiKeyEnv": "ORBIT_GATEWAY_TOKEN",
            "api": api,
            "baseURL": session.gateway_url + suffix,
            "models": [model],
        }
        if isinstance(self.settings.context_window, int):
            model["contextWindow"] = self.settings.context_window
        if isinstance(self.settings.max_output_tokens, int):
            model["maxTokens"] = self.settings.max_output_tokens
        if self.settings.input != "default":
            model["input"] = list(self.settings.input)
        if isinstance(self.settings.max_request_images, int):
            route["maxRequestImages"] = self.settings.max_request_images
        if self.settings.reasoning_effort != "default":
            if not catalog:
                # A model dsh does not know has no reasoning levels until they are declared.
                model["reasoningEfforts"] = {
                    self.settings.reasoning_effort: self.settings.reasoning_effort
                }
            route["reasoning"] = self.settings.reasoning_effort
        rows: list[dict[str, Any]] = [
            {"id": "llm-pi-ai", "config": {"providers": {key: route}}},
            # Subagents, workflows and teams start on the default model, so on this one.
            {"id": "agent-default-model", "config": {"provider": key, "model": session.model}},
            # A row's config replaces the whole default, so the root is restated.
            {
                "id": "session-persistence-jsonl",
                "config": {"root": str(home / trajectory.SESSIONS), "compression": "none"},
            },
            {"id": "spill-local", "config": {"root": str(dsh_home / "spill")}},
            # With DeepSeek's search backends off, web_search would fail on every call;
            # web_fetch fetches from the Sandbox.
            {"id": "tool-web", "config": {"search": False}},
            *({"id": row, "disabled": True} for row in _DISABLED),
        ]
        window, threshold = self.settings.context_window, self.settings.auto_compact_threshold
        if isinstance(window, int) and isinstance(threshold, int):
            ratio = threshold / window
            rows.append({"id": "compaction-basic", "config": {"thresholdRatio": ratio}})
        inserted: list[dict[str, Any]] = [{"id": "orbit-env", "name": str(dsh_home / PLUGIN)}]
        windows = is_windows(session.home)
        for resolved in resources.mcp_servers:
            server = resolved.server
            if resolved.name == CUA_DESKTOP_NAME:
                await stage_cua_desktop(sandbox, session.home)
            if isinstance(server, StdioMcpServer):
                native: dict[str, Any] = {
                    "transport": "stdio",
                    "command": server.command.replace("{home}", session.home),
                    "args": [arg.replace("{home}", session.home) for arg in server.args],
                }
                if server.cwd:
                    native["cwd"] = server.cwd.replace("{home}", session.home)
                declared = {
                    (key.upper() if windows else key): value.replace("{home}", session.home)
                    for key, value in server.environment.items()
                }
                # dsh evaluates the expression when it loads the row; a declared variable wins.
                native["env"] = {"__jsExpr": f"({{...{_DROPPED}, ...{json.dumps(declared)}}})"}
            else:
                native = {"transport": "streamable-http", "url": server.url}
                native.update(http_headers(resolved))
            inserted.append(
                {
                    "id": f"orbit-mcp-{resolved.name}",
                    "name": "@deepseek-ai/dsh-mcp-client",
                    "config": {"serverName": resolved.name, **native},
                }
            )
        # A patch changes existing rows; new ones are inserted.
        rows.append({"insert": inserted})
        # The home layer, which outranks the profile's own, as JSON, which is YAML.
        await sandbox.write_file(
            str(dsh_home / "cordis.patch.yml"),
            (json.dumps(rows, ensure_ascii=False, indent=2) + "\n").encode(),
            identity=Identity.AGENT,
        )

    async def prepare_command(
        self,
        prompt_path: str,
        sandbox: Sandbox,
        session: HarnessSession,
        *,
        native_session_id: str | None,
    ) -> CliCommand:
        home = agent_path(session.home)
        argv = ["dsh", "--profile", "headless", "--json"]
        if native_session_id is not None:
            # Adopts the session with exactly this ID; an unknown one fails.
            argv.extend(["--session-id", native_session_id])
        env = {
            **await agent_env(sandbox, session.home),
            "DSH_HOME": str(home / trajectory.HOME),
            # The shared agent root dsh reads Skills and AGENTS.md from, ~/.agents otherwise.
            "DSH_AGENTS_HOME": str(home / trajectory.HOME / "agents"),
            # No sandbox of dsh's own and no approval prompts: the Sandbox is the boundary.
            "DSH_PERMISSION_MODE": "danger-full-access",
            "DSH_TELEMETRY_DISABLED": "1",
            # Native addons load from the installation, not from a copy in $TMPDIR.
            "NARB_DISABLE_NATIVE_CACHE": "1",
            "ORBIT_GATEWAY_TOKEN": session.token,
            "NO_COLOR": "1",
        }
        # dsh chooses a new session's ID itself, so only a resume asks for one.
        return CliCommand(
            f"{shlex.join(argv)} < {shlex.quote(prompt_path)}",
            env,
            native_session_id,
        )

    def read_result(self, stdout: str) -> NativeResult:
        return trajectory.read_result(stdout)

    def is_session_file(self, path: PurePosixPath, session_id: str) -> bool:
        return trajectory.is_session_file(path, session_id)

    def parse_trajectory(self, context: TrajectoryParseContext) -> AtifTrajectory:
        return trajectory.parse_trajectory(context)
