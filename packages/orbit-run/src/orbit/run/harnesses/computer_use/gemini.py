"""Desktop generateContent turns adapted from CUA-Lite's Gemini family."""

from urllib.parse import quote

from orbit.core.env import Observation
from orbit.core.errors import AgentError
from orbit.core.trace import DesktopAction

from .common import GRID, PIXELS_PER_CLICK, Body, Decision, chord, frame, point, wait


def actions(call: Body) -> list[DesktopAction]:
    verb = call["name"]
    args = call.get("args", {})
    if call.get("safetyDecision") or args.get("safety_decision") or args.get("safetyDecision"):
        raise AgentError("computer-use requires human confirmation")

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


class Gemini:
    automatic = True

    def __init__(self, model: str, max_tokens: int):
        self.path = f"/v1beta/models/{quote(model, safe='')}:generateContent"
        self.max_tokens = max_tokens
        self.history: list[Body] = []
        self.pending: list[Body] = []

    def request(self, observation: Observation) -> Body:
        png, _ = frame(observation.screenshot_png)
        image = {"inlineData": {"mimeType": "image/png", "data": png}}
        parts: list[Body] = []
        if self.pending:
            for call in self.pending:
                result = {"name": call["name"], "response": {"output": "ok"}}
                if call.get("id"):
                    result["id"] = call["id"]
                parts.append({"functionResponse": result})
            parts[-1]["functionResponse"]["parts"] = [image]
        else:
            parts = [{"text": observation.instruction}, image]
        self.history.append({"role": "user", "parts": parts})
        return {
            "contents": self.history,
            "generationConfig": {"maxOutputTokens": self.max_tokens},
            "tools": [
                {
                    "computerUse": {
                        "environment": "ENVIRONMENT_DESKTOP",
                        "excludedPredefinedFunctions": [
                            "key_down",
                            "key_up",
                            "mouse_down",
                            "mouse_up",
                        ],
                    }
                }
            ],
        }

    def parse(self, reply: Body) -> Decision:
        candidate = reply["candidates"][0]
        if candidate.get("finishReason", "STOP") != "STOP":
            raise AgentError("incomplete Gemini turn")
        turn = candidate["content"]
        self.history.append(turn)
        self.pending = [p["functionCall"] for p in turn["parts"] if "functionCall" in p]
        text = "".join(p["text"] for p in turn["parts"] if "text" in p and not p.get("thought"))
        return Decision(
            [a for call in self.pending for a in actions(call)], text, reply.get("responseId")
        )
