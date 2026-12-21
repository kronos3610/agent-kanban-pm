"""Per-tool user settings, independent of roles, provider caches and adapter updates."""

import json
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ModelSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    custom_models: list[str] = Field(max_length=100)
    model_flag: Literal["--model", "-m"] | None = None

    @field_validator("custom_models")
    @classmethod
    def valid_ids(cls, values) -> list[str]:
        from agent_kanban_pm.runtime.model_selection import model_id

        if any(not model_id(v) or v.strip().endswith("-default") for v in values):
            raise ValueError("Enter valid model IDs without flags or default placeholders")
        return list(dict.fromkeys(v.strip() for v in values))


def settings_path(cli):
    if not re.fullmatch(r"[\w][\w.-]{0,99}", cli):
        raise ValueError("Invalid CLI name")
    return Path.home() / ".kanban" / "model-catalog" / f"{cli}.json"


def read_settings(cli):
    try:
        return ModelSettings.model_validate_json(settings_path(cli).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ModelSettings(custom_models=[])


def write_settings(cli, settings):
    path = settings_path(cli)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with NamedTemporaryFile("w", dir=path.parent, encoding="utf-8", delete=False) as stream:
        json.dump(settings.model_dump(), stream)
    os.replace(stream.name, path)
