"""Configured procedural guidance and review-only drafts."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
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


@dataclass(frozen=True)
class RepoScope:
    root: Path
    repository: str


@dataclass(frozen=True)
class Abstain:
    reason: str


_GITHUB_ORIGIN = re.compile(
    r"(?:(?:https://|ssh://git@)github\.com/|git@github\.com:)"
    r"([a-z0-9]+(?:-[a-z0-9]+)*)/([a-z0-9_.-]+)", re.ASCII | re.IGNORECASE)


def derive_repository(cwd: Path) -> RepoScope | Abstain:
    """Zero-config fallback only; configured worktrees keep their explicit scope."""
    deadline = Deadline(1000)

    def git(*args: str) -> bytes:
        # Neither inherited GIT_DIR nor user-wide remotes identify this worktree.
        command = ["env", "-i", f"PATH={os.environ.get('PATH', os.defpath)}",
                   "GIT_CONFIG_NOSYSTEM=1", f"GIT_CONFIG_GLOBAL={os.devnull}",
                   "git", "--no-pager", *args]
        return adapter.run_child(command, cwd, 16384, timeout=deadline.remaining_ms() / 1000)

    try:
        root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").removesuffix(b"\n")))
        if not root.is_absolute() or not cwd.resolve().is_relative_to(root):
            return Abstain("invalid_worktree")
        # Compare the entire NUL-delimited config with Git's effective fetch
        # URL. Extra values and insteadOf rewrites must not select a scope.
        raw = git("config", "--null", "--get-all", "remote.origin.url").removesuffix(b"\0")
        if git("remote", "get-url", "--all", "origin") != raw + b"\n":
            return Abstain("ambiguous_origin")
        url = raw.decode("ascii")
    except (OSError, ValueError):
        return Abstain("repository_unavailable")

    match = _GITHUB_ORIGIN.fullmatch(url)
    if not match:
        return Abstain("invalid_origin")
    owner, name = match.groups()
    name = name.removesuffix(".git")
    if len(owner) > 39 or len(name) > 100 or name in ("", ".", ".."):
        return Abstain("invalid_origin")
    return RepoScope(root, adapter.repository_key(f"{owner}/{name}"))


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
