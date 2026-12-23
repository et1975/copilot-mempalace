"""Default hook state locations; never fall back from an unsafe session path."""
from __future__ import annotations

import os
from pathlib import Path

from .state import check_name, private_dir


def state_root(session_id: str | None) -> Path | None:
    try:
        home = Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")
        if session_id is None:
            return private_dir(home / "hooks-state" / "mempalace")
        check_name(session_id)
        return private_dir(home / "session-state" / session_id / "files" / "mempalace-hooks")
    except (OSError, ValueError, RuntimeError, AttributeError):
        return None
