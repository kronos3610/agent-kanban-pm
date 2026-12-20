"""MCP tool handlers: tasks."""

import logging

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from agent_kanban_pm.db import async_session_maker
from agent_kanban_pm.events import EventType, event_bus
from agent_kanban_pm.models import Comment, Entity, Project, Stage, Task, TaskStatus
from agent_kanban_pm.services.tasks import (
    TaskReferenceError,
    TaskTransitionError,
    authorize_task_mutation,
    create_task_record,
    update_task_record,
)

logger = logging.getLogger(__name__)


class TaskHandlers:
    """Mixin for KanbanMCPServer."""

    async def _handle_create_task(self, args: dict) -> dict:
        """Create a new task using ORM."""
        async with async_session_maker() as db:
            # Verify project is approved before allowing task creation
            project_result = await db.execute(select(Project).filter(Project.id == args["project_id"]))
            project = project_result.scalar_one_or_none()
            if not project:
                return {"error": "Project not found"}

            stage_id = await db.scalar(
                select(Stage.id)
                .where(Stage.project_id == args["project_id"], Stage.workflow_key == "to_do")
                .order_by(Stage.order, Stage.id)
                .limit(1)
            )
            if stage_id is None:
                return {"error": "No To Do stage configured for this project"}

            creator_id = self.caller_entity.id
            try:
                task = await create_task_record(
                    db,
                    title=args["title"],
                    description=args.get("description", ""),
                    status=TaskStatus.PENDING,
                    project_id=args["project_id"],
                    stage_id=stage_id,
                    required_skills=args.get("required_skills", ""),
                    priority=args.get("priority", 0),
                    created_by=creator_id,
                )
            except TaskReferenceError as exc:
                return {"error": str(exc)}
            await db.commit()
            await db.refresh(task)

            return {"success": True, "task_id": task.id, "title": task.title}

    async def _handle_get_tasks(self, args: dict) -> list:
        """Get tasks with filters using ORM."""
        async with async_session_maker() as db:
            query = select(Task).options(selectinload(Task.assignees))
            if "project_id" in args:
                query = query.filter(Task.project_id == args["project_id"])
            if "status" in args:
                query = query.filter(Task.status == args["status"])
            if args.get("assigned_to_me"):
                query = query.join(Task.assignees).filter(Entity.id == self.caller_entity.id)

            result = await db.execute(query.order_by(Task.priority.desc()))
            tasks = result.scalars().unique().all()

            return [
                {
                    "id": t.id,
                    "title": t.title,
                    "description": t.description,
                    "status": str(t.status),
                    "project_id": t.project_id,
                    "stage_id": t.stage_id,
                    "priority": t.priority,
                    "assignees": [a.name for a in t.assignees],
                }
                for t in tasks
            ]

    async def _handle_get_my_tasks(self, args: dict) -> list:
        """Get tasks assigned to the authenticated caller."""
        agent_id = self.caller_entity.id
        async with async_session_maker() as db:
            query = (
                select(Task).join(Task.assignees).filter(Entity.id == agent_id).options(selectinload(Task.assignees))
            )
            if "status" in args:
                query = query.filter(Task.status == args["status"])

            result = await db.execute(query.order_by(Task.priority.desc()))
            tasks = result.scalars().unique().all()

            return [
                {
                    "id": t.id,
                    "title": t.title,
                    "description": t.description,
                    "status": str(t.status),
                    "project_id": t.project_id,
                    "stage_id": t.stage_id,
                    "priority": t.priority,
                    "assignees": [a.name for a in t.assignees],
                }
                for t in tasks
            ]

    async def _handle_get_task_details(self, args: dict) -> dict:
        """Get detailed task information."""
        async with async_session_maker() as db:
            result = await db.execute(
                select(Task)
                .filter(Task.id == args["task_id"])
                .options(
                    selectinload(Task.assignees),
                    selectinload(Task.subtasks),
                    selectinload(Task.comments),
                    selectinload(Task.logs),
                )
            )
            task = result.scalar_one_or_none()

            if not task:
                return {"error": "Task not found"}

            return {
                "id": task.id,
                "title": task.title,
                "description": task.description,
                "status": str(task.status),
                "project_id": task.project_id,
                "stage_id": task.stage_id,
                "priority": task.priority,
                "assignees": [{"id": a.id, "name": a.name} for a in task.assignees],
                "comments": [
                    {
                        "id": c.id,
                        "content": c.content,
                        "author_id": c.author_id,
                        "created_at": c.created_at.isoformat() if c.created_at else None,
                    }
                    for c in task.comments
                ],
                "logs": [
                    {
                        "id": log.id,
                        "message": log.message,
                        "log_type": log.log_type,
                        "created_at": log.created_at.isoformat() if log.created_at else None,
                    }
                    for log in task.logs
                ],
            }

    async def _handle_move_task(self, args: dict) -> dict:
        """Move a task using ORM and publish event."""
        task_id = args["task_id"]
        stage_id = args.get("stage_id")
        status = args.get("status")

        async with async_session_maker() as db:
            result = await db.execute(select(Task).filter(Task.id == task_id))
            task = result.scalar_one_or_none()
            if not task:
                return {"error": "Task not found"}
            expected_version = args.get("version")
            if expected_version is not None and expected_version != task.version:
                return {"error": f"Task changed concurrently; current version is {task.version}", "conflict": True}

            try:
                await update_task_record(
                    db,
                    task,
                    self.caller_entity,
                    changes={},
                    stage_id=stage_id,
                    status=status,
                    override_reason=args.get("override_reason"),
                )
            except (TaskReferenceError, TaskTransitionError, ValueError) as exc:
                return {"error": str(exc), "transition_blocked": True}
            await db.commit()

            return {"success": True, "task_id": task_id, "new_stage_id": task.stage_id, "status": task.status.value}

    async def _handle_assign_task(self, args: dict) -> dict:
        """Assign an entity to a task using ORM and publish event."""
        task_id = args["task_id"]
        entity_id = args.get("entity_id")

        async with async_session_maker() as db:
            result = await db.execute(select(Task).filter(Task.id == task_id).options(selectinload(Task.assignees)))
            task = result.scalar_one_or_none()
            if not task:
                return {"error": "Task not found"}

            # Project approval check (P0-2)
            project_result = await db.execute(select(Project).filter(Project.id == task.project_id))
            project_result.scalar_one_or_none()

            # Self-assign if no entity_id provided
            if entity_id is None:
                entity_id = self._target_agent_id(args)

            entity_result = await db.execute(select(Entity).filter(Entity.id == entity_id))
            entity = entity_result.scalar_one_or_none()
            if not entity:
                return {"error": "Entity not found"}

            from agent_kanban_pm.services.tasks import assign_task_record

            await assign_task_record(
                db, task, self.caller_entity, entity, role=args.get("role"), override_reason=args.get("override_reason")
            )
            await db.commit()

            return {"success": True, "task_id": task_id, "entity_id": entity_id, "entity_name": entity.name}

    async def _handle_add_comment(self, args: dict) -> dict:
        """Add a comment to a task."""
        async with async_session_maker() as db:
            task_res = await db.execute(select(Task).filter(Task.id == args["task_id"]))
            task = task_res.scalar_one_or_none()
            if not task:
                return {"error": "Task not found"}
            await authorize_task_mutation(db, self.caller_entity, task.project_id, task)

            author_id = self._target_agent_id(args)
            comment = Comment(content=args["content"], task_id=args["task_id"], author_id=author_id)
            db.add(comment)
            await db.flush()
            event_bus.enqueue(
                db,
                EventType.TASK_COMMENTED.value,
                {"task_id": task.id, "comment": comment.content},
                project_id=task.project_id,
                entity_id=author_id,
            )
            await db.commit()
            await db.refresh(comment)

            return {"success": True, "comment_id": comment.id, "task_id": args["task_id"]}
