"""Shared project creation and workspace synchronization helpers."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.events import EventType, event_bus
from agent_kanban_pm.models import (
    Project,
    ProjectWorkspace,
    Stage,
)
from agent_kanban_pm.runtime.default_stages import DEFAULT_STAGES
from agent_kanban_pm.runtime.stage_policy import seed_default_policies


async def sync_primary_workspace(db: AsyncSession, project: Project) -> None:
    """Keep the project's primary ProjectWorkspace aligned with ``project.path``."""
    if not project.path:
        return
    existing = await db.scalar(
        select(ProjectWorkspace)
        .where(
            ProjectWorkspace.project_id == project.id,
            ProjectWorkspace.is_primary == True,  # noqa: E712  (SQLAlchemy column comparison)
        )
        .limit(1)
    )
    if existing is not None:
        existing.root_path = project.path
    else:
        db.add(
            ProjectWorkspace(
                project_id=project.id,
                root_path=project.path,
                label="Primary workspace",
                is_primary=True,
            )
        )


async def create_project_record(
    db: AsyncSession,
    *,
    name: str,
    description: str | None = None,
    path: str | None = None,
    creator_id: int,
) -> Project:
    """Create a project, primary workspace, default stages, policies, and outbox event atomically."""
    project = Project(
        name=name,
        description=description,
        path=path,
        creator_id=creator_id,
    )
    db.add(project)
    await db.flush()

    if project.path:
        db.add(
            ProjectWorkspace(
                project_id=project.id,
                root_path=project.path,
                label="Primary workspace",
                is_primary=True,
            )
        )

    for stage_data in DEFAULT_STAGES:
        db.add(Stage(project_id=project.id, **stage_data))
    await db.flush()

    await seed_default_policies(db, project.id)
    event_bus.enqueue(
        db,
        EventType.PROJECT_CREATED.value,
        {"project_id": project.id, "name": project.name},
        project_id=project.id,
        entity_id=creator_id,
    )
    return project
