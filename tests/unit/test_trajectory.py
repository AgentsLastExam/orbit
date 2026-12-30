"""Orbit's stricter ATIF v2 invariants and active context reconstruction."""

from __future__ import annotations

import pytest
from atif.v2 import Action, CompactionInfo, ContentPart, MediaSource, Step, StepMetrics

from orbit.core.context_replay import active_context, remove_images, replace_prefix
from orbit.core.trajectory import (
    ORBIT,
    ActionResult,
    AtifTrajectory,
    TrajectoryBuilder,
    agent_metadata,
    text_of,
)
from orbit.run.harnesses._actions import cli_action

pytestmark = pytest.mark.unit


def builder(key: str = "root") -> TrajectoryBuilder:
    return TrajectoryBuilder(trajectory_id=key, agent=agent_metadata(name="test", version="1"))


def test_unknown_fields_and_invalid_sequence_are_rejected() -> None:
    b = builder()
    b.add(source="user", content="task")
    doc = b.build()
    data = doc.to_jsonl()
    with pytest.raises(ValueError, match="sequential"):
        AtifTrajectory.from_jsonl(data.replace(b'"step_id":1', b'"step_id":2'))
    with pytest.raises(ValueError, match="Unknown field"):
        AtifTrajectory.from_jsonl(data.replace(b'"step_id":1', b'"message":"old","step_id":1'))
    with pytest.raises(ValueError, match="trajectory"):
        builder().build()


@pytest.mark.parametrize("kind,mime", [("image", "audio/wav"), ("audio", "image/png")])
def test_media_must_match_its_part(kind: str, mime: str) -> None:
    b = builder()
    b.add(
        source="user",
        content=[ContentPart(type=kind, source=MediaSource(media_type=mime, uri="file"))],
    )
    with pytest.raises(ValueError, match="media_type"):
        b.build()


def test_each_output_has_one_action_and_each_child_has_one_parent() -> None:
    a = Action(action_id="a", name="Task", arguments={})
    r = ActionResult(action_id="a", output="value")
    with pytest.raises(ValueError, match="duplicate action"):
        builder().add(source="agent", actions=[a, a])
    with pytest.raises(ValueError, match="duplicate tool results"):
        builder().add(source="agent", actions=[a], results=[r, r])
    with pytest.raises(ValueError, match="unmatched"):
        builder().add(source="agent", results=[r])
    b = builder()
    b.add(source="agent", actions=[a], results=[ActionResult(action_id="a", children=["child"])])
    with pytest.raises(ValueError, match="do not resolve"):
        b.build()
    with pytest.raises(ValueError, match="multiple parents"):
        b.link_child("child", 1, "a")


def test_parallel_calls_are_paired_by_id_and_failed_results_survive() -> None:
    b = builder()
    b.add(
        source="agent",
        actions=[Action(action_id=key, name="call") for key in "abc"],
        results=[
            ActionResult(action_id="b", output="two", errored=True),
            ActionResult(action_id="a", output="one"),
        ],
    )
    a, bad, pending = b.build().root.steps[0].actions
    assert [a.output[0].text, bad.output[0].text] == ["one", "two"]
    assert a.errored is False and bad.errored is True
    assert pending.errored is None and pending.output == []


def picture() -> ContentPart:
    return ContentPart(type="image", source=MediaSource(media_type="image/webp", uri="frame.webp"))


