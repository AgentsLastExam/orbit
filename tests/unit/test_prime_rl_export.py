from __future__ import annotations

import pytest
from atif.v2 import (
    ContentPart,
    MediaSource,
    StepMetrics,
)

from orbit.core.errors import IncompleteTrainingDataError
from orbit.core.trajectory import (
    ORBIT,
    AtifTrajectory,
    TrajectoryBuilder,
    agent_metadata,
)
from orbit.run.exporters import prime_rl_samples

pytestmark = pytest.mark.unit


def trajectory(metrics: StepMetrics) -> AtifTrajectory:
    builder = TrajectoryBuilder(
        trajectory_id="t", agent=agent_metadata(name="agent", version="1", model_name="model")
    )
    builder.add(source="user", content="prompt")
    builder.add(source="agent", content="answer", metrics=metrics)
    return builder.build()


def exact_metrics() -> StepMetrics:
    return StepMetrics(
        prompt_token_ids=[1, 2],
        completion_token_ids=[3, 4],
        logprobs=[-0.1, -0.2],
        extensions={
            ORBIT: {
                "sampled_mask": [False, False, True, True],
                "temperature": 0.7,
            }
        },
    )


def test_exact_training_data_converts_without_retokenization() -> None:
    (sample,) = prime_rl_samples(trajectory(exact_metrics()), env_name="orbit")
    assert sample.token_ids == [1, 2, 3, 4]
    assert sample.mask == [False, False, True, True]
    assert sample.logprobs == [0.0, 0.0, -0.1, -0.2]
    assert sample.temperatures == [0.7] * 4


@pytest.mark.parametrize("media_type", ["image", "audio"])
def test_multimodal_training_data_requires_and_preserves_exact_processor_state(
    media_type: str,
) -> None:
    source = (
        MediaSource(media_type="image/png", uri="blobs/image/example.png")
        if media_type == "image"
        else MediaSource(media_type="audio/wav", uri="blobs/audio/example.wav")
    )
    metrics = exact_metrics().model_copy(
        update={
            "extensions": {
                ORBIT: {
                    "sampled_mask": [False, False, True, True],
                    "temperature": 0.7,
                    "mm_kwargs": {"pixel_values": "provider-owned-reference"},
                    "mm_token_type_ids": [1, 1, 0, 0],
                }
            }
        }
    )
    multimodal = trajectory(metrics)
    multimodal = multimodal.with_root(
        steps=[
            multimodal.root.steps[0].model_copy(
                update={
                    "content": [
                        ContentPart(type="text", text="prompt"),
                        ContentPart(
                            type=media_type,
                            source=source,
                        ),
                    ]
                }
            ),
            multimodal.root.steps[1],
        ]
    )

    (sample,) = prime_rl_samples(multimodal)

    assert sample.mm_kwargs == {"pixel_values": "provider-owned-reference"}
    assert sample.mm_token_type_ids == [1, 1, 0, 0]


@pytest.mark.parametrize("media_type", ["image", "audio"])
def test_multimodal_training_data_rejects_missing_processor_state(media_type: str) -> None:
    source = (
        MediaSource(media_type="image/png", uri="blobs/image/example.png")
        if media_type == "image"
        else MediaSource(media_type="audio/wav", uri="blobs/audio/example.wav")
    )
    multimodal = trajectory(exact_metrics())
    multimodal = multimodal.with_root(
        steps=[
            multimodal.root.steps[0].model_copy(
                update={
                    "content": [
                        ContentPart(
                            type=media_type,
                            source=source,
                        )
                    ]
                }
            ),
            multimodal.root.steps[1],
        ]
    )

    with pytest.raises(IncompleteTrainingDataError, match="multimodal processor"):
        prime_rl_samples(multimodal)


@pytest.mark.parametrize(
    "metrics",
    [
        StepMetrics(),
        exact_metrics().model_copy(update={"logprobs": [-0.1]}),
        exact_metrics().model_copy(
            update={"extensions": {ORBIT: {"sampled_mask": [True], "temperature": 0.7}}}
        ),
    ],
)
def test_incomplete_or_misaligned_training_data_fails(metrics: StepMetrics) -> None:
    with pytest.raises(IncompleteTrainingDataError):
        prime_rl_samples(trajectory(metrics))


def test_training_observations_apply_only_to_later_inputs_and_respect_pruning() -> None:
    from atif.v2 import Action

    from orbit.core.context_replay import remove_images

    b = TrajectoryBuilder(trajectory_id="t", agent=agent_metadata(name="x", version="1"))
    b.add(source="user", content="work")
    b.add(
        source="agent",
        actions=[
            Action(
                action_id="a",
                name="look",
                output=[
                    ContentPart(
                        type="image", source=MediaSource(uri="img.png", media_type="image/png")
                    )
                ],
            )
        ],
        metrics=exact_metrics(),
    )
    assert len(prime_rl_samples(b.build())) == 1
    b.add(source="system", compaction=remove_images([2])[0])
    b.add(source="agent", content="done", metrics=exact_metrics())
    assert len(prime_rl_samples(b.build())) == 2
    b.compact(summary="range unknown")
    assert len(prime_rl_samples(b.build())) == 2
    b.add(source="agent", content="ok", metrics=exact_metrics())
    with pytest.raises(IncompleteTrainingDataError, match="unresolved"):
        prime_rl_samples(b.build())


def test_child_training_evidence_uses_an_independent_context() -> None:
    from atif.v2 import Action

    agent = agent_metadata(name="x", version="1")
    parent = TrajectoryBuilder(trajectory_id="p", agent=agent)
    parent.add(
        source="user",
        content=[
            ContentPart(type="image", source=MediaSource(uri="img.png", media_type="image/png"))
        ],
    )
    parent.add(source="agent", actions=[Action(action_id="a", name="Task")])
    parent.link_child("c", 2, "a")
    child = TrajectoryBuilder(trajectory_id="c", agent=agent)
    child.add(source="agent", content="done", metrics=exact_metrics())
    assert len(prime_rl_samples(parent.build(children=[child.build()]))) == 1


@pytest.mark.parametrize(
    "mask", [[True, True, False, False], [0, 0, 1, 2], [False, False, "1", "1"], []]
)
def test_loss_must_cover_exactly_the_completion(mask: list[object]) -> None:
    metrics = exact_metrics() if mask else StepMetrics()
    metrics.extensions = {ORBIT: {"sampled_mask": mask, "temperature": 1.0}}
    with pytest.raises(IncompleteTrainingDataError):
        prime_rl_samples(trajectory(metrics))


@pytest.mark.parametrize(
    "invalid",
    [
        {"temperature": "warm"},
        {"temperature": -0.1},
        {"mm_token_type_ids": 0},
        {"mm_token_type_ids": [0, 0, 0, "0"]},
        {"mm_kwargs": ["not a mapping"]},
    ],
)
def test_invalid_processor_and_sampling_metadata_are_not_coerced(
    invalid: dict[str, object],
) -> None:
    metrics = exact_metrics()
    metrics.extensions[ORBIT].update(invalid)
    with pytest.raises(IncompleteTrainingDataError):
        prime_rl_samples(trajectory(metrics))
