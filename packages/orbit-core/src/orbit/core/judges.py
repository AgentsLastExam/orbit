"""Judge model and protocol settings shared by Tasks and Runs."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["AgentJudgeSpec", "JudgeDefaults", "JudgeDialect", "LLMJudgeConfig", "ModelProvider"]

#: The model vendor whose API the Gateway or a Judge calls. Not a sandbox Provider.
ModelProvider = Literal[
    "anthropic", "deepseek", "gemini", "meta", "moonshot", "openai", "qwen", "xai", "zai"
]
#: The protocols an LLM Judge client speaks; it has no Gemini client.
JudgeDialect = Literal["anthropic", "openai-chat-completions", "openai-responses"]


class _JudgeConfig(BaseModel):
    """Fields every Judge names; ``provider`` selects its key and endpoint as for the Gateway."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: ModelProvider
    model: str = Field(min_length=1)
    reasoning_effort: str = Field(min_length=1)

    # --- validation ---

    @field_validator("model", "reasoning_effort")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("value must not be blank")
        return value


class LLMJudgeConfig(_JudgeConfig):
    dialect: JudgeDialect = Field(description="The protocol the Judge speaks to its provider.")


class AgentJudgeSpec(_JudgeConfig):
    adapter: Literal["codex-cli", "claude-code"]
    version: str = Field(min_length=1)

    @property
    def dialect(self) -> JudgeDialect:
        """The protocol the Judge's CLI speaks."""
        return "openai-responses" if self.adapter == "codex-cli" else "anthropic"

    # --- validation ---

    @field_validator("version")
    @classmethod
    def _exact_version(cls, value: str) -> str:
        parts = value.split(".")
        if len(parts) != 3 or any(not part.isdigit() for part in parts):
            raise ValueError("version must be an exact numeric semver such as 1.2.3")
        return value


class JudgeDefaults(BaseModel):
    """An episode's Judges where the Run leaves the choice to the Task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    llm: LLMJudgeConfig | None = None
    agent: AgentJudgeSpec | None = None
