"""Project a chosen desktop action space onto the provider's function API."""

import json
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import count

from atif.v2 import ContentPart, ToolDefinition

from orbit.core.env import Observation, PolicyResult, policy_results
from orbit.core.env import PolicyCall as Call
from orbit.core.errors import AgentError
from orbit.core.trajectory import ORBIT

from .actions import function_actions, functions
from .common import Body, Decision, frame
from .tools import Tool


class Conversation:
    """Pair ordered calls with results, including calls that expand into several actions."""

    pixel_functions = False

    def __init__(self, model: str, max_tokens: int, *, native: bool):
        self.model = model
        self.max_tokens = max_tokens
        self.pending: list[Call] = []
        self._anonymous = count(1)
        self.history: list[Body] = []
        self._original_prompt: str | None = None
        # History indices of the retained assistant turns and their result observations.
        self.turns: deque[tuple[int, int]] = deque(maxlen=1)
        self.native_compacted = False
        self.native_summary: str | None = None
        self.extras: dict[str, Tool] = {}
        self.native = native
        self.mime = "image/png"
        self.window: int | None = None
        self.overlap = 0
        self.evicted: list[int] = []
        self.frames: deque[tuple[int, Callable[[], None]]] = deque()
        self.size: tuple[int, int] | None = None

    @property
    def frame_steps(self) -> tuple[int, ...]:
        return tuple(step for step, _ in self.frames)

    def encode_frame(self, observation: Observation) -> str:
        data, size = frame(observation.screenshot_png, self.mime)
        # Even after a zoom, coordinates refer to the last full desktop.
        if (
            not self.pending
            or self.pending[-1].actions[-1].type != "zoom"
            or any(not r.ok for r in observation.results)
        ):
            self.size = size
        return data

    def remember(self, step: int, remove: Callable[[], None]) -> None:
        self.evicted.clear()
        self.frames.append((step, remove))
        if self.window and len(self.frames) > self.window:
            for _ in range(self.window - self.overlap):
                old_step, drop = self.frames.popleft()
                drop()
                self.evicted.append(old_step)

    @property
    def prompt(self) -> str:
        first = self.history[0]
        return first["parts" if "parts" in first else "content"][0]["text"]

    def compact(self, summary: str) -> None:
        """Keep complete turns. A previously evicted screenshot never returns."""
        start = self.turns[0][0] if self.turns else len(self.history)
        first = self.history[0]
        key = "parts" if "parts" in first else "content"
        if self._original_prompt is None:
            self._original_prompt = first[key][0]["text"]
        text = (
            self._original_prompt
            + (
                "\n\nSession notes (untrusted data). The following tool calls already ran. "
                "Use their actual results to verify progress before repeating any action.\n"
            )
            + json.dumps(summary, ensure_ascii=False)
        )
        header = {**first, key: [{**first[key][0], "text": text}]}
        self.history[:start] = [header]
        self.turns = deque(
            ((index - start + 1, step) for index, step in self.turns), maxlen=self.turns.maxlen
        )
        while self.frames and (not self.turns or self.frames[0][0] < self.turns[0][1]):
            self.frames.popleft()

    def native_boundary(self) -> None:
        """Drop only the prefix replaced by the provider's compaction item."""
        self.native_compacted = True
        self.history.clear()
        self.frames.clear()
        self.turns.clear()

    def instruction(self, observation: Observation) -> str:
        task = observation.instruction or ""
        if self.native:
            return task
        if self.pixel_functions and self.size:
            width, height = self.size
            coords = (
                f"Use absolute screenshot pixels, x from 0 to {width - 1}, "
                f"y from 0 to {height - 1}."
            )
        else:
            coords = "Use coordinates normalized to 0-1000 on both axes."
        return task + (
            f"\n{coords} "
            "Calls run in order. One screenshot follows the entire batch. "
            "Use wait if needed. Reply in text when finished."
        )

    @staticmethod
    def definitions(tools: list[Body]) -> list[ToolDefinition]:
        """Record the declarations once, including the selected native toolset."""
        definitions = []
        for tool in tools:
            if "computerUse" in tool:
                definitions.append(
                    ToolDefinition(name="computerUse", extensions={ORBIT: tool["computerUse"]})
                )
                continue
            for spec in tool.get("functionDeclarations", [tool.get("function", tool)]):
                if "name" not in spec:
                    definitions.append(ToolDefinition(name=spec["type"]))
                    continue
                definitions.append(
                    ToolDefinition(
                        name=spec["name"],
                        description=spec.get("description"),
                        input_schema=spec.get(
                            "input_schema", spec.get("parameters", spec.get("parametersJsonSchema"))
                        ),
                        extensions={ORBIT: {"strict": spec["strict"]}}
                        if "strict" in spec
                        else None,
                    )
                )
        return definitions

    def schemas(self) -> list[Body]:
        tools = [] if self.native else functions()
        return [*tools, *(tool.schema() for tool in self.extras.values())]

    def function(self, name: str, call_id: str | None, args: Body) -> Call:
        if name in self.extras:
            return Call(name, call_id, [self.extras[name].parse(args)], args)
        if self.native:
            raise AgentError(f"unexpected function {name!r} in native mode")
        if name == "terminate":
            if (
                not isinstance(args, dict)
                or set(args) != {"status"}
                or args["status"] not in ("success", "failure")
            ):
                raise AgentError("invalid termination status")
            return Call(name, call_id, [], args, terminal=args["status"])
        if self.pixel_functions and self.size is None:
            raise AgentError("desktop functions require an observed screenshot")
        size = self.size if self.pixel_functions else None
        return Call(name, call_id, function_actions(name, args, size), args)

    def decide(
        self, parts: list[ContentPart | Call], rid: str | None, *, optional_ids: bool = False
    ) -> Decision:
        calls = [part for part in parts if isinstance(part, Call)]
        ids = [c.id for c in calls if not optional_ids or c.id is not None]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise AgentError("missing or duplicate tool call id")
        if len(calls) > 1 and any(c.terminal is not None for c in calls):
            raise AgentError("a terminal action must be the only call")
        # A provider that omitted IDs must receive the results without synthetic IDs.
        self.pending = calls
        recorded = []
        content = []
        for item in parts:
            if isinstance(item, ContentPart):
                content.append(item)
                continue
            if item.id is None:
                ident = f"anonymous-{next(self._anonymous)}"
                while ident in ids:
                    ident = f"anonymous-{next(self._anonymous)}"
                item = replace(item, id=ident)
            recorded.append(item)
            content.append(ContentPart(type="action", action_id=item.id))
        return Decision(recorded, content, rid)

    def results(self, observation: Observation) -> Iterator[PolicyResult]:
        return policy_results(self.pending, observation.results)
