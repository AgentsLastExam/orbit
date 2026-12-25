"""Desktop generateContent turns adapted from CUA-Lite's Gemini family."""

from urllib.parse import quote

from atif.v2 import ContentPart

from orbit.core.env import Observation
from orbit.core.env import PolicyCall as Call
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import (
    GRID,
    PIXELS_PER_CLICK,
    Body,
    Decision,
    chord,
    point,
    reasoning,
    wait,
)
from .conversation import Conversation


def actions(call: Body) -> list[DesktopAction]:
    verb = call["name"]
    args = call.get("args", {})

    def xy(prefix: str = "") -> tuple[float, float]:
        return point(args[prefix + "x"], args[prefix + "y"], (GRID, GRID))

    if verb in ("click", "double_click", "triple_click", "middle_click", "right_click"):
        return [
            DesktopAction(
                type="click",
                coordinate=xy(),
                clicks={"double_click": 2, "triple_click": 3}.get(verb, 1),
                button={"right_click": "right", "middle_click": "middle"}.get(verb, "left"),
            )
        ]
    if verb in ("mouse_down", "mouse_up"):
        return [
            DesktopAction(type="move", coordinate=xy()),
            DesktopAction(type=verb, button="left"),
        ]
    if verb in ("key_down", "key_up"):
        return [DesktopAction(type=verb, keys=chord([args["key"]]).keys)]
    if verb == "move":
        return [DesktopAction(type="move", coordinate=xy())]
    if verb == "drag_and_drop":
        return [DesktopAction(type="drag", coordinate=xy("start_"), to=xy("end_"))]
    if verb == "type":
        batch = [DesktopAction(type="type", text=args["text"])]
        if args.get("press_enter"):
            batch.append(chord(["Return"]))
        return batch
    if verb == "press_key":
        return [chord([args["key"]])]
    if verb == "hotkey":
        return [chord(args["keys"])]
    if verb == "scroll":
        amount = max(1, round(args.get("magnitude_in_pixels", 300) / PIXELS_PER_CLICK))
        return [
            DesktopAction(
                type="scroll", direction=args["direction"], amount=min(50, amount), coordinate=xy()
            )
        ]
    if verb == "take_screenshot":
        return [DesktopAction(type="screenshot")]
    if verb == "wait":
        return [wait(args.get("seconds", 1))]
    raise AgentError("unsupported Gemini computer action")


class Gemini(Conversation):
    def __init__(self, model: str, max_tokens: int, *, native: bool):
        super().__init__(model, max_tokens, native=native)
        self.path = f"/v1beta/models/{quote(model, safe='')}:generateContent"

    def request(self, observation: Observation) -> Body:
        data = self.encode_frame(observation)
        image = {"inlineData": {"mimeType": self.mime, "data": data}}
        parts: list[Body] = []
        if self.pending:
            for outcome in self.results(observation):
                result: Body = {
                    "name": outcome.call.name,
                    "response": {"output" if outcome.ok else "error": outcome.text},
                }
                if outcome.call.id:
                    result["id"] = outcome.call.id
                parts.append({"functionResponse": result})
            last = parts[-1]["functionResponse"]
            last["parts"] = [image]
            self.remember(observation.step, lambda: last.pop("parts"))
        else:
            parts = [{"text": self.instruction(observation)}, image]
            self.remember(observation.step, lambda: parts.remove(image))
        self.history.append({"role": "user", "parts": parts})
        tools: list[Body] = [
            {
                "computerUse": {
                    "environment": "ENVIRONMENT_DESKTOP",
                }
            }
        ]
        if not self.native:
            tools = []
        if specs := self.schemas():
            tools.append(
                {
                    "functionDeclarations": [
                        {
                            "name": spec["name"],
                            "description": spec["description"],
                            "parametersJsonSchema": spec["parameters"],
                        }
                        for spec in specs
                    ]
                }
            )
        return {
            "contents": self.history,
            "generationConfig": {"maxOutputTokens": self.max_tokens},
            "tools": tools,
        }

    def parse(self, reply: Body) -> Decision:
        candidate = reply["candidates"][0]
        if candidate.get("finishReason", "STOP") != "STOP":
            raise AgentError("incomplete Gemini turn")
        turn = candidate["content"]
        self.history.append(turn)
        parts: list[ContentPart | Call] = []
        for part in turn["parts"]:
            signature = part.get("thoughtSignature")
            if part.get("thought") or signature:
                parts.append(
                    reasoning(
                        part.get("text") if part.get("thought") else None,
                        signature,
                        summarized=bool(part.get("thought")),
                    )
                )
            if "text" in part and not part.get("thought"):
                parts.append(ContentPart(type="text", text=part["text"]))
            if "functionCall" not in part:
                continue
            call = part["functionCall"]
            name = call["name"]
            args = call.get("args", {})
            if (
                call.get("safetyDecision")
                or args.get("safety_decision")
                or args.get("safetyDecision")
            ):
                raise AgentError("computer-use requires human confirmation")
            if self.native and name not in self.extras:
                parts.append(Call(name, call.get("id"), actions(call), args))
            else:
                parts.append(self.function(name, call.get("id"), args))
        return self.decide(parts, reply.get("responseId"), optional_ids=True)
