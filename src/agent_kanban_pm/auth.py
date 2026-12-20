"""Caller identity for a single-operator local install.

One human uses an install, so nothing here authorizes anything: the
per-instance token in ``app.py`` is the only gate. This module answers one
question, "who should this action be attributed to?":

- An agent process that calls HTTP may name itself with ``X-Entity-ID``.
- Every other request is the local human owner.

``Entity.role`` is a routing label (which agent handles which job), not a
permission level.
"""

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.db import get_db
from agent_kanban_pm.models import Entity, EntityType, Role


async def local_owner(db: AsyncSession) -> Entity | None:
    """Return the human who runs this install."""
    return (
        await db.execute(
            select(Entity)
            .filter(
                Entity.is_active == True,  # noqa: E712  (SQLAlchemy column comparison)
                Entity.entity_type == EntityType.HUMAN,
            )
            .order_by((Entity.role != Role.OWNER), Entity.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def get_current_entity(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Entity:
    """Resolve the entity an action is attributed to."""
    header = request.headers.get("x-entity-id")
    if header:
        try:
            entity = await db.get(Entity, int(header))
        except ValueError:
            entity = None
        if entity is not None and entity.is_active:
            return entity
    owner = await local_owner(db)
    if owner is None:
        raise HTTPException(
            status_code=503,
            detail="No local user exists yet. Start the server with `kanban run`.",
        )
    return owner


current_actor = get_current_entity


def independent_supervisor(entity: Entity | None, requester_id: int) -> bool:
    return is_supervisor(entity) and (entity.entity_type == EntityType.HUMAN or entity.id != requester_id)


def is_supervisor(entity: Entity | None) -> bool:
    """True for the human and for the agent labelled as orchestrator.

    Not a permission level. The workflow keeps one separation of duties: an
    agent cannot sign off on its own approval request or its own review.
    """
    return entity is not None and (entity.entity_type == EntityType.HUMAN or entity.role in (Role.OWNER, Role.MANAGER))
