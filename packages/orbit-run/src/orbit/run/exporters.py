"""Loss-aware exports from Orbit's canonical episode records."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from atif.v2 import (
    Action,
    ContentPart,
    Step,
)
from pydantic import BaseModel, ConfigDict

from orbit.core.context_replay import apply_context_step
from orbit.core.errors import IncompleteTrainingDataError
from orbit.core.result import ResultRecord
from orbit.core.trajectory import (
    ORBIT,
    AtifTrajectory,
)
from orbit.core.verdict import FINAL_STATUSES, Status

__all__ = [
    "ComputerUseSample",
    "PrimeRlSample",
    "computer_use_samples",
    "harbor_result",
    "harbor_trajectory",
    "prime_rl_samples",
    "prime_verifiers_record",
    "scalar_reward",
]


class ComputerUseSample(BaseModel):
    """Public ATIF context and the next decision. Media remain episode-relative."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context: tuple[Step, ...]
    target: Step


def _check_screenshot(episode: Path, part: ContentPart, checked: set[tuple[str, int]]) -> None:
    source = part.source
    if not source or not source.uri or source.media_type != "image/png":
        raise IncompleteTrainingDataError("invalid screenshot reference")
    match = re.fullmatch(r"blobs/image/sha256-([0-9a-f]{64})\.png", source.uri)
    if not match or source.digest != f"urn:sha256:{match[1]}" or source.size_bytes is None:
        raise IncompleteTrainingDataError("invalid screenshot reference")
    key = (source.uri, source.size_bytes)
    if key in checked:
        return
    try:
        path = (episode / source.uri).resolve(strict=True)
        if not path.is_relative_to(episode):
            raise IncompleteTrainingDataError("invalid screenshot reference")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != match[1] or path.stat().st_size != source.size_bytes:
            raise IncompleteTrainingDataError("corrupt screenshot")
    except OSError as exc:
        raise IncompleteTrainingDataError("missing screenshot") from exc
    checked.add(key)


def _native_ids(step: Step) -> Step:
    """Undo trajectory-local scoping consistently for action markers and results."""
    ids = {
        a.action_id: native
        for a in step.actions
        if (native := (a.extensions or {}).get(ORBIT, {}).get("native_action_id"))
    }
    if not ids:
        return step
    return step.model_copy(
        update={
            "content": [
                p.model_copy(update={"action_id": ids[p.action_id]}) if p.action_id in ids else p
                for p in step.content
            ],
            "actions": [
                a.model_copy(update={"action_id": ids[a.action_id]}) if a.action_id in ids else a
                for a in step.actions
            ],
        }
    )


def _decision(step: Step) -> Step:
    return Step(
        step_id=step.step_id,
        source="agent",
        content=step.content,
        actions=[
            Action(type=a.type, action_id=a.action_id, name=a.name, arguments=a.arguments)
            for a in step.actions
        ],
    )


def computer_use_samples(episode: Path) -> Iterator[ComputerUseSample]:
    """Replay decisions from the root ATIF trajectory and its image blobs alone.

    Tool declarations are shared in trajectory.agent.tools. A decision cannot
    include its own outputs or a provider boundary delivered with its response.
    """
    episode = episode.resolve()
    entry = AtifTrajectory.from_jsonl((episode / "trajectory.jsonl").read_bytes()).root
    agent = entry.trajectory.agent
    if agent.name != "computer-use" or not agent.tools:
        raise IncompleteTrainingDataError(
            "expected a computer-use trajectory with tool definitions"
        )
    history: list[Step] = []
    checked: set[tuple[str, int]] = set()
    for recorded in entry.steps:
        step = _native_ids(recorded)
        if step.source == "agent" and not step.compaction and not step.original_trajectory_id:
            yield ComputerUseSample(context=tuple(history), target=_decision(step))
        if recorded is entry.steps[-1]:
            # No later decision consumes this observation or provider boundary.
            return
        for parts in (step.content, *(a.output for a in step.actions)):
            for part in parts:
                if part.type == "image":
                    _check_screenshot(episode, part, checked)
        try:
            apply_context_step(history, step)
        except ValueError as exc:
            raise IncompleteTrainingDataError(str(exc)) from exc


