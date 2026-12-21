"""Model configuration by CLI name, including tools with no sessions or agent ID."""

from fastapi import APIRouter, Depends, HTTPException

from agent_kanban_pm.auth import get_current_entity
from agent_kanban_pm.models import Entity, EntityType
from agent_kanban_pm.runtime.model_catalog import cli_catalog
from agent_kanban_pm.runtime.model_settings import ModelSettings, write_settings

router = APIRouter(prefix="/clis", tags=["CLI models"])


@router.get("/models")
def list_models(current_entity: Entity = Depends(get_current_entity)):
    return cli_catalog()


@router.get("/{cli}/models")
def get_models(cli: str, current_entity: Entity = Depends(get_current_entity)):
    rows = cli_catalog(cli)
    if not rows:
        raise HTTPException(404, "Unknown CLI")
    return next((r for r in rows if r["agent"] == cli), rows[0])


@router.put("/{cli}/models")
def configure_models(cli: str, settings: ModelSettings, current_entity: Entity = Depends(get_current_entity)):
    """Replace custom choices for one CLI. Built-in and discovered IDs are preserved."""
    if current_entity.entity_type != EntityType.HUMAN:
        raise HTTPException(403, "Only humans can configure CLI models")
    entry = get_models(cli, current_entity)
    if entry["native_flag"] and settings.model_flag and settings.model_flag != entry["native_flag"]:
        raise HTTPException(422, "The adapter already defines its model flag")
    if settings.custom_models and not (settings.model_flag or entry["native_flag"]):
        raise HTTPException(422, "Choose a model flag supported by this CLI")
    try:
        write_settings(entry["agent"], settings)
    except ValueError as exc:
        raise HTTPException(422, "Invalid CLI name") from exc
    return get_models(entry["agent"], current_entity)
