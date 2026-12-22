"""Project a chosen desktop action space onto the provider's function API."""

import json
from collections import deque
from collections.abc import Callable, Iterator
from typing import Literal

from orbit.core.env import ActionResult, Observation
from orbit.core.errors import AgentError

from .actions import function_action, functions
from .common import Body, Call, Decision, Result
from .qwen_cua import QWEN_TOOL, qwen_call
from .tools import Tool

type ActionSpace = Literal["native", "functions", "qwen-cua"]


class Conversation:
    """Pair ordered calls with results, including calls that expand into several actions."""

    pixel_functions = False

    def __init__(self, model: str, max_tokens: int):
        self.model = model
        self.max_tokens = max_tokens
        self.pending: list[Call] = []
        self.history: list[Body] = []
        self._original_prompt: str | None = None
        # History indices of the retained assistant turns and their result observations.
        self.turns: deque[tuple[int, int]] = deque(maxlen=1)
        self.native_compacted = False
        self.native_summary: str | None = None
        self.extras: dict[str, Tool] = {}
        self.space: ActionSpace = "functions"
        self.mime = "image/png"
        self.window: int | None = None
        self.overlap = 0
        self.frames: deque[tuple[int, Callable[[], None]]] = deque()
        self.size: tuple[int, int] | None = None

    @property
    def frame_steps(self) -> tuple[int, ...]:
        return tuple(step for step, _ in self.frames)

    def remember(self, step: int, remove: Callable[[], None]) -> None:
        self.frames.append((step, remove))
        if self.window and len(self.frames) > self.window:
            for _ in range(self.window - self.overlap):
                self.frames.popleft()[1]()

    def compact(self, summary: str) -> None:
        """Keep complete turns. A previously evicted screenshot never returns."""
        start, first_step = self.turns[0]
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
        while self.frames and self.frames[0][0] < first_step:
            self.frames.popleft()

    def native_boundary(self) -> None:
        """Drop only the prefix replaced by the provider's compaction item."""
        self.native_compacted = True
        self.history.clear()
        self.frames.clear()
        self.turns.clear()

    @property
    def native(self) -> bool:
        return self.space == "native"

    def instruction(self, observation: Observation) -> str:
        task = observation.instruction or ""
        if self.native:
            return task
        if self.space == "functions" and self.pixel_functions and self.size:
            width, height = self.size
            coords = (
                f"Use absolute screenshot pixels, x from 0 to {width - 1}, "
                f"y from 0 to {height - 1}."
            )
        else:
            grid = "0-999" if self.space == "qwen-cua" else "0-1000"
            coords = f"Use coordinates normalized to {grid} on both axes."
        return task + (
            f"\n{coords} "
            "Calls run in order. One screenshot follows the entire batch. "
            "Use wait if needed. Reply in text when finished."
        )

    def schemas(self) -> list[Body]:
        tools = []
        if self.space == "functions":
            tools = functions()
        elif self.space == "qwen-cua":
            tools = [QWEN_TOOL]
        return [*tools, *(tool.schema() for tool in self.extras.values())]

    def function(self, name: str, call_id: str | None, args: Body) -> Call:
        if name in self.extras:
            return Call(name, call_id, [self.extras[name].parse(args)])
        if self.space == "qwen-cua" and name == "computer_use":
            return qwen_call(call_id, args, self.size)
        if self.space == "functions":
            if self.pixel_functions and self.size is None:
                raise AgentError("desktop functions require an observed screenshot")
            size = self.size if self.pixel_functions else None
            return Call(name, call_id, [function_action(name, args, size)])
        raise AgentError(f"unexpected function {name!r} for {self.space}")

    def decide(
        self, calls: list[Call], text: str, rid: str | None, *, optional_ids: bool = False
    ) -> Decision:
        ids = [c.id for c in calls if not optional_ids or c.id is not None]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            raise AgentError("missing or duplicate tool call id")
        self.pending = calls
        if any(c.terminal is not None for c in calls):
            if len(calls) != 1:
                raise AgentError("a terminal action must be the only call")
            text = "\n".join(filter(None, [text, calls[0].terminal]))
        return Decision([a for c in calls for a in c.actions], text, rid)

    def results(self, observation: Observation) -> Iterator[Result]:
        results = iter(observation.results)
        failed = False
        for call in self.pending:
            outcomes = [
                next(results, ActionResult(ok=True, text="accepted"))
                for a in call.actions
                if a.type != "screenshot"
            ]
            if failed:
                yield Result(
                    call, False, "Not executed: an earlier computer action in this turn failed."
                )
                continue
            failed = any(not r.ok for r in outcomes)
            yield Result(call, not failed, "\n".join(r.text for r in outcomes) or "captured")
