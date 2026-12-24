import os
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.db import get_db
from agent_kanban_pm.events import EventType, event_bus
from agent_kanban_pm.models import Entity, Project
from agent_kanban_pm.schemas import ProjectCreate, ProjectResponse, ProjectUpdate
from agent_kanban_pm.services.projects import create_project_record, sync_primary_workspace

router = APIRouter(include_in_schema=False)


async def _parse_json_dict(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON request body") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="Expected a JSON object")
    return body


def _checked_folder(path: str | None) -> str | None:
    """Accept a typed or pasted workspace path: expand ``~``, require an existing folder."""
    if not path or not path.strip():
        return None
    folder = Path(path.strip()).expanduser()
    if not folder.is_absolute():
        raise HTTPException(status_code=422, detail=f"Use a full path to the folder (got '{path.strip()}')")
    if not folder.is_dir():
        raise HTTPException(status_code=422, detail=f"Folder not found: {folder}")
    return os.path.normpath(folder)


@router.patch("/ui/projects/{project_id}/edit")
async def ui_edit_project(
    project_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Edit a project from the UI."""
    body = await _parse_json_dict(request)
    try:
        project_update = ProjectUpdate.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid project update: {exc}")

    result = await db.execute(select(Project).filter(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    update_data = project_update.model_dump(exclude_unset=True)
    if "path" in update_data:
        update_data["path"] = _checked_folder(update_data["path"])
    for field, value in update_data.items():
        setattr(project, field, value)
    if "path" in update_data:
        await sync_primary_workspace(db, project)

    project.updated_at = datetime.now(UTC)
    event_bus.enqueue(
        db,
        EventType.PROJECT_UPDATED.value,
        {"project_id": project.id, "name": project.name},
        project_id=project.id,
        entity_id=current_entity.id,
    )
    await db.commit()

    return {"ok": True}


@router.delete("/ui/projects/{project_id}")
async def ui_delete_project(
    project_id: int,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Delete a project from the UI. Only OWNER can delete projects."""
    result = await db.execute(select(Project).filter(Project.id == project_id))
    project = result.scalar_one_or_none()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    project_id_to_delete = project.id
    await db.delete(project)
    event_bus.enqueue(
        db,
        EventType.PROJECT_DELETED.value,
        {"project_id": project_id_to_delete},
        project_id=project_id_to_delete,
        entity_id=current_entity.id,
    )
    await db.commit()

    return {"ok": True}


@router.post("/ui/projects/create", response_model=ProjectResponse)
async def ui_create_project(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Create a new project from the UI. Defaults to PENDING; MANAGER+ auto-approves."""
    body = await _parse_json_dict(request)
    name = str(body.get("name") or "").strip()
    description = str(body.get("description") or "").strip()
    path = _checked_folder(str(body.get("path") or ""))
    if not name:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Project name is required")
    try:
        validated = ProjectCreate(name=name, description=description, path=path)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=f"Invalid project: {exc}")

    project = await create_project_record(
        db,
        name=validated.name,
        description=validated.description,
        path=validated.path,
        creator_id=current_entity.id,
    )
    await db.commit()
    await db.refresh(project)

    return project
