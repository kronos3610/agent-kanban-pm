from fastapi import APIRouter, Depends, HTTPException, status, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from sqlalchemy.orm import selectinload
from typing import List, Optional
import logging

from agent_kanban_pm.db import get_db
from agent_kanban_pm.models import (
    Task, Project, Comment, Entity, TaskStatus, TaskLog
)
from agent_kanban_pm.schemas import (
    TaskCreate, TaskUpdate, TaskResponse, TaskDetailResponse,
    CommentCreate, CommentResponse, TaskLogResponse
)
from agent_kanban_pm.auth import (
    get_current_entity,
)
from agent_kanban_pm.events import event_bus, EventType
from agent_kanban_pm.services.tasks import (
    TaskReferenceError,
    TaskTransitionError,
    create_task_record,
    update_task_record,
    assign_task_record,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["tasks"])


async def _parse_optional_json_dict(request: Request, *, allow_empty: bool = False) -> dict:
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON request body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Expected a JSON object")
    return body

@router.post("/tasks", response_model=TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(
    task: TaskCreate,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Create a new task or subtask. Project must be approved (or user must be MANAGER+)."""

    result = await db.execute(select(Project).filter(Project.id == task.project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")


    try:
        db_task = await create_task_record(
            db,
            **task.model_dump(),
            created_by=current_entity.id,
        )
    except TaskReferenceError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await db.commit()
    await db.refresh(db_task, ["assignees"])

    return db_task


@router.get("/tasks", response_model=List[TaskResponse])
async def list_tasks(
    project_id: Optional[int] = None,
    stage_id: Optional[int] = None,
    status: Optional[TaskStatus] = None,
    entity_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db)
):
    """List tasks with optional filters"""
    query = select(Task).options(selectinload(Task.assignees))

    if project_id:
        query = query.filter(Task.project_id == project_id)
    if stage_id:
        query = query.filter(Task.stage_id == stage_id)
    if status:
        query = query.filter(Task.status == status)
    if entity_id:
        query = query.join(Task.assignees).filter(Entity.id == entity_id)

    result = await db.execute(query.order_by(Task.priority.desc(), Task.created_at.desc()))
    tasks = result.scalars().all()
    return tasks


@router.get("/tasks/available", response_model=List[TaskResponse])
async def get_available_tasks(
    db: AsyncSession = Depends(get_db)
):
    """Get all open tasks available for assignment"""
    query = select(Task).options(selectinload(Task.assignees)).filter(
        Task.status.in_([TaskStatus.PENDING, TaskStatus.IN_PROGRESS])
    )
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/tasks/{task_id}", response_model=TaskDetailResponse)
async def get_task(
    task_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Get detailed task information"""
    result = await db.execute(
        select(Task)
        .filter(Task.id == task_id)
        .options(
            selectinload(Task.assignees),
            selectinload(Task.subtasks),
            selectinload(Task.comments).selectinload(Comment.author),
            selectinload(Task.logs)
        )
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    return task


@router.patch("/tasks/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: int,
    task_update: TaskUpdate,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Update task details. Enforces RBAC and optimistic locking."""

    result = await db.execute(
        select(Task).filter(Task.id == task_id).options(selectinload(Task.assignees))
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Optimistic locking
    if task_update.version is not None and task.version != task_update.version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Task was modified by another process. Current version: {task.version}"
        )

    # Enforce task-level access

    # Enforce project approval for non-managers
    project_result = await db.execute(select(Project).filter(Project.id == task.project_id))
    project = project_result.scalar_one_or_none()

    update_data = task_update.model_dump(exclude_unset=True)
    update_data.pop("version", None)
    override_reason = update_data.pop("override_reason", None)

    try:
        mutation = await update_task_record(
            db,
            task,
            current_entity,
            changes=update_data,
            stage_id=(
                task_update.stage_id
                if "stage_id" in update_data
                else None
            ),
            status=(
                task_update.status
                if "status" in update_data
                else None
            ),
            override_reason=override_reason,
        )
    except TaskReferenceError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except TaskTransitionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    transition_state = mutation.transition
    await db.commit()
    await db.refresh(task)

    return task


@router.delete("/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    task_id: int,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Delete a task. Only creator, assignee, or MANAGER+ can delete."""

    result = await db.execute(
        select(Task).filter(Task.id == task_id).options(selectinload(Task.assignees))
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Enforce access: MANAGER+ can delete any task; WORKER can delete only their own
    project = await db.get(Project, task.project_id)

    task_id_to_delete = task.id
    project_id = task.project_id
    await db.execute(update(Task).where(Task.parent_task_id == task_id_to_delete).values(parent_task_id=None))
    await db.delete(task)
    event_bus.enqueue(db,
        EventType.TASK_DELETED.value,
        {"task_id": task_id_to_delete},
        project_id=project_id,
        entity_id=current_entity.id
    )
    await db.commit()
    logger.info(f"Task deleted: {task.title} by {current_entity.name}")


# ============================================================================
# TASK ASSIGNMENT
# ============================================================================

@router.post("/tasks/{task_id}/assign", response_model=TaskResponse)
async def assign_task(
    task_id: int,
    request: Request,
    entity_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Assign a task to an entity. MANAGER+ can assign anyone; WORKER can only self-assign."""

    if entity_id is None:
        body = await _parse_optional_json_dict(request)
        entity_id = body.get("entity_id")
    if entity_id is None:
        raise HTTPException(status_code=400, detail="entity_id is required")

    result = await db.execute(
        select(Task).filter(Task.id == task_id).options(selectinload(Task.assignees))
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Enforce project approval
    project_result = await db.execute(select(Project).filter(Project.id == task.project_id))
    project = project_result.scalar_one_or_none()


    entity_result = await db.execute(select(Entity).filter(Entity.id == entity_id))
    entity = entity_result.scalar_one_or_none()

    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    await assign_task_record(db, task, current_entity, entity, unassign=False)
    await db.commit()
    await db.refresh(task, ["assignees"])

    return task


@router.post("/tasks/{task_id}/self-assign", response_model=TaskResponse)
async def self_assign_task(
    task_id: int,
    request: Request,
    entity_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Self-assign to a task. Any authenticated user can self-assign to approved projects."""

    if entity_id is None:
        body = await _parse_optional_json_dict(request, allow_empty=True)
        entity_id = body.get("entity_id")
    if entity_id is None:
        entity_id = current_entity.id


    result = await db.execute(
        select(Task).filter(Task.id == task_id).options(selectinload(Task.assignees))
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Enforce project approval
    project_result = await db.execute(select(Project).filter(Project.id == task.project_id))
    project = project_result.scalar_one_or_none()

    entity_result = await db.execute(select(Entity).filter(Entity.id == entity_id))
    entity = entity_result.scalar_one_or_none()
    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    await assign_task_record(db, task, current_entity, entity, unassign=False)
    await db.commit()
    await db.refresh(task, ["assignees"])

    return task


@router.delete("/tasks/{task_id}/unassign/{entity_id}", response_model=TaskResponse)
async def unassign_task(
    task_id: int,
    entity_id: int,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Unassign an entity from a task. MANAGER+ can unassign anyone; others can only unassign themselves."""

    result = await db.execute(
        select(Task).filter(Task.id == task_id).options(selectinload(Task.assignees))
    )
    task = result.scalar_one_or_none()

    if not task:
        raise HTTPException(status_code=404, detail="Task not found")


    entity_result = await db.execute(select(Entity).filter(Entity.id == entity_id))
    entity = entity_result.scalar_one_or_none()

    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    await assign_task_record(db, task, current_entity, entity, unassign=True)
    await db.commit()
    await db.refresh(task, ["assignees"])

    return task


# ============================================================================
# COMMENTS
# ============================================================================

@router.post("/comments", response_model=CommentResponse, status_code=status.HTTP_201_CREATED)
async def create_comment(
    comment: CommentCreate,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Add a comment to a task"""

    result = await db.execute(
        select(Task)
        .filter(Task.id == comment.task_id)
        .options(selectinload(Task.assignees))
    )
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")


    project_result = await db.execute(
        select(Project).filter(Project.id == task.project_id)
    )
    project = project_result.scalar_one_or_none()

    db_comment = Comment(
        content=comment.content,
        task_id=comment.task_id,
        author_id=current_entity.id
    )
    db.add(db_comment)
    await db.flush()
    event_bus.enqueue(db,
        EventType.TASK_COMMENTED.value,
        {"task_id": task.id, "comment": db_comment.content},
        project_id=task.project_id,
        entity_id=current_entity.id
    )
    await db.commit()
    await db.refresh(db_comment, ["author"])

    return db_comment


@router.get("/tasks/{task_id}/comments", response_model=List[CommentResponse])
async def get_task_comments(
    task_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Get all comments for a task"""
    result = await db.execute(
        select(Comment)
        .filter(Comment.task_id == task_id)
        .options(selectinload(Comment.author))
        .order_by(Comment.created_at.asc())
    )
    comments = result.scalars().all()
    return comments


@router.get("/tasks/{task_id}/logs", response_model=List[TaskLogResponse])
async def get_task_logs(
    task_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Get all logs for a task"""
    result = await db.execute(
        select(TaskLog)
        .filter(TaskLog.task_id == task_id)
        .order_by(TaskLog.created_at.desc())
    )
    return result.scalars().all()