class PrimeRlSample(BaseModel):
    """The Prime-RL TrainingSample fields Orbit can export without importing Prime."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    token_ids: list[int]
    mask: list[bool]
    logprobs: list[float]
    temperatures: list[float]
    env_name: str
    mm_kwargs: dict[str, Any] | None = None
    mm_token_type_ids: list[int] | None = None


def harbor_trajectory(trajectory: AtifTrajectory) -> bytes:
    """Harbor consumes the canonical ATIF document directly."""
    return trajectory.to_jsonl()


def harbor_result(result: ResultRecord) -> dict[str, Any]:
    """Preserve Harbor's reward map without selecting a headline reward."""
    return {"rewards": dict(result.rewards)} if result.rewards is not None else {"rewards": None}


def scalar_reward(
    result: ResultRecord,
    aggregate: Callable[[dict[str, float]], float],
) -> float:
    """One number for an episode: its rewards aggregated by the caller's policy, zero for the
    agent's own final outcome without rewards, such as ``memory_exhausted``. An episode the
    environment or the Task failed, or whose Run skipped verification, has no score."""
    if result.verification_skipped:
        raise ValueError(f"episode {result.episode_id} has no score: its Run skipped verification")
    if result.rewards is None:
        # A timeout can also stop setup or a verifier, neither of which the agent controls.
        phase = result.failure.phase if result.failure else None
        if result.status in FINAL_STATUSES and (
            result.status != Status.TIMEOUT or phase in (None, "agent")
        ):
            return 0.0
        raise ValueError(f"a {result.status} episode has no score")
    return float(aggregate(dict(result.rewards)))


