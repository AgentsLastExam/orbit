"""Structured, normalized desktop tools for vision models served over Chat Completions."""

import json

from orbit.core.env import Observation
from orbit.core.errors import AgentError

from .common import Body, Decision, frame
from .conversation import Conversation


class Chat(Conversation):
    path = "/v1/chat/completions"

    def request(self, observation: Observation) -> Body:
        data, self.size = frame(observation.screenshot_png, self.mime)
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
        calls = []
        for block in message.get("tool_calls") or []:
            if block.get("type") != "function":
                raise AgentError("expected a function call")
            func = block["function"]
            calls.append(self.function(func["name"], block["id"], json.loads(func["arguments"])))
        if choice.get("finish_reason") == "tool_calls" and not calls:
            raise AgentError("missing tool calls")
        return self.decide(calls, text, reply.get("id"))
