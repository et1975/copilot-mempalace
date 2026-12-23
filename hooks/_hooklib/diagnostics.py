"""Best-effort dispatch diagnostics, never a reason to fail a host hook."""
from __future__ import annotations

import json
from pathlib import Path

from .state import locked_bytes


_RING = "dispatch-diagnostics.jsonl"


def record(state_dir: Path | None, handler: str, kind: str, detail: str) -> None:
    if state_dir is None:
        return
    try:
        # Bound even escape-heavy messages so all 64 lines fit in MAX_STATE.
        entry = {"handler": handler[:32], "kind": kind[:32], "detail": detail[:256]}
        line = json.dumps(entry).encode() + b"\n"
        with locked_bytes(state_dir, _RING) as (raw, write):
            history = (raw or b"").splitlines(keepends=True)
            write(b"".join(history[-63:]) + line)
    except (OSError, ValueError):
        return