def prime_verifiers_record(
    trajectory: AtifTrajectory,
    result: ResultRecord,
    transport: tuple[dict[str, Any], ...] | list[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Build a Prime Verifiers v1 wire record without importing that optional project."""
    nodes: list[dict[str, Any]] = []
    step_nodes: dict[tuple[str, int], int] = {}
    for entry in trajectory.trajectories:
        meta = entry.trajectory
        parent = None
        if meta.parent_trajectory_id and meta.parent_step_id:
            parent = step_nodes[meta.parent_trajectory_id, meta.parent_step_id]
        for step in entry.steps:
            parent, step_node = _append_step(nodes, step, parent)
            step_nodes[entry.trajectory_id, step.step_id] = step_node
    links = {
        record["call_id"]: (
            record.get("trajectory_id", trajectory.root.trajectory_id),
            record["step_id"],
        )
        for record in transport
        if record.get("kind") == "trajectory_link"
    }
    calls = [
        _prime_call(record, step_nodes.get(links.get(record.get("call_id"))))
        for record in transport
        # A Judge's calls are verification, not part of the agent's trajectory.
        if record.get("kind") == "call" and record.get("purpose", "agent") == "agent"
    ]
    prompt = next(
        (_text(step.content) for step in trajectory.root.steps if step.source == "user"),
        "",
    )
    return {
        "id": trajectory.root.trajectory_id or result.episode_id,
        "task": {
            "type": "OrbitTask",
            "data": {"name": result.episode_id, "prompt": prompt},
        },
        "agent": {
            "model": trajectory.root.trajectory.agent.model.name
            if trajectory.root.trajectory.agent.model
            else "",
            "name": trajectory.root.trajectory.agent.name,
        },
        "nodes": nodes,
        "calls": calls,
        "rewards": dict(result.rewards or {}),
        "metrics": dict(result.metrics),
        "info": {
            "orbit": {
                "trajectory_id": trajectory.root.trajectory_id,
                # Its empty rewards are no score: nothing checked the episode.
                **({"verification_skipped": True} if result.verification_skipped else {}),
                "phases": [
                    phase.model_dump(mode="json", exclude_none=True) for phase in result.phases
                ],
            }
        },
        "is_completed": True,
        "ok": result.status.value == "completed",
        "stop_condition": result.status.value,
        "errors": (
            []
            if result.failure is None
            else [
                {
                    "type": result.failure.error_type,
                    "message": result.failure.message,
                }
            ]
        ),
    }


def prime_rl_samples(
    trajectory: AtifTrajectory,
    *,
    env_name: str = "",
) -> list[PrimeRlSample]:
    """Export exact observed training evidence; never retokenize ATIF text."""
    samples: list[PrimeRlSample] = []
    for step, context_has_media in _training_steps(trajectory):
        metrics = step.metrics
        assert metrics is not None
        prompt = metrics.prompt_token_ids
        completion = metrics.completion_token_ids
        logprobs = metrics.logprobs
        orbit = (metrics.extensions or {}).get(ORBIT) or {}
        mask = orbit.get("sampled_mask")
        temperatures = orbit.get("temperatures")
        if temperatures is None and "temperature" in orbit:
            temperatures = [orbit["temperature"]] * (len(prompt) + len(completion))
        missing = [
            name
            for name, value in (
                ("prompt_token_ids", prompt),
                ("completion_token_ids", completion),
                ("logprobs", logprobs),
                ("sampled_mask", mask),
                ("temperatures", temperatures),
            )
            if not value
        ]
        if missing:
            raise IncompleteTrainingDataError(
                f"step {step.step_id} lacks exact {', '.join(missing)}"
            )
        token_ids = [*prompt, *completion]
        if any(token < 0 for token in token_ids):
            raise IncompleteTrainingDataError(f"step {step.step_id} has invalid token IDs")
        if len(logprobs) != len(completion) or not all(map(math.isfinite, logprobs)):
            raise IncompleteTrainingDataError(
                f"step {step.step_id} logprobs do not align with completion tokens"
            )
        if not isinstance(mask, list) or len(mask) != len(token_ids):
            raise IncompleteTrainingDataError(
                f"step {step.step_id} sampled_mask does not align with token IDs"
            )
        if any(
            not isinstance(value, int) or value != (index >= len(prompt))
            for index, value in enumerate(mask)
        ):
            raise IncompleteTrainingDataError(
                f"step {step.step_id} sampled_mask does not identify the completion"
            )
        if (
            not isinstance(temperatures, list)
            or len(temperatures) != len(token_ids)
            or any(
                type(t) not in (float, int) or not math.isfinite(t) or t < 0 for t in temperatures
            )
        ):
            raise IncompleteTrainingDataError(
                f"step {step.step_id} temperatures do not align with token IDs"
            )
        mm_kwargs = orbit.get("mm_kwargs")
        mm_token_type_ids = orbit.get("mm_token_type_ids")
        if context_has_media and (mm_kwargs is None or mm_token_type_ids is None):
            raise IncompleteTrainingDataError(
                f"step {step.step_id} lacks exact multimodal processor data"
            )
        if mm_kwargs is not None and not isinstance(mm_kwargs, dict):
            raise IncompleteTrainingDataError(f"step {step.step_id} has invalid multimodal data")
        if mm_token_type_ids is not None and (
            not isinstance(mm_token_type_ids, list)
            or len(mm_token_type_ids) != len(token_ids)
            or any(type(item) is not int for item in mm_token_type_ids)
        ):
            raise IncompleteTrainingDataError(
                f"step {step.step_id} multimodal token types do not align"
            )
        samples.append(
            PrimeRlSample(
                token_ids=token_ids,
                mask=[bool(value) for value in mask],
                logprobs=[0.0] * len(prompt) + [float(value) for value in logprobs],
                temperatures=[float(value) for value in temperatures],
                env_name=env_name,
                mm_kwargs=mm_kwargs,
                mm_token_type_ids=mm_token_type_ids,
            )
        )
    if not samples:
        raise IncompleteTrainingDataError("trajectory contains no exact trainable steps")
    return samples


def _training_steps(trajectory: AtifTrajectory) -> Iterator[tuple[Step, bool]]:
    for entry in trajectory.trajectories:
        has_media = False
        history: list[Step] = []
        decisions = {
            step.step_id
            for step in entry.steps
            if step.source == "agent"
            and not step.original_trajectory_id
            and not step.compaction
            and step.metrics
        }
        for step in entry.steps:
            if not decisions:
                break
            if step.step_id in decisions:
                # Action outputs and trailing summaries affect only later inputs.
                yield step, has_media
                decisions.remove(step.step_id)
            try:
                apply_context_step(history, step)
            except ValueError as exc:
                raise IncompleteTrainingDataError(str(exc)) from exc
            if step.compaction:
                has_media = any(_has_media(item) for item in history)
            else:
                has_media = has_media or _has_media(step)


def _append_step(
    nodes: list[dict[str, Any]],
    step: Step,
    parent: int | None,
) -> tuple[int, int]:
    role = "assistant" if step.source == "agent" or step.actions else step.source
    content = _prime_content(step.content)
    if step.compaction and not content:
        content = step.compaction.summary or ""
    message: dict[str, Any] = {"role": role, "content": content}
    if role == "assistant":
        message["content"] = content or None
        reasoning = "".join(part.reasoning.text or "" for part in step.content if part.reasoning)
        if reasoning:
            message["reasoning_content"] = reasoning
        if step.actions:
            message["tool_calls"] = [
                {
                    "id": call.action_id,
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False, sort_keys=True),
                }
                for call in step.actions
            ]
    nodes.append(
        {
            "parent": parent,
            "message": message,
            "sampled": step.source == "agent"
            and not step.original_trajectory_id
            and not step.compaction,
            "timestamp": _timestamp(step.start_time),
        }
    )
    step_node = parent = len(nodes) - 1
    for action in step.actions:
        content = _prime_content(action.output)
        if not action.output and action.errored is None:
            continue
        nodes.append(
            {
                "parent": parent,
                "message": {
                    "role": "tool",
                    "tool_call_id": action.action_id,
                    "content": content,
                },
                "sampled": False,
                "timestamp": _timestamp(step.start_time),
            }
        )
        parent = len(nodes) - 1
    return parent, step_node


def _prime_call(record: dict[str, Any], node: int | None) -> dict[str, Any]:
    timestamp = _timestamp(record.get("timestamp"))
    latency = max(float(record.get("latency_ms") or 0) / 1000, 0.0)
    stop = {
        "end_turn": "stop",
        "stop_sequence": "stop",
        "max_tokens": "length",
        "tool_use": "tool_calls",
    }.get(record.get("stop_reason"))
    cached = int(record.get("cache_read_tokens") or 0)
    usage = None
    if record.get("disposition") == "forwarded":
        usage = {
            "prompt_tokens": max(int(record.get("input_tokens") or 0) - cached, 0),
            "completion_tokens": int(record.get("output_tokens") or 0),
            "cached_input_tokens": cached or None,
        }
    error = None
    if record.get("disposition") != "forwarded":
        error = {
            "type": "GatewayRefusal" if record.get("disposition") == "refused" else "ProviderError",
            "message": record.get("refusal_limit")
            or record.get("upstream_error")
            or f"upstream status {record.get('upstream_status')}",
            "status_code": record.get("upstream_status"),
        }
    return {
        "node": node,
        "model": record.get("model"),
        "finish_reason": stop,
        "usage": usage,
        "time": {"start": timestamp, "end": timestamp + latency},
        "error": error,
    }


def _prime_content(value: str | list[ContentPart]) -> Any:
    if isinstance(value, str):
        return value
    value = [part for part in value if part.type not in {"reasoning", "action"}]
    if all(part.type == "text" for part in value):
        return _text(value)
    for part in value:
        if part.type not in {"text", "image"}:
            raise ValueError(f"Prime Verifiers v1 cannot represent ATIF {part.type} content")
    return [
        (
            {"type": "text", "text": part.text or ""}
            if part.type == "text"
            else {
                "type": "image_url",
                "image_url": {"url": part.source.uri},
            }
        )
        for part in value
    ]


def _text(value: str | list[ContentPart]) -> str:
    if isinstance(value, str):
        return value
    return "\n".join(part.text or "" for part in value if part.type == "text")


def _timestamp(value: Any) -> float:
    if not isinstance(value, str):
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _has_media(step: Step) -> bool:
    return any(
        part.source is not None
        for parts in [step.content, *(a.output for a in step.actions)]
        for part in parts
    )
