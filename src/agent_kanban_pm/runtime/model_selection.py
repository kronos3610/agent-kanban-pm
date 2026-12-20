"""Resolve adapter model choices consistently across launch paths."""

import json
import os
import re
import shutil
import subprocess
import tomllib
from functools import lru_cache
from pathlib import Path

import yaml


@lru_cache(maxsize=4)
def _agy_supports_model(executable, _mtime):
    try:
        result = subprocess.run(
            [executable, "--help"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=3,
            check=True,
        )
        return bool(re.search(r"^\s*--model(?:\s|=|$)", result.stdout, re.MULTILINE))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def native_flag(adapter):
    if adapter.invoke.model_flag:
        return adapter.invoke.model_flag
    if adapter.name == "antigravity" and adapter.invoke.command == "agy" and (exe := shutil.which("agy")):
        try:
            if _agy_supports_model(exe, Path(exe).stat().st_mtime_ns):
                return "--model"
        except OSError:
            pass
    return None


def selection_flag(adapter):
    from agent_kanban_pm.runtime.model_settings import read_settings

    return native_flag(adapter) or read_settings(adapter.name).model_flag


def effective_model(adapter, requested):
    # Bundled and older user adapters use these labels for the CLI's default,
    # not as literal model identifiers. A CLI without a flag chooses its own.
    if requested in (None, "", "default", adapter.name + "-default") or not selection_flag(adapter):
        return None
    return requested


def model_arguments(adapter, requested):
    if requested in (None, "", "default", adapter.name + "-default"):
        return []
    flag = selection_flag(adapter)
    return [flag, requested] if flag else []


def model_id(value):
    """Only surface model names, never arbitrary structured configuration values."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(r"[\w][\w .()+:/@-]{0,199}", value) or value.lower() in {"default", "auto", "unknown"}:
        return None
    return value


def configured_defaults(clis):
    """Read current CLI preferences without starting a model or enumerating a catalog."""
    home = Path.home()
    config = Path(os.getenv("XDG_CONFIG_HOME", home / ".config"))
    paths = {
        "codex": Path(os.getenv("CODEX_HOME", home / ".codex")) / "config.toml",
        "claude": Path(os.getenv("CLAUDE_CONFIG_DIR", home / ".claude")) / "settings.json",
        "antigravity": home / ".gemini/antigravity-cli/settings.json",
        "agy": home / ".gemini/antigravity-cli/settings.json",
        "copilot": home / ".copilot/config.json",
        "cursor": home / ".cursor/cli-config.json",
        "opencode": config / "opencode/opencode.json",
        "aider": home / ".aider.conf.yml",
        "goose": config / "goose/config.yaml",
    }
    result = {}
    for cli in clis:
        path = paths.get(cli)
        if not path:
            continue
        try:
            if cli == "opencode" and not path.exists():
                path = path.with_suffix(".jsonc")
            if not path.is_file() or path.stat().st_size > 1_000_000:
                continue
            raw = path.read_text(encoding="utf-8")
            if path.suffix == ".toml":
                settings = tomllib.loads(raw)
            elif path.suffix in (".yaml", ".yml"):
                settings = yaml.safe_load(raw)
            else:
                settings = json.loads(raw)
            if not isinstance(settings, dict):
                continue
            value = settings.get("GOOSE_MODEL" if cli == "goose" else "model")
            if isinstance(value, dict):
                value = value.get("modelID") or value.get("id")
            if name := model_id(value):
                result[cli] = name
        except (OSError, ValueError, yaml.YAMLError, RecursionError):
            continue
    return result
