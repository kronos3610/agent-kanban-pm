#!/usr/bin/env python3
"""Open Folder as Project.

Register the current working directory (or a given path) as a Kanban project.
If a project already exists at that path, return it. Otherwise create one.

Usage:
    python open_project.py                    # Register current directory
    python open_project.py /path/to/folder    # Register specific folder
    python open_project.py --list             # List all projects with paths
"""

import argparse
import os
import sys

import httpx

from agent_kanban_pm.runtime.instance import get_api_base, get_auth_token


def _api_base() -> str:
    return get_api_base()


def _auth_headers(entity_id=None) -> dict:
    headers = {"X-Kanban-Token": get_auth_token()}
    if entity_id is not None:
        headers["X-Entity-ID"] = str(entity_id)
    return headers


def list_projects():
    resp = httpx.get(f"{_api_base()}/projects", headers=_auth_headers(), timeout=10)
    resp.raise_for_status()
    projects = resp.json()
    print(f"{'ID':>3} | {'Name':<25} | Path")
    print("-" * 70)
    for p in projects:
        path = p.get("path") or "(no path)"
        print(f"{p['id']:>3} | {p['name']:<25} | {path}")
    return projects


def _resolve_entity_id():
    resp = httpx.get(f"{_api_base()}/entities/me", headers=_auth_headers(), timeout=10)
    if resp.status_code == 200:
        data = resp.json()
        if isinstance(data, dict) and data.get("id"):
            return data["id"]
    return None


def get_or_create_project(path: str):
    abs_path = os.path.abspath(path)
    name = os.path.basename(abs_path) or abs_path

    # Check if project already exists at this path
    projects = list_projects()
    for p in projects:
        if p.get("path") == abs_path:
            print(f"\n✅ Project already exists: #{p['id']} {p['name']} -> {abs_path}")
            return p

    entity_id = _resolve_entity_id()
    # Create new project
    resp = httpx.post(
        f"{_api_base()}/projects",
        json={"name": name, "description": f"Project opened from {abs_path}", "path": abs_path},
        headers=_auth_headers(entity_id=entity_id),
        timeout=10,
    )
    resp.raise_for_status()
    project = resp.json()
    print(f"\n✅ Created project: #{project['id']} {project['name']} -> {abs_path}")
    return project


def main():
    parser = argparse.ArgumentParser(description="Open a folder as a Kanban project")
    parser.add_argument("path", nargs="?", default=".", help="Folder path to open (default: current directory)")
    parser.add_argument("--list", action="store_true", help="List all projects")
    args = parser.parse_args()

    try:
        if args.list:
            list_projects()
        else:
            get_or_create_project(args.path)
    except httpx.ConnectError:
        print("❌ Error: Cannot connect to API server at", _api_base())
        print("   Make sure the server is running: kanban run")
        sys.exit(1)
    except Exception as e:
        print(f"❌ Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
