"""Installed handler defaults and private state locations."""
from __future__ import annotations

import os
from pathlib import Path

from .state import check_name, private_dir


DEFAULT_HANDLERS = {
    "reflex": {"enabled": True},
    "save": {"enabled": True},
    "steering": {"enabled": False},
    "procedural": {"enabled": True, "config": {"mode": "guidance_drafts"}},
}


def copilot_home() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def resolve_python() -> Path | None:
    path = Path(os.environ.get("MEMPALACE_PYTHON") or
                Path.home() / ".local/share/uv/tools/mempalace/bin/python")
    if path.is_absolute() and ".." not in path.parts and path.is_file() and os.access(path, os.X_OK):
        return path  # Keep the virtualenv's executable, not the resolved base Python.
    return None


def resolve_procedure_script() -> Path | None:
    path = copilot_home() / "skills/dreaming/scripts/dream_procedure.py"
    if path.is_absolute() and path.is_file() and not path.is_symlink():
        return path
    return None


def state_root(session_id: str | None) -> Path | None:
    try:
        home = copilot_home()
        if session_id is None:
            return private_dir(home / "hooks-state" / "mempalace")
        check_name(session_id)
        return private_dir(home / "session-state" / session_id / "files" / "mempalace-hooks")
    except (OSError, ValueError, RuntimeError, AttributeError):
        return None