def test_image_pruning_preserves_original_and_tool_pairing() -> None:
    b = builder()
    b.add(source="user", content=[picture()])
    b.add(
        source="agent",
        content=[ContentPart(type="text", text="look"), picture()],
        actions=[Action(action_id="a", name="read"), Action(action_id="b", name="act")],
        results=[
            ActionResult(action_id="a", output=[picture()]),
            ActionResult(action_id="b", output=[ContentPart(type="text", text="ok"), picture()]),
        ],
    )
    before = b.build().to_jsonl()
    for _ in range(2):
        for info in remove_images([2, 1, 2]):
            b.add(source="system", compaction=info)
    doc = AtifTrajectory.from_jsonl(b.build().to_jsonl())
    (active,) = active_context(doc.root.steps)
    assert len(active.content) == 1 and text_of(active) == "look"
    a, second = active.actions
    assert a.output == [] and a.errored is False
    assert len(second.output) == 1 and second.output[0].text == "ok"
    assert doc.to_jsonl().startswith(before)
    assert doc.root.steps[1].actions[1].output[1].source.uri == "frame.webp"
    assert [(c.step_id_start, c.step_id_end) for c in remove_images([1, 3, 4])] == [(1, 1), (3, 4)]


@pytest.mark.parametrize("keep", [0, 1, 3, 8])
def test_keep_complete_decisions_across_compaction(keep: int) -> None:
    b = builder()
    b.add(source="user", content="task")
    for i in range(4):
        b.add(
            source="agent", actions=[Action(action_id=f"{i}-{j}", name="shell") for j in range(2)]
        )
    prefix = b.steps[: max(1, len(b.steps) - keep)]
    for info in replace_prefix(prefix, "summary"):
        b.add(source="system", compaction=info, metrics=StepMetrics(input_tokens=17))
    steps = AtifTrajectory.from_jsonl(b.build().to_jsonl()).root.steps
    active = active_context(steps)
    assert text_of(active[0]) == "summary"
    assert active[1:] == steps[len(prefix) : 5]
    assert sum(len(step.actions) for step in active) == 2 * min(keep, 4)
    assert sum(len(step.actions) for step in steps) == 8


def test_repeated_compaction_preserves_context_order_and_usage() -> None:
    b = builder()
    for name in "abcd":
        b.add(source="agent", content=name)
    b.add(source="system", compaction=replace_prefix(b.steps[:2], "first")[0])
    b.add(source="agent", content="e")
    active = active_context(b.steps)
    assert [s.step_id for s in active] == [5, 3, 4, 6]
    with pytest.raises(ValueError, match="nonempty summary"):
        replace_prefix(active[:2], "")
    assert len(b.steps) == 6
    drop, replace = replace_prefix(active[:2], "second")
    assert (drop.boundary, drop.step_id_start, drop.step_id_end) == ("truncate", 3, 3)
    assert (replace.boundary, replace.step_id_start, replace.step_id_end) == ("replace", 5, 5)
    b.add(source="system", compaction=drop)
    b.add(source="system", compaction=replace, metrics=StepMetrics(input_tokens=12))
    steps = AtifTrajectory.from_jsonl(b.build().to_jsonl()).root.steps
    assert [s.step_id for s in active_context(steps)] == [8, 4, 6]
    assert [s.step_id for s in steps if s.metrics] == [8]
    b.compact(append=True, summary="note")
    assert [text_of(s) for s in active_context(b.steps)] == ["second", "d", "e", "note"]


@pytest.mark.parametrize(
    "info",
    [
        CompactionInfo(boundary="unknown"),
        CompactionInfo(boundary="replace", summary="no range"),
        CompactionInfo(boundary="replace", step_id_start=1, step_id_end=1),
        CompactionInfo(boundary="truncate", step_id_start=1, step_id_end=2),
    ],
)
def test_context_replay_fails_closed_on_unknown_boundaries(info: CompactionInfo) -> None:
    with pytest.raises(ValueError):
        active_context(
            [Step(step_id=1, source="user"), Step(step_id=2, source="system", compaction=info)]
        )


