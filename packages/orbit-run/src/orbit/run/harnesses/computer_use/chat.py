"""Structured, normalized desktop tools for vision models served over Chat Completions."""

import json

from orbit.core.env import Observation
from orbit.core.errors import AgentError

from .common import Body, Call, Conversation, Decision, frame
from .openai import function_action, functions


class Chat(Conversation):
    path = "/v1/chat/completions"

    def __init__(self, model: str, max_tokens: int):
        super().__init__(model, max_tokens)
        self.history: list[Body] = []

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
            prompt = (observation.instruction or "") + (
                "\nUse the desktop tools with coordinates normalized to 0-1000 on both axes. "
                "Calls run in order. One screenshot follows the entire batch. "
                "Use wait if needed. Reply in text when finished."
            )
            parts = [{"type": "text", "text": prompt}]
            self.history.append({"role": "user", "content": parts})
        parts.append(image)
        self.remember(observation.step, lambda: parts.remove(image))
        specs = functions()
        specs.extend(self.extras.values())
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": self.history,
            "tools": [
                {
                    "type": "function",
                    "function": {k: s[k] for k in ("name", "description", "parameters")},
                }
                for s in specs
            ],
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
            name = func["name"]
            args = func["arguments"]
            operation = (
                self.extra(name, json.loads(args))
                if name in self.extras
                else function_action(name, args, None)
            )
            calls.append(Call(name, block["id"], [operation]))
        if choice.get("finish_reason") == "tool_calls" and not calls:
            raise AgentError("missing tool calls")
        return self.decide(calls, text, reply.get("id"))
