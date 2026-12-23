"""Build the solver Harness and resolve its inputs on the Host that runs it."""

from __future__ import annotations

from orbit.core.config import (
    RunConfig,
)
from orbit.core.errors import (
    ConfigError,
    OrbitError,
)
from orbit.core.harness import EffectiveAgentResources, Harness
from orbit.core.lock import (
    TaskSource,
)
from orbit.run.agent_resources import resolve_agent_resources
from orbit.run.harnesses.antigravity_cli import AntigravityCliHarness
from orbit.run.harnesses.builtin import NopHarness, OracleHarness
from orbit.run.harnesses.claude_code import ClaudeCodeHarness
from orbit.run.harnesses.codex_cli import CodexCliHarness
from orbit.run.harnesses.droid import DroidHarness
from orbit.run.harnesses.dsh import DshHarness
from orbit.run.harnesses.forgecode import ForgecodeHarness
from orbit.run.harnesses.grok_build import GrokBuildHarness
from orbit.run.harnesses.hermes import HermesHarness
from orbit.run.harnesses.kimi_code import KimiCodeHarness
from orbit.run.harnesses.muse_code import MuseCodeHarness
from orbit.run.harnesses.openclaw_cli import OpenClawCliHarness
from orbit.run.harnesses.opencode import OpenCodeHarness
from orbit.run.harnesses.openhands_cli import OpenHandsCliHarness
from orbit.run.harnesses.pi_cli import PiCliHarness
from orbit.run.harnesses.qwen_code import QwenCodeHarness
from orbit.run.harnesses.zcode import ZCodeHarness
from orbit.run.subscription import (
    ResolvedAuthentication,
    SubscriptionCredential,
)
from orbit.run.tasksets.manifest import ManifestTask


def build_harness(settings: RunConfig) -> Harness:
    match settings.agent.name:
        case "oracle":
            return OracleHarness()
        case "nop":
            return NopHarness()
        case "computer-use":
            from orbit.run.harnesses.computer_use import ComputerUseHarness

            return ComputerUseHarness(
                model=settings.agent.model,
                dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "claude-code":
            _require_gateway_dialect(settings, "anthropic")
            return ClaudeCodeHarness(
                cli_version=settings.agent.version,
                settings=settings.agent.settings,
            )
        case "grok-build":
            return GrokBuildHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "codex-cli":
            _require_gateway_dialect(settings, "openai-responses")
            return CodexCliHarness(
                cli_version=settings.agent.version,
                settings=settings.agent.settings,
            )
        case "openclaw-cli":
            _require_gateway_dialect(settings, "openai-responses")
            return OpenClawCliHarness(
                cli_version=settings.agent.version,
                settings=settings.agent.settings,
            )
        case "antigravity-cli":
            _require_gateway_dialect(settings, "gemini")
            return AntigravityCliHarness(
                cli_version=settings.agent.version,
                settings=settings.agent.settings,
            )
        case "droid":
            return DroidHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "dsh":
            return DshHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "forgecode":
            return ForgecodeHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "hermes":
            return HermesHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "kimi-code":
            return KimiCodeHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "muse-code":
            # Muse speaks Meta's own Responses API, so the Gateway must use that dialect.
            _require_gateway_dialect(settings, "openai-responses")
            return MuseCodeHarness(
                cli_version=settings.agent.version,
                settings=settings.agent.settings,
            )
        case "opencode":
            return OpenCodeHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "openhands-cli":
            return OpenHandsCliHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "pi-cli":
            return PiCliHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "qwen-code":
            return QwenCodeHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case "zcode":
            return ZCodeHarness(
                cli_version=settings.agent.version,
                gateway_dialect=settings.gateway.dialect,
                settings=settings.agent.settings,
            )
        case unknown:
            raise OrbitError(
                f"unknown agent {unknown!r}; try antigravity-cli, claude-code, codex-cli, "
                "computer-use, droid, dsh, forgecode, grok-build, hermes, kimi-code, muse-code, "
                "openclaw-cli, opencode, openhands-cli, pi-cli, qwen-code, zcode, oracle or nop"
            )


def _require_gateway_dialect(settings: RunConfig, expected: str) -> None:
    if settings.gateway.dialect != expected:
        raise ConfigError(
            f"{settings.agent.name} requires gateway.dialect={expected!r}, "
            f"got {settings.gateway.dialect!r}"
        )


async def solver_subscription(
    authentication: ResolvedAuthentication, settings: RunConfig, harness: Harness
) -> SubscriptionCredential | None:
    if authentication.mode != "subscription":
        return None
    credential = SubscriptionCredential(
        authentication, cli_version=harness.version(), dialect=settings.gateway.dialect
    )
    await credential.preflight()
    return credential


def task_agent_resources(
    task: ManifestTask, settings: RunConfig, source: TaskSource
) -> EffectiveAgentResources:
    return resolve_agent_resources(
        task=task.spec.tools,
        agent_skills=settings.agent.skills,
        agent_mcp_servers=settings.agent.mcp_servers,
        task_source=source,
        network=task.spec.network,
        operating_system=task.spec.os,
        task_mcp_headers=task.variables.values.mcp_headers if task.variables else None,
        agent_mcp_headers=task.variables.agent_mcp_headers if task.variables else None,
    )
