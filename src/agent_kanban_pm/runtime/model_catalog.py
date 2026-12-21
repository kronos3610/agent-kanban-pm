"""Model choices for role configuration. Usage evidence belongs to telemetry."""

import json
import os
import shutil
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path

from agent_kanban_pm.runtime.model_selection import configured_defaults, model_id, native_flag
from agent_kanban_pm.runtime.model_settings import read_settings

_MAX_CACHE_BYTES = 8 * 1024 * 1024


@lru_cache(maxsize=4)
def _codex_ids(path: Path, _fingerprint: tuple[int, int, int]) -> tuple[str, ...]:
    # Keep only IDs in memory. The cache also contains account and instruction data.
    with path.open("rb") as stream:
        raw = stream.read(_MAX_CACHE_BYTES + 1)
    if len(raw) > _MAX_CACHE_BYTES:
        return ()
    document = json.loads(raw)
    rows = document.get("models") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return ()
    return tuple(
        dict.fromkeys(
            name
            for row in rows
            if isinstance(row, dict) and row.get("visibility") == "list" and (name := model_id(row.get("slug")))
        )
    )


def discovered_models(adapter, *, probe=True) -> tuple[str, ...]:
    if adapter.name == "claude":
        return _claude_ids()
    if adapter.name in _LIST_COMMANDS:
        return _command_ids(adapter, probe=probe)
    if adapter.name != "codex" or not adapter.invoke.model_flag:
        return ()
    path = Path(os.getenv("CODEX_HOME") or Path.home() / ".codex") / "models_cache.json"
    try:
        stat = path.stat()
        if stat.st_size > _MAX_CACHE_BYTES or not path.is_file():
            return ()
        return _codex_ids(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    except (OSError, ValueError, RecursionError):
        # Codex may be rewriting its cache. Retry on the next request.
        return ()


def _choices(declared, discovered, custom):
    if (discovered or custom) and not declared:
        declared = ["default"]
    return list(dict.fromkeys([*declared, *discovered, *custom]))


def model_choices(adapter, *, probe=True):
    return catalog_entry(adapter, probe=probe)["models"]


def catalog_snapshot(clis):
    """Use cached CLI command results during frequent telemetry refreshes."""
    defaults = configured_defaults(clis)
    available = {
        name: catalog_entry(adapter, defaults.get(name), probe=False)["available_models"]
        for name, adapter in cli_adapters().items()
        if name in clis
    }
    return defaults, available


def _claude_ids():
    root = Path(os.getenv("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "cache" / "model-catalog"
    try:
        paths = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
    except OSError:
        return ()
    for path in paths[:20]:
        try:
            if not path.is_file() or path.stat().st_size > _MAX_CACHE_BYTES:
                continue
            doc = json.loads(path.read_bytes())
            catalog = doc["catalog"]
            rows = catalog["config"]["models"]
            if catalog.get("surface") != "cc" or not isinstance(rows, list):
                continue
            return tuple(
                dict.fromkeys(
                    name
                    for row in rows
                    if isinstance(row, dict)
                    and row.get("section") in {"main", "overflow"}
                    and (name := model_id(row.get("id")))
                )
            )
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
    return ()


# Only fixed read-only commands, never a command supplied by an HTTP client.
_LIST_COMMANDS = {"antigravity": ("agy", "models"), "opencode": ("opencode", "models")}
_results = {}
_lock = threading.Lock()


def _command_ids(adapter, *, probe):
    command = _LIST_COMMANDS[adapter.name]
    if adapter.invoke.command != command[0] or not (exe := shutil.which(command[0])):
        return ()
    key = (adapter.name, exe, Path.home())
    if not probe:
        return _results.get(key, (0, ()))[1]
    with _lock:
        stamp, prior = _results.get(key, (0, ()))
        if stamp and time.monotonic() - stamp < 60:
            return prior
        try:
            result = subprocess.run(
                [exe, *command[1:]],
                cwd=Path.home(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=True,
                text=True,
            )
            ids = []
            for line in result.stdout.splitlines():
                raw = line.split("\t", 1)[0].strip()
                if adapter.name == "opencode" and "/" not in raw:
                    continue
                if (name := model_id(raw)) and " " not in name:
                    ids.append(name)
            prior = tuple(dict.fromkeys(ids))[:1000]
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        _results[key] = (time.monotonic(), prior)
        return prior


def cli_adapters():
    """Include known standalone tools even before their first session."""
    from agent_kanban_pm.runtime.adapter_loader import (
        RETIRED_CLIS,
        AdapterSpec,
        InvokeSpec,
        ModelSpec,
        discover_popular_clis,
        load_all_adapters,
    )
    from agent_kanban_pm.runtime.preferences import load_preferences

    adapters = {a.name: a for a in load_all_adapters()}
    commands = {a.invoke.command for a in adapters.values()}
    tools = {c.command: (c.command, c.display_name) for c in discover_popular_clis() if c.command not in commands}
    prefs = load_preferences()
    if prefs:
        for role in prefs.get_role_assignments().values():
            if role.command and role.agent not in adapters:
                tools[role.agent] = (role.command, role.display_name or role.agent)
    for name, (command, label) in tools.items():
        if name.lower() not in RETIRED_CLIS and Path(command).name.lower() not in RETIRED_CLIS:
            adapters.setdefault(
                name,
                AdapterSpec(
                    name=name, display_name=label, invoke=InvokeSpec(command=command), models=[ModelSpec(id="default")]
                ),
            )
    return adapters


def catalog_entry(adapter, default=None, *, probe=True):
    settings = read_settings(adapter.name)
    native = native_flag(adapter)
    flag = native or settings.model_flag
    declared = [m.id for m in adapter.models]
    discovered = list(discovered_models(adapter, probe=probe)) if flag else []
    choices = _choices(declared, discovered, settings.custom_models)
    return {
        "agent": adapter.name,
        "command": adapter.invoke.command,
        "display_name": adapter.display_name,
        "installed": bool(shutil.which(adapter.invoke.command)),
        "model_selection": bool(flag),
        "model_flag": flag,
        "adapter_flag": adapter.invoke.model_flag,
        "native_flag": native,
        "default_model": default,
        "models": choices,
        "adapter_models": declared,
        "discovered_models": discovered,
        "custom_models": settings.custom_models,
        "available_models": [m for m in choices if m != adapter.name + "-default" and model_id(m)] if flag else [],
    }


def cli_catalog(cli=None, *, probe=True):
    adapters = cli_adapters()
    defaults = configured_defaults(tuple(adapters))
    return [
        catalog_entry(a, defaults.get(a.name), probe=probe)
        for a in adapters.values()
        if cli is None or cli in (a.name, a.invoke.command)
    ]
