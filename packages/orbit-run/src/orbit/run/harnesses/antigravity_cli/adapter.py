"""Antigravity CLI installation, configuration and invocation."""

from __future__ import annotations

import json
import shlex
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from orbit.core.errors import ConfigError
from orbit.core.harness import EffectiveAgentResources, HarnessSession, TrajectoryParseContext
from orbit.core.sandbox import Identity, Sandbox
from orbit.core.taskspec import OperatingSystem, StdioMcpServer
from orbit.core.trajectory import AtifTrajectory
from orbit.run.harnesses._agent import agent_env, agent_path, agent_python, is_windows
from orbit.run.harnesses._install import ReleaseAsset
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
from .settings import AntigravityCliSettings

DEFAULT_CLI_VERSION = "1.5.22"
_RELEASE = (
    "https://storage.googleapis.com/antigravity-public/antigravity-cli/1.5.22-5241614164164608"
)
#: Google's 1.5.22 builds, from its updater manifests (`/manifests/<os>_<arch>.json`), which
#: name only the latest build. Linux and macOS ship a tar.gz holding the one executable.
RELEASE_ASSETS = {
    (OperatingSystem.LINUX, "x86_64"): ReleaseAsset(
        f"{_RELEASE}/linux-x64/cli_linux_x64.tar.gz",
        "20bb40340b92eaa59adac40b4b7afa02da0d10eed87faeac46d89bea009c648b",
        member="antigravity",
        member_sha256="315ce537334df8812d7936b417e2e1adb6327fd4671b1826227b954b8163fb7f",
    ),
    (OperatingSystem.LINUX, "aarch64"): ReleaseAsset(
        f"{_RELEASE}/linux-arm/cli_linux_arm64.tar.gz",
        "e30a9c3967d83cbd133db82270f2f594cecf2d69b015d233687c0b9554478df1",
        member="antigravity",
        member_sha256="7168f58a1793e4aa793206aef3b5b250b4d0db22f145a631235f71953d4723bf",
    ),
    (OperatingSystem.WINDOWS, "x86_64"): ReleaseAsset(
        f"{_RELEASE}/windows-x64/cli_windows_x64.exe",
        "8e631bf61272f62311feae6e02bb4981e086b1186a460d05c9e11959090a5fe3",
    ),
    (OperatingSystem.WINDOWS, "aarch64"): ReleaseAsset(
        f"{_RELEASE}/windows-arm/cli_windows_arm64.exe",
        "658f4ef4d9030f3f81ebb981f9ee3dfab57216e617eb2413981f702a94363304",
    ),
    (OperatingSystem.MACOS, "aarch64"): ReleaseAsset(
        f"{_RELEASE}/darwin-arm/cli_mac_arm64.tar.gz",
        "41c133a87705e7ac33c5cb79f180c57ab1749468874fc11d1517f4e2b5f7e3ef",
        member="antigravity",
        member_sha256="3c7890dbe3ecd9311ff89a0b68d82acc3438d4cdd1990e5c178b412e5ed0f90d",
    ),
}

#: The catalog agy 1.5.22 offers in API-key mode (`agy models`), by the Gemini API model each
#: entry requests. An entry sets the request parameters agy sends, such as its thinking
#: configuration and output limit; agy's prompts and tools are the same for every model.
CATALOG = {
    "gemini-4-neon": "gemini-4-neon",
    "gemini-4-carbon": "gemini-4-carbon",
    "gemini-4-hydrogen": "gemini-4-hydrogen",
    "gemini-4-argon": "gemini-4-argon",
    "gemini-3.8-flash": "gemini-3.8-flash",
    "gemini-3.7-flash": "gemini-3.7-flash",
    "gemini-3.6-flash": "gemini-3.6-flash",
    "gemini-3.1-pro-preview": "gemini-3.1-pro",
}

