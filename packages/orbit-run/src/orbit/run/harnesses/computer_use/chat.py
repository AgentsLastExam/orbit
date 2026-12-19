"""Vision Chat Completions with model-specific text actions."""

from collections import deque
from typing import Literal

from orbit.core.env import Observation
from orbit.core.errors import AgentError

from . import qwen, ui_tars
from .common import Body, Decision, frame

type Family = Literal["ui-tars", "ui-tars-1.5-v1", "qwen3-vl"]


class Chat:
    path = "/v1/chat/completions"
    automatic = True

    def __init__(self, model: str, max_tokens: int, family: Family):
        self.model = model
        self.max_tokens = max_tokens
        self.family = family
        self.size: tuple[int, int] | None = None
        self.instruction = ""
        # Keep the task and five frames, each with the corresponding answer.
        self.history: deque[Body] = deque(maxlen=10)

    def request(self, observation: Observation) -> Body:
        data, (width, height) = frame(observation.screenshot_png)
        if observation.instruction:
            self.instruction = observation.instruction
        if self.family == "qwen3-vl":
            prompt = qwen.PROMPT
        elif self.family == "ui-tars-1.5-v1":
            self.size = ui_tars.resized(width, height)
            prompt = ui_tars.PROMPT + f"Use pixels on a {self.size[0]}x{self.size[1]} screen."
        else:
            prompt = ui_tars.PROMPT + "Use a normalized 0-1000 grid."
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}}
        if len(self.history) == self.history.maxlen:
            self.history.popleft()
            self.history.popleft()
        self.history.append({"role": "user", "content": [image]})
        messages = list(self.history)
        messages[0] = {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt + "\nTask: " + self.instruction},
                *messages[0]["content"],
            ],
        }
        return {"model": self.model, "max_tokens": self.max_tokens, "messages": messages}

    def parse(self, reply: Body) -> Decision:
        choice = reply["choices"][0]
        if choice["finish_reason"] != "stop" or choice["message"].get("tool_calls"):
            raise AgentError("expected one complete desktop text response")
        text = choice["message"]["content"]
        self.history.append({"role": "assistant", "content": text})
        if self.family == "qwen3-vl":
            return qwen.parse(text, reply.get("id"))
        return ui_tars.parse(text, reply.get("id"), self.size)
