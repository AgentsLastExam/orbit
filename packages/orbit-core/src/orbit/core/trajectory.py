"""Orbit's ATIF v2 trajectories document and native-log assembly helpers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any, Literal, Self

import atif
from atif.v2 import (
    Action,
    AgentMetadata,
    AtifTrajectoriesDocument,
    CanonicalAction,
    CanonicalSubagent,
    CompactionInfo,
    ContentPart,
    DocumentMeta,
    ErrorInfo,
    FinalMetrics,
    MediaSource,
    ModelMetadata,
    ReasoningContent,
    Step,
    StepMetrics,
    ToolDefinition,
    Trajectory,
    TrajectoryWithSteps,
)
from pydantic import BaseModel, ConfigDict, model_validator

from orbit.core.blob import BlobRef
from orbit.core.context_replay import active_context, replace_prefix

ORBIT = "orbit:trace"


def media_source(blob: BlobRef) -> MediaSource:
    return MediaSource(
        uri=blob.path,
        digest=f"urn:{blob.sha256}",
        media_type=blob.media_type,
        size_bytes=blob.size_bytes,
    )


def text_of(step: Step) -> str:
    if step.compaction and not step.content:
        return step.compaction.summary or ""
    return "".join(part.text or "" for part in step.content if part.type == "text")


def content_parts(value: str | list[ContentPart] | None) -> list[ContentPart]:
    if isinstance(value, str):
        return [ContentPart(type="text", text=value)]
    return list(value or ())


def agent_metadata(*, name: str, version: str, model_name: str | None = None) -> AgentMetadata:
    return AgentMetadata(
        name=name, version=version, model=ModelMetadata(name=model_name) if model_name else None
    )


class AtifTrajectory(AtifTrajectoriesDocument):
    """One episode, root first, followed by its flat ATIF subagent records."""

    @property
    def root(self) -> TrajectoryWithSteps:
        return self.trajectories[0]

    def with_root(self, **updates: Any) -> Self:
        return self.model_copy(
            update={"trajectories": [self.root.model_copy(update=updates), *self.trajectories[1:]]}
        )

    def with_metadata(self, **updates: Any) -> Self:
        return self.with_root(trajectory=self.root.trajectory.model_copy(update=updates))

    def to_jsonl(self) -> bytes:
        self._check()
        return atif.dumps(self)

    @classmethod
    def from_jsonl(cls, data: bytes) -> Self:
        document = atif.loads(data, unknown="error")
        if not isinstance(document, AtifTrajectoriesDocument):
            raise ValueError("expected an ATIF v2 trajectories document")
        return cls.model_validate(document.model_dump(exclude_none=True))

    # --- validation ---

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.meta.schema_version != "ATIF-v2.0" or self.meta.document_type != "trajectories":
            raise ValueError("expected an ATIF v2 trajectories document")
        if not self.trajectories or any(
            value is not None
            for value in (
                self.root.trajectory.parent_trajectory_id,
                self.root.trajectory.parent_step_id,
                self.root.trajectory.parent_action_id,
            )
        ):
            raise ValueError("expected a root trajectory")
        seen: dict[str, TrajectoryWithSteps] = {}
        children: dict[str, set[str]] = {}
        for entry in self.trajectories:
            key = entry.trajectory_id
            if key in seen:
                raise ValueError("duplicate trajectory ID")
            if seen:
                meta = entry.trajectory
                parent = seen.get(meta.parent_trajectory_id or "")
                number = meta.parent_step_id
                if not parent or not number or not 1 <= number <= len(parent.steps):
                    raise ValueError("unresolved parent trajectory or step")
                if not any(
                    a.action_id == meta.parent_action_id for a in parent.steps[number - 1].actions
                ):
                    raise ValueError("unresolved parent action")
                children.setdefault(parent.trajectory_id, set()).add(key)
            seen[key] = entry
            if not entry.steps:
                raise ValueError("empty trajectory")
            actions: set[str] = set()
            for index, step in enumerate(entry.steps, start=1):
                if step.step_id != index:
                    raise ValueError("step IDs must be sequential from 1")
                if info := step.compaction:
                    start, end = info.step_id_start, info.step_id_end
                    if (start is not None or end is not None) and not (
                        start is not None and end is not None and 1 <= start <= end < index
                    ):
                        raise ValueError("invalid compaction range")
                for action in step.actions:
                    if (
                        action.parent_action_id is not None
                        and action.parent_action_id not in actions
                    ):
                        raise ValueError("unresolved parent action")
                    actions.add(action.action_id)
        for key, entry in seen.items():
            ids = entry.trajectory.child_trajectory_ids
            if len(set(ids)) != len(ids) or set(ids) != children.get(key, set()):
                raise ValueError("unresolved child trajectory")
            for step in entry.steps:
                for action in step.actions:
                    subagent = action.canonical.subagent if action.canonical else None
                    if subagent and subagent.trajectory_id is not None:
                        child = seen.get(subagent.trajectory_id)
                        if not child or (
                            child.trajectory.parent_trajectory_id,
                            child.trajectory.parent_step_id,
                            child.trajectory.parent_action_id,
                        ) != (key, step.step_id, action.action_id):
                            raise ValueError("unresolved canonical subagent")
        errors = [f.message for f in atif.validate_document(self) if f.severity.at_least("ERROR")]
        if errors:
            raise ValueError(", ".join(errors))
        return self


class ActionResult(BaseModel):
    """Pending native log record, matched to an action before emitting a step."""

    model_config = ConfigDict(extra="forbid")
    action_id: str
    output: str | list[ContentPart] | None = None
    children: list[str] | None = None
    errored: bool | None = False
    error: ErrorInfo | None = None
    extensions: dict[str, Any] | None = None


def _finish_action(action: Action, result: ActionResult | None) -> Action:
    if result is None:
        return action
    extensions = dict(action.extensions or {})
    for namespace, fields in (result.extensions or {}).items():
        extensions[namespace] = {**extensions.get(namespace, {}), **fields}
    return action.model_copy(
        update={
            "output": content_parts(result.output),
            "errored": True if result.error is not None else result.errored,
            "error": result.error,
            "extensions": extensions or None,
        }
    )


class TrajectoryBuilder:
    """Join paired native records and assign document-local IDs as evidence arrives."""

    def __init__(
        self,
        *,
        agent: AgentMetadata,
        trajectory_id: str,
        session_id: str | None = None,
        extensions: dict[str, Any] | None = None,
    ) -> None:
        self.agent = agent
        self.trajectory_id = trajectory_id
        self.session_id = session_id
        self.extensions = extensions
        self._steps: list[Step] = []
        self._ids: set[str] = set()
        self._parents: dict[str, tuple[int, str]] = {}

    @property
    def steps(self) -> tuple[Step, ...]:
        return tuple(self._steps)

    @property
    def last_step(self) -> Step | None:
        return self._steps[-1] if self._steps else None

    def add(
        self,
        *,
        source: Literal["system", "user", "agent"],
        content: str | list[ContentPart] = "",
        reasoning: str | None = None,
        reasoning_summarized: bool = False,
        model_name: str | None = None,
        actions: Sequence[Action] | None = None,
        results: Sequence[ActionResult] | None = None,
        metrics: StepMetrics | None = None,
        start_time: str | None = None,
        event_ids: list[str] | None = None,
        extensions: dict[str, Any] | None = None,
        compaction: CompactionInfo | None = None,
        same_response: bool = False,
    ) -> Step:
        pending = {result.action_id: result for result in results or ()}
        if len(pending) != len(results or ()):
            raise ValueError("duplicate tool results")
        parts = content_parts(content) if content else []
        if reasoning:
            parts.insert(
                0,
                ContentPart(
                    type="reasoning",
                    reasoning=ReasoningContent(
                        text=reasoning, summarized=reasoning_summarized or None
                    ),
                ),
            )
        finished: list[Action] = []
        previous = (
            self._steps[-1]
            if same_response and self._steps and self._steps[-1].source == source
            else None
        )
        step_id = previous.step_id if previous else len(self._steps) + 1
        seen: set[str] = set()
        scoped_ids: dict[str, str] = {}
        for action in actions or ():
            key = action.action_id
            if key in seen:
                raise ValueError(f"duplicate action ID {key!r}")
            seen.add(key)
            result = pending.pop(key, None)
            action = _finish_action(action, result)
            if key in self._ids:
                scoped = f"{step_id}-{key}"
                while scoped in self._ids:
                    scoped = f"{step_id}-{scoped}"
                ext = dict(action.extensions or {})
                ext[ORBIT] = {**ext.get(ORBIT, {}), "native_action_id": key}
                action = action.model_copy(update={"action_id": scoped, "extensions": ext})
                scoped_ids[key] = scoped
            self._ids.add(action.action_id)
            if result:
                for child in result.children or ():
                    self.link_child(child, step_id, action.action_id)
            finished.append(action)
        if scoped_ids:
            parts = [
                p.model_copy(update={"action_id": scoped_ids[p.action_id]})
                if p.action_id in scoped_ids
                else p
                for p in parts
            ]
        if pending:
            raise ValueError(f"unmatched tool results {sorted(pending)}")
        if previous:
            if previous.metrics and metrics:
                raise ValueError("multiple usages for one response")
            parts = [*previous.content, *parts]
            finished = [*previous.actions, *finished]
            event_ids = list(dict.fromkeys([*previous.event_ids, *(event_ids or [])]))
            merged = dict(previous.extensions or {})
            for key, values in (extensions or {}).items():
                prior = merged.get(key, {})
                merged[key] = {**prior, **values}
                if "attachments" in prior and "attachments" in values:
                    merged[key]["attachments"] = [*prior["attachments"], *values["attachments"]]
            extensions = merged or None
        model = previous.model if previous else None
        if model_name and (not self.agent.model or model_name != self.agent.model.name):
            model = ModelMetadata(name=model_name)
        step = Step(
            step_id=step_id,
            source=source,
            content=parts,
            actions=finished,
            metrics=previous.metrics if previous and previous.metrics else metrics,
            model=model,
            event_ids=event_ids or [],
            extensions=extensions,
            compaction=compaction,
            start_time=previous.start_time if previous else start_time,
            end_time=start_time if previous else None,
            stop_reason="tools" if finished and source == "agent" else None,
        )
        if previous:
            self._steps[-1] = step
        else:
            self._steps.append(step)
        return step

    def record_prompt(self, text: str, tools: list[ToolDefinition]) -> None:
        """Finalize the instruction after the policy has measured its first frame."""
        if not self._steps or self._steps[0].source != "user":
            raise ValueError("missing initial user step")
        self._steps[0] = self._steps[0].model_copy(update={"content": content_parts(text)})
        self.agent = self.agent.model_copy(update={"tools": tools})

    def compact(
        self,
        *,
        summary: str | None,
        start_time: str | None = None,
        trigger: str | None = None,
        event_ids: list[str] | None = None,
        first_kept: int | None = None,
        append: bool = False,
        metrics: StepMetrics | None = None,
        tokens_before: int | None = None,
    ) -> Step:
        """A native CLI boundary. An undisclosed replaced range stays unknown."""
        boundary = CompactionInfo(
            boundary="append" if append else "replace",
            trigger=trigger,
            summary=summary,
            tokens_before=tokens_before,
        )
        if not append and first_kept is not None and summary and summary.strip():
            # After an earlier replacement the active prefix can contain a newer
            # summary followed by older steps. Resolve IDs in active order.
            try:
                history = active_context(self._steps)
            except ValueError:
                history = []  # A prior opaque boundary also obscures this prefix.
            for index, kept in enumerate(history):
                if kept.step_id != first_kept:
                    continue
                if index == 0:
                    boundary = boundary.model_copy(update={"boundary": "append"})
                else:
                    *drops, replacement = replace_prefix(history[:index], summary)
                    for drop in drops:
                        self.add(source="system", start_time=start_time, compaction=drop)
                    boundary = replacement.model_copy(
                        update={"trigger": trigger, "tokens_before": tokens_before}
                    )
                break
        return self.add(
            source="system",
            start_time=start_time,
            event_ids=event_ids,
            compaction=boundary,
            metrics=metrics,
        )

    def link_child(self, child: str, step_id: int, action_id: str) -> None:
        if child in self._parents:
            raise ValueError(f"multiple parents for subagent {child!r}")
        self._parents[child] = step_id, action_id

    def build(
        self,
        *,
        children: Sequence[AtifTrajectory] | None = None,
        final_metrics: FinalMetrics | None = None,
    ) -> AtifTrajectory:
        child_ids = [child.root.trajectory_id for child in children or ()]
        if set(child_ids) != self._parents.keys():
            raise ValueError("subagent trajectory IDs do not resolve")
        counts = Counter(self._parents.values())
        branches: list[TrajectoryWithSteps] = []
        steps = list(self._steps)
        for child in children or ():
            key = child.root.trajectory_id
            step_id, action_id = self._parents[key]
            linked = child.with_metadata(
                parent_trajectory_id=self.trajectory_id,
                parent_reason="subagent",
                parent_step_id=step_id,
                parent_action_id=action_id,
            )
            branches.extend(linked.trajectories)
            step = steps[step_id - 1]
            actions = []
            for action in step.actions:
                if action.action_id == action_id:
                    existing = action.canonical.subagent if action.canonical else None
                    subagent = existing or CanonicalSubagent()
                    if counts[step_id, action_id] == 1:
                        subagent = subagent.model_copy(update={"trajectory_id": key})
                    canonical = CanonicalAction(
                        type="subagent",
                        subagent=subagent,
                        mcp=action.canonical.mcp if action.canonical else None,
                    )
                    action = action.model_copy(update={"canonical": canonical})
                actions.append(action)
            steps[step_id - 1] = step.model_copy(update={"actions": actions})
        root = TrajectoryWithSteps(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            trajectory=Trajectory(
                agent=self.agent,
                final_metrics=final_metrics,
                child_trajectory_ids=child_ids,
                extensions=self.extensions,
            ),
            steps=steps,
        )
        return AtifTrajectory(
            meta=DocumentMeta(document_type="trajectories"), trajectories=[root, *branches]
        )
