import asyncio

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_kanban_pm.models import (
    Entity,
    EntityType,
    Role,
)


def _role_to_entity_role(role_name: str) -> Role:
    return Role.MANAGER if role_name == "orchestrator" else Role.WORKER


async def _role_assignment_payload(*, probe=False):
    import shutil

    from agent_kanban_pm.runtime.adapter_loader import load_all_adapters
    from agent_kanban_pm.runtime.model_catalog import cli_catalog
    from agent_kanban_pm.runtime.preferences import load_preferences

    prefs = await asyncio.to_thread(load_preferences)
    assignments = prefs.get_role_assignments() if prefs else {}
    adapters = {a.name: a for a in await asyncio.to_thread(load_all_adapters)}
    candidates = await asyncio.to_thread(cli_catalog, probe=probe)
    by_name = {c["agent"]: c for c in candidates}
    for candidate in candidates:
        candidate["source"] = "adapter" if candidate["agent"] in adapters else "standalone"
    roles = []
    for role_name, assignment in assignments.items():
        adapter = adapters.get(assignment.agent)
        command = adapter.invoke.command if adapter else (assignment.command or assignment.agent)
        candidate = by_name.get(assignment.agent, {})
        adapter_models = candidate.get("models", [])
        models = adapter_models or assignment.models
        roles.append(
            {
                "role": role_name,
                "agent": assignment.agent,
                "display_name": adapter.display_name if adapter else (assignment.display_name or assignment.agent),
                "command": command,
                "mode": assignment.mode,
                "autonomy": assignment.autonomy,
                "model": assignment.model or (models[0] if models else "default"),
                "models": models,
                "default_model": candidate.get("default_model"),
                "source": "adapter" if adapter else "standalone",
                "installed": shutil.which(command) is not None,
            }
        )

    from agent_kanban_pm.runtime.preferences import AgentRole

    return {
        "roles": roles,
        "candidates": candidates,
        "role_names": list(dict.fromkeys([r.value for r in AgentRole] + list(assignments))),
    }


async def _ensure_role_entity(role_name: str, db: AsyncSession) -> Entity:
    import shutil

    from agent_kanban_pm.runtime.adapter_loader import load_all_adapters
    from agent_kanban_pm.runtime.preferences import load_preferences

    prefs = await asyncio.to_thread(load_preferences)
    if not prefs:
        raise HTTPException(status_code=404, detail="No role assignments configured")
    assignment = prefs.get_role_assignments().get(role_name)
    if not assignment:
        raise HTTPException(status_code=404, detail=f"Role '{role_name}' is not assigned")

    adapters = {a.name: a for a in await asyncio.to_thread(load_all_adapters)}
    adapter = adapters.get(assignment.agent)
    command = adapter.invoke.command if adapter else (assignment.command or assignment.agent)

    result = await db.execute(
        select(Entity).filter(Entity.name == assignment.agent, Entity.entity_type == EntityType.AGENT)
    )
    entity = result.scalar_one_or_none()
    skills = ", ".join(adapter.capabilities) if adapter else ", ".join(assignment.capabilities or [role_name])
    active = shutil.which(command) is not None
    if entity:
        entity.skills = skills
        entity.role = _role_to_entity_role(role_name)
        entity.is_active = active
        return entity

    entity = Entity(
        name=assignment.agent,
        entity_type=EntityType.AGENT,
        skills=skills,
        role=_role_to_entity_role(role_name),
        is_active=active,
    )
    db.add(entity)
    await db.flush()
    return entity
