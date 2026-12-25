"""The board is plain by default; strict workflow is an opt-in that enforces the stage policies.

The rest of the suite exercises strict mode (tests/conftest.py exports KANBAN_STRICT_WORKFLOW=1). Everything
here states the mode it runs in, so a change to either default shows up as a failure in this file.
"""

import json

import pytest
from sqlalchemy import select

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.events import EventBus, EventType
from agent_kanban_pm.models import AgentSessionStatus, Project, StagePolicy, Task, TaskLog
from agent_kanban_pm.runtime import preferences
from agent_kanban_pm.runtime.assignment_launcher import AssignmentLauncher
from agent_kanban_pm.runtime.preferences import Preferences, RoleAssignment, RoleConfig, WorkflowConfig
from agent_kanban_pm.runtime.scheduler import dispatch_launches, request_launch
from test_lifecycle_chain import chain, finish  # noqa: F401  (imported for its side effects or fixtures)
from test_transition_parity import move


@pytest.fixture
def plain_board(monkeypatch):
    monkeypatch.setenv("KANBAN_STRICT_WORKFLOW", "0")


@pytest.fixture
def strict_board(monkeypatch):
    monkeypatch.setenv("KANBAN_STRICT_WORKFLOW", "1")


async def require_orchestrator_moves(project_id):
    """The shipped stage policies reserve every move for the orchestrator or a human."""
    async with async_session_maker() as db:
        for policy in (await db.execute(select(StagePolicy).where(StagePolicy.project_id == project_id))).scalars():
            policy.requires_orchestrator_move = True
        await db.commit()


# --- the switch itself -------------------------------------------------------------------------------


def test_strict_workflow_is_off_by_default(monkeypatch):
    monkeypatch.delenv("KANBAN_STRICT_WORKFLOW", raising=False)
    monkeypatch.setattr(preferences, "load_preferences", lambda: None)
    assert preferences.is_strict_workflow() is False
    monkeypatch.setattr(preferences, "load_preferences", Preferences)
    assert preferences.is_strict_workflow() is False


def test_strict_workflow_comes_from_preferences_and_the_environment_wins(monkeypatch):
    monkeypatch.delenv("KANBAN_STRICT_WORKFLOW", raising=False)
    monkeypatch.setattr(preferences, "load_preferences", lambda: Preferences(workflow=WorkflowConfig(strict=True)))
    assert preferences.is_strict_workflow() is True
    monkeypatch.setenv("KANBAN_STRICT_WORKFLOW", "0")
    assert preferences.is_strict_workflow() is False
    monkeypatch.setattr(preferences, "load_preferences", Preferences)
    monkeypatch.setenv("KANBAN_STRICT_WORKFLOW", "true")
    assert preferences.is_strict_workflow() is True


def test_set_strict_workflow_keeps_the_rest_of_the_file(monkeypatch, tmp_path):
    monkeypatch.setattr(preferences, "PREFERENCES_PATH", tmp_path / "preferences.yaml")
    monkeypatch.setattr(preferences, "_cache", None)
    monkeypatch.delenv("KANBAN_STRICT_WORKFLOW", raising=False)
    preferences.save_preferences(Preferences(roles=RoleConfig(worker=RoleAssignment(agent="claude"))))
    preferences.set_strict_workflow(True)
    reloaded = preferences.load_preferences()
    assert reloaded.workflow.strict is True
    assert reloaded.get_role_assignments()["worker"].agent == "claude"
    preferences.set_strict_workflow(False)
    assert preferences.is_strict_workflow() is False


# --- moves -------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("interface", ["rest", "ui", "mcp"])
async def test_plain_board_lets_a_person_move_a_card_without_an_override(chain, plain_board, interface):
    task_id, agent_id, agent_name, stages, launches = chain
    await AssignmentLauncher().launch_for_assignment(task_id, agent_id, "worker")
    async with async_session_maker() as db:
        owner_id = (await db.get(Project, (await db.get(Task, task_id)).project_id)).creator_id
    result = await move(interface, task_id, owner_id, stages[2])
    assert not isinstance(result, dict) or not result.get("error"), result
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("interface", ["rest", "ui", "mcp"])
async def test_plain_board_lets_a_person_finish_a_card_without_review_evidence(chain, plain_board, interface):
    task_id, agent_id, agent_name, stages, launches = chain
    async with async_session_maker() as db:
        owner_id = (await db.get(Project, (await db.get(Task, task_id)).project_id)).creator_id
    result = await move(interface, task_id, owner_id, stages[3])
    assert not isinstance(result, dict) or not result.get("error"), result
    async with async_session_maker() as db:
        task = await db.get(Task, task_id)
        assert task.stage_id == stages[3]
        assert task.status.value == "completed"
        logs = list((await db.execute(select(TaskLog).where(TaskLog.task_id == task_id))).scalars())
        assert not any("override" in row.message.lower() for row in logs)


@pytest.mark.asyncio
async def test_strict_workflow_still_asks_for_an_override_reason(chain, strict_board):
    task_id, agent_id, agent_name, stages, launches = chain
    async with async_session_maker() as db:
        owner_id = (await db.get(Project, (await db.get(Task, task_id)).project_id)).creator_id
    blocked = await move("ui", task_id, owner_id, stages[3])
    assert isinstance(blocked, dict) and "override reason" in blocked.get("error", "").lower(), blocked
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[0]
    allowed = await move("ui", task_id, owner_id, stages[3], override_reason="Checked by hand.")
    assert not isinstance(allowed, dict) or not allowed.get("error"), allowed


# --- what happens when the worker finishes -----------------------------------------------------------


