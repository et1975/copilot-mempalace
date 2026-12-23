"""Configured procedural guidance and review-only drafts."""
from __future__ import annotations

from pathlib import Path
import sys

from _hooklib import state
from _hooklib.budget import Deadline
from _hooklib.payload import Payload, parse_json
from dispatch import BUDGET_MS, Handler
import procedural_context as adapter


_MODES = {
    "session_start": "start", "user_prompt": "prompt", "pre_tool": "before-tool",
    "post_tool": "after-tool", "post_tool_failure": "after-tool",
    "pre_compact": "compact", "agent_stop": "stop",
}


def run(payload: Payload, config: dict, deadline: Deadline) -> str | None:
    if not config or config.get("mode") == "off" or not state.HAVE_FCNTL:
        return None

    def runner(argv: list[str], cwd: Path, limit: int, *, stdin: bytes = b"") -> bytes:
        # The adapter owns the backend process group. Reserve time to kill it
        # and reap its leader before the dispatcher terminates this worker.
        timeout = min(adapter.CHILD_TIMEOUT, (deadline.remaining_ms() - 150) / 1000)
        return adapter.run_child(argv, cwd, limit, timeout=timeout, stdin=stdin)

    context = None

    def publish(raw: bytes) -> None:
        nonlocal context
        body = parse_json(raw)
        context = body.get("hookSpecificOutput", body)["additionalContext"]

    try:
        if "path" in config:
            adapter.require(len(config) == 1 and adapter.text(config["path"]),
                            "invalid legacy configuration reference")
            cfg = adapter.load_config(config["path"], payload.cwd)
        else:
            cfg = adapter.config_from_dict(config, payload.cwd)
        if cfg is None:
            return None
        adapter.require(Path.cwd() == cfg.scope.root, "actual hook cwd does not match configured scope")

        def validate(raw: bytes, repository: str, procedure: Path) -> dict:
            adapter.require(len(raw) <= adapter.MAX_PACKET, "guidance exceeds byte budget")
            command = [str(cfg.python), "-I", adapter.__file__, "--validate-packet",
                       repository, str(procedure)]
            result = parse_json(runner(command, cfg.scope.root, 4096, stdin=raw))
            adapter.require(result.get("valid") is True, result.get("error", "invalid guidance"))
            return parse_json(raw)

        # Payload already checked the event name against both host dialects.
        data = dict(payload.data)
        data.pop("hook_event_name", None)
        # Failure is authoritative even if the result resembles a success.
        if payload.event == "post_tool_failure":
            data["error"] = True
        event = adapter.normalize(_MODES[payload.event], data)
        adapter.handle(cfg, event, runner, publish=publish, validator=validate)
        return context
    except (ValueError, OSError, RecursionError) as error:
        print(f"[procedural-context] unavailable: {error}", file=sys.stderr)
        return None


# No matcher: agent markers and dispatch tools must latch the session even
# when they aren't part of a native search.
HANDLER = Handler("procedural", frozenset(_MODES), None, BUDGET_MS["procedural"], "subprocess", run)
