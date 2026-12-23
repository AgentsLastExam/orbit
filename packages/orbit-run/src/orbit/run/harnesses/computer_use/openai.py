"""Responses desktop protocol and pixel actions adapted from CUA-Lite's GPT family."""

from __future__ import annotations

import json

from orbit.core.env import Observation
from orbit.core.env import PolicyCall as Call
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .actions import actions
from .common import Body, Decision, chord
from .conversation import Conversation


def _computer_actions(raw: Body, size: tuple[int, int]) -> list[DesktopAction]:
    kind = raw["type"]
    if kind not in {
        "click",
        "double_click",
        "move",
        "drag",
        "scroll",
        "type",
        "keypress",
        "wait",
        "screenshot",
    }:
        raise AgentError("unsupported Responses computer action")
    if kind == "click" and raw.get("button") == "wheel":
        raw = dict(raw, button="middle")
    batch = actions(raw, size)
    if kind in {"click", "double_click", "move", "drag", "scroll"} and raw.get("keys"):
        keys = chord(raw["keys"]).keys
        return [a.model_copy(update={"keys": keys}) for a in batch]
    return batch


class Responses(Conversation):
    path = "/v1/responses"
    pixel_functions = True

    def __init__(self, model: str, max_tokens: int, *, native: bool):
        super().__init__(model, max_tokens)
        self.space = "native" if native else "functions"

    def request(self, observation: Observation) -> Body:
        data = self.encode_frame(observation)
        url = f"data:{self.mime};base64," + data
        image = {"type": "input_image", "image_url": url}
        parts: list[Body] = []
        if self.pending:
            errors = []
            for result in self.results(observation):
                if result.call.name == "computer":
                    self.history.append(
                        {
                            "type": "computer_call_output",
                            "call_id": result.call.id,
                            "output": {"type": "computer_screenshot", "image_url": url},
                        }
                    )
                    if not result.ok:
                        errors.append(result.text)
                else:
                    parts = [{"type": "input_text", "text": result.text}]
                    self.history.append(
                        {"type": "function_call_output", "call_id": result.call.id, "output": parts}
                    )
            if errors:
                self.history.append(
                    {"role": "user", "content": "Action failure: " + " ".join(errors)}
                )
            if not any(c.name == "computer" for c in self.pending):
                parts.append(image)
        else:
            prompt = self.instruction(observation)
            if self.native:
                assert self.size
                width, height = self.size
                prompt += (
                    f"\nScreenshot {width}x{height}. Use absolute pixel coordinates. "
                    "Calls run in order. One screenshot follows a batch. Finish in text."
                )
            parts = [{"type": "input_text", "text": prompt}, image]
            self.history.append({"role": "user", "content": parts})
        self.remember(observation.step, lambda: parts.remove(image))
        tools = [{"type": "computer"}] if self.native else []
        for spec in self.schemas():
            tools.append({"type": "function", "strict": spec["name"] != "computer_use", **spec})
        return {
            "model": self.model,
            "store": False,
            "input": self.history,
            "tools": tools,
            "max_output_tokens": self.max_tokens,
        }

    def parse(self, reply: Body) -> Decision:
        if reply.get("status", "completed") != "completed":
            raise AgentError("incomplete Responses turn")
        output = reply["output"]
        text = "".join(
            b["text"]
            for item in output
            if item["type"] == "message"
            for b in item["content"]
            if b["type"] == "output_text"
        )
        calls = []
        self.native_compacted = False
        for item in output:
            kind = item["type"]
            if kind == "compaction":
                self.native_boundary()
            if kind != "reasoning" or item.get("encrypted_content"):
                self.history.append(item)
            if kind in ("message", "reasoning", "compaction", "configuration_update"):
                continue
            if item.get("pending_safety_checks"):
                raise AgentError("computer-use requires human confirmation")
            if self.size is None:
                raise AgentError("missing screenshot")
            if kind == "computer_call" and self.native:
                if any(c.name == "computer" for c in calls):
                    raise AgentError(
                        "multiple native computer outputs require separate screenshots"
                    )
                batch = item["actions"] if "actions" in item else [item["action"]]
                if not isinstance(batch, list) or not batch:
                    raise AgentError("empty computer action batch")
                calls.append(
                    Call(
                        "computer",
                        item["call_id"],
                        [a for raw in batch for a in _computer_actions(raw, self.size)],
                        {k: item[k] for k in ("action", "actions") if k in item},
                        receives_screen=True,
                    )
                )
            elif kind == "function_call":
                name = item["name"]
                calls.append(self.function(name, item["call_id"], json.loads(item["arguments"])))
            else:
                raise AgentError("unexpected Responses output")
        return self.decide(calls, text, reply.get("id"))