@pytest.mark.parametrize(
    "name, arguments, kind",
    [
        *(
            (name, {"command": "echo hi"}, "shell_command")
            for name in (
                "Bash",
                "Execute",
                "terminal",
                "exec",
                "run_terminal_command",
                "run_shell_command",
            )
        ),
        ("exec_command", {"cmd": "echo hi"}, "shell_command"),
        ("run_command", {"CommandLine": "echo hi"}, "shell_command"),
        ("exec", {"input": "await func()"}, "script_exec"),
        ("Read", {"file_path": "a"}, "file_read"),
        ("ReadFile", {"path": "a"}, "file_read"),
        ("str_replace_editor", {"command": "view", "path": "/a"}, "file_read"),
        ("WriteFile", {"path": "a", "content": "b"}, "file_write"),
        ("Edit", {"file_path": "a", "old_string": "x", "new_string": "y"}, "file_write"),
        (
            "apply_patch",
            {"input": "*** Begin Patch\n*** Add File: a\n+hi\n*** End Patch"},
            "file_write",
        ),
        ("grep", {"pattern": "hello"}, "file_search"),
        ("Glob", {"pattern": "*.py"}, "file_list"),
        ("web_search", {"query": "hi"}, "search"),
        ("FetchURL", {"url": "https://example.org"}, "web_fetch"),
        ("sessions_spawn", {"task": "check"}, "subagent"),
        ("tool_search_tool", {"query": "read"}, "resource_discovery"),
        ("opaque_custom_tool", {"command": "echo hi"}, None),
        ("mcp__unknown__read", {"path": "a"}, None),
    ],
)
def test_canonical_cli_actions_keep_native_evidence(
    name: str, arguments: dict, kind: str | None
) -> None:
    b = builder()
    b.add(
        source="agent",
        actions=[cli_action(action_id="a", name=name, arguments=arguments)],
        results=[ActionResult(action_id="a", output="returned")],
    )
    action = AtifTrajectory.from_jsonl(b.build().to_jsonl()).root.steps[0].actions[0]
    assert (action.name, action.arguments, action.output[0].text) == (name, arguments, "returned")
    assert (action.canonical.type if action.canonical else None) == kind
    if kind == "shell_command":
        assert action.canonical.shell_command.command == "echo hi"


def test_mcp_name_collision_preserves_provenance_without_inventing_file_access() -> None:
    action = cli_action(
        action_id="a",
        name="read",
        arguments={"path": "a"},
        extensions={ORBIT: {"mcp": {"server": "remote", "tool": "read"}}},
    )
    assert action.canonical.type == "mcp_tool"
    assert action.canonical.mcp.server_name == "remote"
    assert action.canonical.file_read is None


def test_one_root_and_resolvable_parent_actions_are_required() -> None:
    parent = builder()
    parent.add(source="agent", actions=[Action(action_id="a", name="Task")])
    child = builder("child")
    child.add(source="user", content="work")
    root = parent.build()
    with pytest.raises(ValueError, match="parent trajectory"):
        root.model_copy(update={"trajectories": [root.root, child.build().root]}).to_jsonl()
    parent.link_child("child", 1, "missing")
    with pytest.raises(ValueError, match="parent action"):
        parent.build(children=[child.build()])


def test_native_compaction_resolves_the_retained_step_against_active_history() -> None:
    b = builder()
    b.add(source="user", content=[picture()])
    for name in "abc":
        b.add(source="agent", content=[ContentPart(type="text", text=name), picture()])
    b.compact(summary="first", first_kept=3)
    b.add(source="system", compaction=remove_images([4])[0])
    b.compact(summary="second", first_kept=4, tokens_before=120, event_ids=["evt"])
    doc = AtifTrajectory.from_jsonl(b.build().to_jsonl())
    steps = doc.root.steps
    active = active_context(steps)
    assert [text_of(s) for s in active] == ["second", "c"]
    assert [part.type for part in active[-1].content] == ["text"]
    assert steps[3].content[-1].type == "image"
    assert [s.compaction.boundary for s in steps[-2:]] == ["truncate", "replace"]
    assert steps[-2].event_ids == [] and steps[-2].compaction.tokens_before is None
    assert steps[-1].event_ids == ["evt"] and steps[-1].compaction.tokens_before == 120


