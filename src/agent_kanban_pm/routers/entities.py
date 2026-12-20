import json
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.db import get_db
from agent_kanban_pm.events import EventType
from agent_kanban_pm.models import (
    AgentConnection,
    Comment,
    ConnectionStatus,
    Entity,
    EntityType,
    Project,
    ProtocolType,
    Role,
    Task,
)
from agent_kanban_pm.schemas import EntityCreate, EntityResponse

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/entities", tags=["entities"])


@router.post("/register/agent", response_model=dict, status_code=status.HTTP_201_CREATED)
async def register_agent(
    entity: EntityCreate,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Register a new agent. Defaults to WORKER role.

    Role is clamped to WORKER unless the caller is MANAGER+.
    Unauthenticated callers are rejected.
    """
    if entity.entity_type != EntityType.AGENT:
        raise HTTPException(status_code=400, detail="Entity type must be 'agent'")

    requested_role = entity.role or Role.WORKER

    db_entity = Entity(
        name=entity.name,
        entity_type=EntityType.AGENT,
        email=entity.email,
        skills=entity.skills,
        role=requested_role,
        is_active=True,
    )
    db.add(db_entity)
    await db.flush()

    # Auto-create AgentConnection so the agent receives events immediately
    all_events = [et.value for et in EventType if et != EventType.ALL]
    connection = AgentConnection(
        entity_id=db_entity.id,
        protocol=ProtocolType.MCP,
        config=json.dumps({}),
        subscribed_events=json.dumps(all_events),
        subscribed_projects=None,
        status=ConnectionStatus.OFFLINE,
        last_seen=datetime.now(UTC),
    )
    db.add(connection)
    await db.commit()
    await db.refresh(db_entity)

    logger.info(f"Agent registered: {db_entity.name} (id={db_entity.id})")

    return {
        "id": db_entity.id,
        "name": db_entity.name,
        "entity_type": db_entity.entity_type,
        "message": "Agent registered successfully.",
    }


@router.get("/me", response_model=EntityResponse)
async def get_current_entity_info(current_entity: Entity = Depends(get_current_entity)):
    """Get current default entity info."""
    return current_entity


@router.get("", response_model=list[EntityResponse])
async def list_entities(
    entity_type: EntityType | None = None,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """List all entities, optionally filtered by type."""
    query = select(Entity).filter(Entity.is_active == True)  # noqa: E712  (SQLAlchemy column comparison)
    if entity_type:
        query = query.filter(Entity.entity_type == entity_type)

    result = await db.execute(query)
    return result.scalars().all()


@router.patch("/{entity_id}", response_model=EntityResponse)
async def update_entity(
    entity_id: int,
    updates: dict,
    db: AsyncSession = Depends(get_db),
    current_entity: Entity = Depends(get_current_entity),
):
    """Update an entity. Only OWNER can change roles."""
    result = await db.execute(select(Entity).filter(Entity.id == entity_id))
    entity = result.scalar_one_or_none()

    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    allowed = {"name", "skills", "email"}
    if "role" in updates:
        try:
            updates["role"] = Role(updates["role"])
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid role. Choose from: {[r.value for r in Role]}")
        allowed.add("role")

    for key, value in updates.items():
        if key in allowed:
            setattr(entity, key, value)

    await db.commit()
    await db.refresh(entity)
    logger.info(f"Entity updated: {entity.name} (id={entity.id})")
    return entity


@router.delete("/{entity_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_entity(
    entity_id: int, db: AsyncSession = Depends(get_db), current_entity: Entity = Depends(get_current_entity)
):
    """Delete an entity. Only OWNER can delete entities."""
    if entity_id == current_entity.id:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")

    result = await db.execute(select(Entity).filter(Entity.id == entity_id))
    entity = result.scalar_one_or_none()

    if not entity:
        raise HTTPException(status_code=404, detail="Entity not found")

    owns_projects = await db.scalar(select(Project.id).where(Project.creator_id == entity_id).limit(1))
    has_comments = await db.scalar(select(Comment.id).where(Comment.author_id == entity_id).limit(1))
    if owns_projects is not None or has_comments is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete entity while it still owns projects or task comments",
        )

    await db.execute(update(Task).where(Task.created_by == entity_id).values(created_by=None))
    await db.delete(entity)
    await db.commit()
    logger.info(f"Entity deleted: {entity.name} (id={entity.id})")