# Wraps the recorded prompt file as the one stream-json input message agy documents, so the
# prompt reaches the CLI on stdin and never through argv or shell quoting.
_REQUEST = (
    "import json, sys\n"
    "text = open(sys.argv[1], encoding='utf-8', newline='').read()\n"
    "with open(sys.argv[2], 'w', encoding='utf-8', newline='\\n') as out:\n"
    "    out.write(json.dumps({'event': 'user', 'message': {'content': text}}) + '\\n')\n"
)
REQUEST_PATH = f"{LOG_ROOT}/request.jsonl"
#: Credentials and backends agy would otherwise prefer over the Gateway's API-key mode.
_AMBIENT = ("GOOGLE_API_KEY", "AGY_ADC_AUTH", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_CLOUD_PROJECT")
#: The verdict agy's PreToolUse hook prints for a `search_web` call, as a Python script so
#: the hook's command does not depend on the shell agy runs it with.
_DENY_SEARCH = "print({!r})\n".format(
    json.dumps(
        {"decision": "deny", "reason": "Web search is off because this Task's network is not open."}
    )
)


class AntigravityCliHarness(CliHarness):
    """Runs Google's Antigravity CLI in the Sandbox, with model traffic through the Gateway."""

    name = "antigravity-cli"
    package = "https://antigravity.google/cli"
    binary = "agy"
    default_version = DEFAULT_CLI_VERSION
    release_assets = RELEASE_ASSETS
    settings_type = AntigravityCliSettings
    settings: AntigravityCliSettings
    credentials = (f"{trajectory.NATIVE}/antigravity-oauth-token",)
    logs = (
        LOG_ROOT,
        trajectory.BRAIN,
        trajectory.CONVERSATIONS,
        ".gemini/antigravity-cli/log",
    )

    async def install_resources(
        self,
        sandbox: Sandbox,
        session: HarnessSession,
        resources: EffectiveAgentResources,
    ) -> None:
        gemini = agent_path(session.home) / ".gemini"
        skills_root = gemini / "antigravity-cli" / "skills"
        # As the agent, so agy can create its own state beside the files written here.
        await sandbox.exec(
            ["mkdir", "-p", str(skills_root), str(gemini / "config")], identity=Identity.AGENT
        )
        # Native subscription mode gets an episode-token placeholder at launch. The
        # real Google login and refresh token remain on the Host Gateway.
        settings = {} if session.authentication == "subscription" else {"modelProvider": "gemini"}
        await sandbox.write_file(
            gemini / "antigravity-cli" / "settings.json",
            (json.dumps(settings, indent=2) + "\n").encode(),
            identity=Identity.AGENT,
        )
        await install_skills(sandbox, session, resources, skills_root)
        servers: dict[str, dict[str, Any]] = {}
        for resolved in resources.mcp_servers:
            server = resolved.server
            if resolved.name == CUA_DESKTOP_NAME:
                await stage_cua_desktop(sandbox, session.home)
            if isinstance(server, StdioMcpServer):
                entry: dict[str, Any] = {
                    "command": server.command.replace("{home}", session.home),
                    "args": [arg.replace("{home}", session.home) for arg in server.args],
                }
                if server.environment:
                    entry["env"] = {
                        key: value.replace("{home}", session.home)
                        for key, value in sorted(server.environment.items())
                    }
                if server.cwd:
                    entry["cwd"] = server.cwd.replace("{home}", session.home)
            else:
                entry = {"serverUrl": server.url, **http_headers(resolved)}
            servers[resolved.name] = entry
        await sandbox.write_file(
            gemini / "config" / "mcp_config.json",
            (json.dumps({"mcpServers": servers}, indent=2, ensure_ascii=False) + "\n").encode(),
            identity=Identity.AGENT,
        )
        if not session.provider_web_tools:
            # search_web asks Google Search on Google's side, and no agy setting removes it;
            # a global hook denies every call instead, subagents' included.
            deny = gemini / "config" / "deny-search-web.py"
            await sandbox.write_file(deny, _DENY_SEARCH.encode(), identity=Identity.AGENT)
            python = agent_python(session.os)
            hook = {"type": "command", "command": f'{python} -I "{deny}"', "timeout": 10}
            hooks = {
                "orbit-provider-web-tools": {
                    "PreToolUse": [{"matcher": "search_web", "hooks": [hook]}]
                }
            }
            await sandbox.write_file(
                gemini / "config" / "hooks.json",
                (json.dumps(hooks, indent=2) + "\n").encode(),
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
        if session.authentication == "subscription":
            return await self._subscription_command(
                prompt_path, sandbox, session, native_session_id=native_session_id
            )
        if isinstance(self.settings.max_output_tokens, int) and session.model in CATALOG:
            raise ConfigError(
                f"agy keeps its catalog's output ceiling for {session.model!r}; "
                "max_output_tokens applies only to a model outside its catalog"
            )
        home = agent_path(session.home)
        request_path = str(home / REQUEST_PATH)
        argv = [
            _binary(session.home),
            "--dangerously-skip-permissions",
            "--print-timeout=0s",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self.native_model(session.model, session.authentication) or session.model,
        ]
        if self.settings.effort != "default":
            argv.extend(["--effort", self.settings.effort])
        if native_session_id is not None:
            argv.extend(["--conversation", native_session_id])
        python = agent_python(session.os)
        script = (
            f"unset {' '.join(_AMBIENT)}; "
            f"{shlex.join([python, '-Ic', _REQUEST, prompt_path, request_path])} && "
            f"{shlex.join(argv)} < {shlex.quote(request_path)}"
        )
        env = {
            **await agent_env(sandbox, session.home),
            "HOME": str(home),
            "GEMINI_API_KEY": session.token,
            "GOOGLE_GEMINI_BASE_URL": session.gateway_url,
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }
        for variable, value in (
            ("AGY_CLI_AUTO_COMPACT_OVERRIDE", self.settings.auto_compact_threshold),
            ("AGY_CLI_MODEL_MAX_OUTPUT_TOKENS", self.settings.max_output_tokens),
        ):
            if isinstance(value, int):
                env[variable] = str(value)
        return CliCommand(script, env, native_session_id)

    async def _subscription_command(
        self,
        prompt_path: str,
        sandbox: Sandbox,
        session: HarnessSession,
        *,
        native_session_id: str | None,
    ) -> CliCommand:
        if isinstance(self.settings.max_output_tokens, int):
            raise ConfigError(
                "agy subscription models use their native catalog's output ceiling; "
                "max_output_tokens must be default"
            )
        home = agent_path(session.home)
        client_path = home / LOG_ROOT / "agy-acp-client.py"
        await sandbox.write_file(
            client_path,
            Path(__file__).with_name("_acp_client.py").read_bytes(),
            identity=Identity.AGENT,
        )
        argv = [
            agent_python(session.os),
            "-I",
            str(client_path),
            _binary(session.home),
            prompt_path,
            session.gateway_url,
            self.native_model(session.model, session.authentication) or session.model,
            native_session_id or "",
        ]
        script = (
            f"unset {' '.join((*_AMBIENT, 'GEMINI_API_KEY', 'GOOGLE_GEMINI_BASE_URL'))}; "
            f"exec {shlex.join(argv)}"
        )
        env = {
            **await agent_env(sandbox, session.home),
            "HOME": str(home),
            "ORBIT_GATEWAY_TOKEN": session.token,
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }
        if isinstance(self.settings.auto_compact_threshold, int):
            env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = str(self.settings.auto_compact_threshold)
        return CliCommand(script, env, native_session_id)

    def read_result(self, stdout: str) -> NativeResult:
        return trajectory.read_result(stdout)

    def is_session_file(self, path: PurePosixPath, session_id: str) -> bool:
        return trajectory.is_session_file(path, session_id)

    def parse_trajectory(self, context: TrajectoryParseContext) -> AtifTrajectory:
        return trajectory.parse_trajectory(context)

    def native_model(
        self, model: str, authentication: Literal["api-key", "subscription"]
    ) -> str | None:
        """agy runs only a model it can name. With an API key that is the run's model's
        catalog entry or, outside the catalog, agy's custom model of that name; a personal
        login's catalog names each model at each effort, ``<model>-<effort>``."""
        if authentication == "subscription":
            effort = self.settings.effort
            return None if effort == "default" else f"{model}-{effort}"
        name = CATALOG.get(model, f"gemini-api://{model}")
        return None if name == model else name


def _binary(home: str) -> str:
    return f"{agent_path(home)}/.local/bin/agy" + (".exe" if is_windows(home) else "")
