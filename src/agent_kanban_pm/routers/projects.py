from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from typing import List, Optional
from datetime import UTC, datetime
import logging

from agent_kanban_pm.db import get_db
from agent_kanban_pm.models import Project, Stage, Task, ApprovalStatus, Entity
from agent_kanban_pm.schemas import (
    ProjectCreate, ProjectUpdate, ProjectResponse, ProjectDetailResponse
)
from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.events import event_bus, EventType
from agent_kanban_pm.services.projects import create_project_record, sync_primary_workspace

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/projects", tags=["projects"])


@router.post("", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    project: ProjectCreate,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Create a new project."""
    db_project = await create_project_record(
        db,
        name=project.name,
        description=project.description,
        path=project.path,
        creator_id=current_entity.id,
    )
    await db.commit()
    await db.refresh(db_project)

    return db_project


@router.get("", response_model=List[ProjectResponse])
async def list_projects(
    db: AsyncSession = Depends(get_db)
):
    """List all projects."""
    query = select(Project)

    result = await db.execute(query.order_by(Project.created_at.desc()))
    projects = result.scalars().all()
    return projects


@router.get("/{project_id}", response_model=ProjectDetailResponse)
async def get_project(
    project_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Get detailed project information including stages and tasks"""
    result = await db.execute(
        select(Project)
        .filter(Project.id == project_id)
        .options(
            selectinload(Project.stages).selectinload(Stage.tasks).selectinload(Task.assignees),
            selectinload(Project.tasks).selectinload(Task.assignees)
        )
    )
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    return project


@router.patch("/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: int,
    project_update: ProjectUpdate,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Update project details."""

    result = await db.execute(select(Project).filter(Project.id == project_id))
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    update_data = project_update.model_dump(exclude_unset=True)
    for field, value in update_data.items():
        setattr(project, field, value)
    if "path" in update_data:
        await sync_primary_workspace(db, project)

    project.updated_at = datetime.now(UTC)
    event_bus.enqueue(db,
        EventType.PROJECT_UPDATED.value,
        {"project_id": project.id, "name": project.name},
        project_id=project.id,
        entity_id=current_entity.id
    )
    await db.commit()
    await db.refresh(project)
    logger.info(f"Project updated: {project.name} by {current_entity.name}")

    return project


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_project(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity)
):
    """Delete a project."""
    result = await db.execute(select(Project).filter(Project.id == project_id))
    project = result.scalar_one_or_none()

    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    project_id_to_delete = project.id
    await db.delete(project)
    event_bus.enqueue(db,
        EventType.PROJECT_DELETED.value,
        {"project_id": project_id_to_delete},
        project_id=project_id_to_delete,
        entity_id=current_entity.id
    )
    await db.commit()
    logger.info(f"Project deleted: {project.name} by {current_entity.name}")
