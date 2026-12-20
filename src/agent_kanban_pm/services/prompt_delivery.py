"""Keep one observed prompt per terminal and claim each reply before sending keys."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update

from agent_kanban_pm.events import EventType, event_bus
from agent_kanban_pm.models import AgentApproval, AgentApprovalStatus, AgentSession, AgentSessionStatus, ApprovalType
from agent_kanban_pm.runtime.prompt_patterns import approval_label, approval_message, prompt_identity

ACK_TIMEOUT = timedelta(seconds=20)


def _notify(db, row, event):
    event_bus.enqueue(
        db,
        event.value,
        {
            "approval_id": row.id,
            "project_id": row.project_id,
            "task_id": row.task_id,
            "session_id": row.session_id,
            "agent_id": row.agent_id,
            "approval_type": row.approval_type.value,
            "title": row.title,
            "message": row.message,
            "command": row.command,
            "status": row.status.value,
        },
        project_id=row.project_id,
        entity_id=row.agent_id,
    )


def _retire(db, row, state, now):
    row.prompt_slot = None
    row.delivery_state = state
    row.delivery_at = now
    if row.status == AgentApprovalStatus.PENDING:
        row.status = AgentApprovalStatus.EXPIRED
        row.resolved_at = now
        row.response_message = "The terminal prompt changed before a decision."
        row.update_version += 1
        _notify(db, row, EventType.AGENT_APPROVAL_RESOLVED)


async def observe_prompt(db, session_id, agent_id, slot, line, kind, previous_id):
    """Reconcile a successful pane capture, returning a one-use delivery claim."""
    now = datetime.now(UTC)
    if not line and not previous_id:
        occupied = await db.scalar(select(AgentApproval.id).where(AgentApproval.prompt_slot == slot))
        if not occupied:
            return {}
    # Serialize observers and decision writers even on SQLite (no SELECT FOR UPDATE).
    locked = await db.execute(
        update(AgentSession)
        .where(AgentSession.id == session_id, AgentSession.agent_id == agent_id, AgentSession.ended_at.is_(None))
        .values(last_seen_at=AgentSession.last_seen_at)
    )
    if not locked.rowcount:
        return {"ended": True}
    session = await db.get(AgentSession, session_id, populate_existing=True)
    row = await db.scalar(
        select(AgentApproval).where(AgentApproval.prompt_slot == slot).execution_options(populate_existing=True)
    )
    retry = False
    if row:
        same = bool(line and row.session_id == session_id and prompt_identity(row.command) == prompt_identity(line))
        if same and row.status == AgentApprovalStatus.PENDING:
            return {"id": row.id}
        if (
            same
            and row.delivery_state in {"sending", "sent"}
            and now - row.delivery_at.replace(tzinfo=UTC) < ACK_TIMEOUT
        ):
            return {"id": row.id}
        if (
            same
            and row.status in {AgentApprovalStatus.APPROVED, AgentApprovalStatus.REJECTED}
            and row.delivery_state == "waiting"
            and row.id == previous_id
        ):
            row.delivery_state = "sending"
            row.delivery_at = now
            return {"id": row.id, "decision": row.status.value}
        retry = same
        # A changed screen confirms the prompt cleared, not execution of the action.
        state = (
            "uncertain"
            if same or row.delivery_state in {"sending", "uncertain"}
            else ("acknowledged" if row.delivery_state == "sent" else "stale")
        )
        _retire(db, row, state, now)
        await db.flush()
    if not line:
        if row and session.status == AgentSessionStatus.BLOCKED:
            other = await db.scalar(
                select(AgentApproval.id)
                .where(
                    AgentApproval.session_id == session.id,
                    or_(AgentApproval.status == AgentApprovalStatus.PENDING, AgentApproval.prompt_slot.is_not(None)),
                )
                .limit(1)
            )
            if not other:
                session.status = AgentSessionStatus.ACTIVE
        return {}
    try:
        approval_type = ApprovalType(kind)
    except ValueError:
        approval_type = ApprovalType.OTHER
    label = f"task #{session.task_id}" if slot.startswith("task:") else slot.split(":", 2)[-1]
    warning = "Previous delivery could not be confirmed. Check the terminal before deciding again.\n\n" if retry else ""
    row = AgentApproval(
        project_id=session.project_id,
        task_id=session.task_id,
        session_id=session.id,
        agent_id=agent_id,
        prompt_slot=slot,
        delivery_state="waiting",
        approval_type=approval_type,
        title=f"{label}: {approval_label(line, kind)}",
        message=warning + approval_message(line, kind),
        command=line,
        status=AgentApprovalStatus.PENDING,
    )
    session.status = AgentSessionStatus.BLOCKED
    db.add(row)
    await db.flush()
    _notify(db, row, EventType.AGENT_APPROVAL_REQUESTED)
    return {"id": row.id}


async def record_delivery(db, slot, approval_id, outcome):
    """Never replay an ambiguous write, even when the sender loses its HTTP response."""
    result = await db.execute(
        update(AgentApproval)
        .where(
            AgentApproval.id == approval_id,
            AgentApproval.prompt_slot == slot,
            AgentApproval.delivery_state == "sending",
        )
        .values(delivery_state=outcome, delivery_at=datetime.now(UTC))
    )
    return bool(result.rowcount)