@pytest.mark.asyncio
async def test_plain_board_moves_a_finished_worker_to_review(chain, plain_board):
    task_id, agent_id, agent_name, stages, launches = chain
    await require_orchestrator_moves(await _project_id(task_id))
    worker_id = await AssignmentLauncher().launch_for_assignment(task_id, agent_id, "worker")
    worker = await finish(worker_id, agent_name)
    assert worker.status == AgentSessionStatus.DONE
    async with async_session_maker() as db:
        task = await db.get(Task, task_id)
        assert task.stage_id == stages[2]
        assert task.status.value == "in_review"


@pytest.mark.asyncio
async def test_strict_workflow_leaves_orchestrator_only_cards_for_the_orchestrator(chain, strict_board):
    task_id, agent_id, agent_name, stages, launches = chain
    worker_id = await AssignmentLauncher().launch_for_assignment(task_id, agent_id, "worker")
    await require_orchestrator_moves(await _project_id(task_id))
    await finish(worker_id, agent_name)
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[1]
        logs = list((await db.execute(select(TaskLog).where(TaskLog.task_id == task_id))).scalars())
        assert any("Automatic transition blocked" in row.message for row in logs)


@pytest.mark.asyncio
async def test_plain_board_finishes_when_the_reviewers_you_set_up_are_done(chain, plain_board, monkeypatch):
    """Only a tester is configured, so the card is Done once the tester hands off: no diff review or PR is awaited."""
    task_id, agent_id, agent_name, stages, launches = chain
    await require_orchestrator_moves(await _project_id(task_id))
    assignment = RoleAssignment(agent=agent_name)
    tester_only = Preferences(roles=RoleConfig(worker=assignment, test=assignment))
    for target in (
        "agent_kanban_pm.runtime.assignment_launcher.load_preferences",
        "agent_kanban_pm.runtime.preferences.load_preferences",
        "agent_kanban_pm.runtime.review_gate.load_preferences",
        "agent_kanban_pm.runtime.stage_entry.load_preferences",
    ):
        monkeypatch.setattr(target, lambda: tester_only, raising=False)
    launcher = AssignmentLauncher()
    worker = await finish(await launcher.launch_for_assignment(task_id, agent_id, "worker"), agent_name)
    async with async_session_maker() as db:
        assert (await db.get(Task, task_id)).stage_id == stages[2]
    bus = EventBus()
    bus.subscribe(EventType.TASK_ASSIGNED.value, request_launch)
    while await bus.dispatch_pending():
        pass
    await dispatch_launches(launcher)
    async with async_session_maker() as db:
        from agent_kanban_pm.models import LaunchRequest

        requests = list((await db.execute(select(LaunchRequest).where(LaunchRequest.task_id == task_id))).scalars())
        roles = sorted(row.role or "" for row in requests)
        assert roles == ["test"], roles
        test_session_id = requests[0].session_id
    tester = await finish(test_session_id, agent_name)
    assert tester.source_session_id == worker.id
    async with async_session_maker() as db:
        task = await db.get(Task, task_id)
        assert task.stage_id == stages[3]
        assert task.status.value == "completed"
        payloads = [json.loads(row.payload) for row in await _pending_events(db)]
        assert any(
            event["event_type"] == EventType.TASK_COMPLETED.value and event["data"].get("task_id") == task_id
            for event in payloads
        )


async def _project_id(task_id):
    async with async_session_maker() as db:
        return (await db.get(Task, task_id)).project_id


async def _pending_events(db):
    from agent_kanban_pm.models import OutboxEvent

    return list((await db.execute(select(OutboxEvent))).scalars())


# --- what a launch inherits from the move that queued it ----------------------------------------------


async def _assignment_intents(task_id, stage_id):
    from agent_kanban_pm.models import OutboxEvent

    async with async_session_maker() as db:
        events = [json.loads(row.payload) for row in (await db.execute(select(OutboxEvent))).scalars()]
    return [
        event["data"]
        for event in events
        if event["event_type"] == EventType.TASK_ASSIGNED.value
        and event["data"].get("task_id") == task_id
        and event["data"].get("stage_id") == stage_id
    ]


@pytest.mark.asyncio
async def test_a_persons_override_reason_travels_with_the_launch_their_move_queues(chain, strict_board):
    """Otherwise the launch is blocked by the very gate the person just chose to override, and Retry cannot help."""
    task_id, agent_id, agent_name, stages, launches = chain
    async with async_session_maker() as db:
        owner_id = (await db.get(Project, (await db.get(Task, task_id)).project_id)).creator_id
    result = await move("ui", task_id, owner_id, stages[2], override_reason="Reviewed by hand, go ahead.")
    assert not isinstance(result, dict) or not result.get("error"), result
    intents = await _assignment_intents(task_id, stages[2])
    assert len(intents) == 3
    assert {intent["override_reason"] for intent in intents} == {"Reviewed by hand, go ahead."}


@pytest.mark.asyncio
async def test_a_plain_board_move_queues_launches_with_no_override(chain, plain_board):
    task_id, agent_id, agent_name, stages, launches = chain
    async with async_session_maker() as db:
        owner_id = (await db.get(Project, (await db.get(Task, task_id)).project_id)).creator_id
    result = await move("ui", task_id, owner_id, stages[2])
    assert not isinstance(result, dict) or not result.get("error"), result
    intents = await _assignment_intents(task_id, stages[2])
    assert len(intents) == 3
    assert all("override_reason" not in intent for intent in intents)


@pytest.mark.asyncio
async def test_a_workers_automatic_advance_never_carries_an_override(chain, plain_board):
    task_id, agent_id, agent_name, stages, launches = chain
    worker_id = await AssignmentLauncher().launch_for_assignment(task_id, agent_id, "worker")
    await finish(worker_id, agent_name)
    intents = await _assignment_intents(task_id, stages[2])
    assert len(intents) == 3
    assert all("override_reason" not in intent for intent in intents)
