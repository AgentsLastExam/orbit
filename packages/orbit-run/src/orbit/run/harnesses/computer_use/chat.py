"""Structured, normalized desktop tools for vision models served over Chat Completions."""

import json

from atif.v2 import ContentPart

from orbit.core.env import Observation
from orbit.core.env import PolicyCall as Call
from orbit.core.errors import AgentError

from .common import Body, Decision, reasoning
from .conversation import Conversation


class Chat(Conversation):
    path = "/v1/chat/completions"

    def request(self, observation: Observation) -> Body:
        data = self.encode_frame(observation)
        image = {"type": "image_url", "image_url": {"url": f"data:{self.mime};base64,{data}"}}
        parts: list[Body]
        if self.pending:
            for result in self.results(observation):
                parts = [{"type": "text", "text": result.text}]
                self.history.append(
                    {"role": "tool", "tool_call_id": result.call.id, "content": parts}
                )
            parts = self.history[-1]["content"]
        else:
            prompt = self.instruction(observation)
            parts = [{"type": "text", "text": prompt}]
            self.history.append({"role": "user", "content": parts})
        parts.append(image)
        self.remember(observation.step, lambda: parts.remove(image))
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": self.history,
            "tools": [{"type": "function", "function": spec} for spec in self.schemas()],
        }

    def parse(self, reply: Body) -> Decision:
        choice = reply["choices"][0]
        if choice.get("finish_reason") not in ("stop", "tool_calls"):
            raise AgentError("incomplete Chat Completions turn")
        message = choice["message"]
        text = message.get("content") or ""
        self.history.append({**message, "role": "assistant"})
        parts: list[ContentPart | Call] = []
        if message.get("reasoning_content"):
            parts.append(reasoning(message["reasoning_content"]))
        if text:
            parts.append(ContentPart(type="text", text=text))
        for block in message.get("tool_calls") or []:
            if block.get("type") != "function":
                raise AgentError("expected a function call")
            func = block["function"]
            parts.append(self.function(func["name"], block["id"], json.loads(func["arguments"])))
        if choice.get("finish_reason") == "tool_calls" and not message.get("tool_calls"):
            raise AgentError("missing tool calls")
        return self.decide(parts, reply.get("id"))