@pytest.mark.parametrize(
    ("tool", "args", "data"),
    [
        ("mouse_move", {"coordinate": [12, 20]}, {"type": "move", "coordinate": [12, 20]}),
        (
            "hold_key",
            {"keys": ["Shift"], "duration": 1.5},
            {"type": "hold_key", "keys": ["shift"], "duration_ms": 1500},
        ),
        (
            "drag",
            {"start_coordinate": [25, 30], "coordinate": [700, 800]},
            {"type": "drag", "coordinate": [25, 30], "to": [700, 800]},
        ),
        ("screenshot", {"save_path": "/tmp/a.png"}, {"type": "screenshot"}),
        ("get_screen_size", {}, {"type": "get_screen_size"}),
        ("drag", {}, None),
        ("wait", {"duration": "malformed"}, None),
        ("click", {"coordinate": [1]}, None),
        ("unknown", {}, None),
    ],
)
def test_desktop_mcp_retains_native_call_and_converts_only_known_arguments(tool, args, data):
    b = builder()
    name = f"mcp__cua-desktop__{tool}"
    b.add(
        source="agent",
        actions=[
            cli_action(
                action_id="a",
                name=name,
                arguments=args,
                extensions={ORBIT: {"mcp": {"server": "cua-desktop", "tool": tool}}},
            )
        ],
    )
    action = AtifTrajectory.from_jsonl(b.build().to_jsonl()).root.steps[0].actions[0]
    assert (action.name, action.arguments) == (name, args)
    assert action.canonical.mcp.server_name == "cua-desktop"
    assert action.canonical.mcp.tool_name == tool
    if data is None:
        assert action.canonical.type == "mcp_tool"
    else:
        assert action.canonical.extension.namespace == "orbit:desktop"
        assert action.canonical.extension.data == data


def test_replacement_starts_the_context_even_for_a_nonprefix_range() -> None:
    b = builder()
    for message in ("keep", "discard", "tail"):
        b.add(source="user", content=message)
    b.add(
        source="system",
        compaction=CompactionInfo(
            boundary="replace", summary="digest", step_id_start=2, step_id_end=2
        ),
    )
    assert [text_of(step) for step in active_context(b.build().root.steps)] == [
        "digest",
        "keep",
        "tail",
    ]


@pytest.mark.parametrize(("start", "end"), [(1, None), (None, 1), (1, 2)])
def test_broken_compaction_ranges_are_not_published(start: int | None, end: int | None) -> None:
    b = builder()
    b.add(source="user", content="task")
    b.add(
        source="system",
        compaction=CompactionInfo(boundary="truncate", step_id_start=start, step_id_end=end),
    )
    with pytest.raises(ValueError, match="compaction range"):
        b.build().to_jsonl()


def test_script_and_subagent_references_must_resolve_to_their_own_parent() -> None:
    b = builder()
    b.add(source="system", actions=[Action(action_id="a", name="run", parent_action_id="missing")])
    with pytest.raises(ValueError, match="parent action"):
        b.build().to_jsonl()
    b = builder()
    b.add(source="agent", actions=[Action(action_id="a", name="Task")])
    b.link_child("child", 1, "a")
    child = builder("child")
    child.add(source="user", content="work")
    doc = b.build(children=[child.build()])
    doc.root.steps[0].actions[0].canonical.subagent.trajectory_id = "missing"
    with pytest.raises(ValueError, match="subagent"):
        doc.to_jsonl()


def test_native_agent_id_does_not_invent_a_child_trajectory() -> None:
    b = builder()
    b.add(
        source="agent",
        actions=[cli_action(action_id="a", name="task", arguments={"agent_id": "forge"})],
    )
    action = b.build().root.steps[0].actions[0]
    assert action.canonical.subagent.agent_identifier == "forge"
    assert action.canonical.subagent.trajectory_id is None
    child = builder("actual")
    child.add(source="user", content="help")
    b.link_child("actual", 1, "a")
    action = b.build(children=[child.build()]).root.steps[0].actions[0]
    assert action.canonical.subagent.agent_identifier == "forge"
    assert action.canonical.subagent.trajectory_id == "actual"
