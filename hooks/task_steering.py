#!/usr/bin/env python3
"""Optional parent-side steering when tracked native work outruns its estimate.

Estimates are steering signals, not caps: this hook only adds advisory context.
Subagent tool events (carrying agentId/agent_id) update per-agent counters and
never emit. Parent events read a throttled ``mempalace-tasks list
--needs-attention --json`` snapshot and surface each over-estimate attempt of
this session once per (task, attempt, level).

Dispatcher: set ``handlers.steering.enabled`` to true and put the following
object in ``handlers.steering.config``. Standalone: ``--config PATH`` or
``MPTASK_STEERING_CONFIG``; no config means off.
Shape (see ``hooks.config.example.json``; register only ``mempalace-hooks.json``)::

    {"command": ["/abs/sidecar/.venv/bin/mempalace-tasks", "--config", "/abs/mptask.json"],
     "throttle_seconds": 120, "timeout_seconds": 2.5,
     "state_dir": "/abs/private/task-steering"}

``command`` is the CLI argv prefix; the hook appends the ``list`` arguments.
Only the first 500 needs-attention rows are read.

Failure mode: any error, timeout or malformed data -> exit 0 with no output.
Never blocks a tool and never mutates tasks.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Callable, Iterator

if TYPE_CHECKING:
    from _hooklib.budget import Deadline

if str(Path(__file__).parent) in sys.path and Path(__file__).with_name("_hooklib").is_dir():
    try:
        from _hooklib.state import LOCK_TIMEOUT, locked_bytes
        from _hooklib.payload import MAX_INPUT
    except BaseException:
        if __name__ == "__main__":
            raise SystemExit(0) from None
        raise
else:
    # A legacy installation may consist of this script alone.
    locked_bytes = None
    LOCK_TIMEOUT = 0.3
    MAX_INPUT = 1024 * 1024

LEVELS = frozenset({"over", "far_over"})
EVENT_NAMES = {"prompt": "UserPromptSubmit", "after-tool": "PostToolUse",
               "after-tool-failure": "PostToolUseFailure"}
AGENT_KEYS = ("agentId", "agent_id")
SAFE = re.compile(r"[^A-Za-z0-9_.-]")
MAX_OUTPUT = 4 * 1024 * 1024
MAX_EMITTED = 200
MAX_AGENTS = 50
MAX_REPORTED = 5
DEFAULT_THROTTLE = 120.0
DEFAULT_TIMEOUT = 2.5
LIST_ARGS = ["list", "--needs-attention", "--json", "--limit", "500"]


class Skip(Exception):
    """Expected abstention."""


def bounded_timeout(limit: float, deadline: Deadline | None) -> float:
    if deadline is None:
        return limit
    remaining = deadline.remaining_ms()
    if not remaining:
        raise Skip("steering budget exhausted")
    return min(limit, remaining / 1000)


def load_config(path: str | None) -> dict:
    path = path or os.environ.get("MPTASK_STEERING_CONFIG")
    if not path:
        raise Skip("steering is off without a config")
    return parse_config(json.loads(Path(path).read_text()))


def parse_config(config: dict) -> dict:
    command = config.get("command")
    if not (isinstance(command, list) and command and all(isinstance(a, str) and a for a in command)):
        raise Skip("config.command must be a non-empty argv list")
    throttle = config.get("throttle_seconds", DEFAULT_THROTTLE)
    timeout = config.get("timeout_seconds", DEFAULT_TIMEOUT)
    if not all(type(v) in (int, float) and v >= 0 for v in (throttle, timeout)) or timeout == 0:
        raise Skip("invalid throttle/timeout")
    state_dir = Path(config["state_dir"]) if config.get("state_dir") else default_state_dir()
    return {"command": command, "throttle": float(throttle), "timeout": float(timeout),
            "state_dir": state_dir}


def default_state_dir() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime and Path(runtime).is_absolute() else Path.home() / ".cache"
    return base / "copilot-task-steering"


def normalize(payload: object) -> dict:
    if not isinstance(payload, dict):
        raise Skip("payload must be an object")
    snake = "session_id" in payload
    session = payload.get("session_id" if snake else "sessionId")
    if not (isinstance(session, str) and session.strip()):
        raise Skip("no session identity")
    agent = next((payload[k] for k in AGENT_KEYS if isinstance(payload.get(k), str) and payload[k]), None)
    return {"snake": snake, "session": session, "agent": agent}


@contextmanager
def _single_file_ledger(directory: Path, name: str, timeout: float
                        ) -> Iterator[tuple[bytes, Callable[[bytes], None]]]:
    """Compatibility for a copied script with no adjacent hook package."""
    import fcntl

    limit = 256 * 1024

    def check_private(info: os.stat_result) -> None:
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or info.st_nlink != 1):
            raise Skip("untrusted state file")

    for path in (*reversed(directory.parents), directory):
        if path.is_symlink():
            raise Skip("symlinked state directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077):
        raise Skip("state_dir must be a private directory owned by this user")
    path = directory / name
    lock_fd = os.open(directory / f".{name}.lock",
                      os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(lock_fd, "r+b") as lock:
        check_private(os.fstat(lock_fd))
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Skip("state busy")
                time.sleep(0.01)
        try:
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
                check_private(os.fstat(f.fileno()))
                raw = f.read(limit + 1)
                if len(raw) > limit:
                    raise Skip("state exceeds budget")
        except FileNotFoundError:
            raw = b"{}"

        def write(data: bytes) -> None:
            if len(data) > limit:
                raise Skip("state exceeds budget")
            try:
                destination = path.lstat()
            except FileNotFoundError:
                pass
            else:
                check_private(destination)
                if destination.st_size > limit:
                    raise Skip("state exceeds budget")
            tmp = directory / f".{name}.{os.urandom(8).hex()}.tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)

        yield raw, write


@contextmanager
def locked_state(directory: Path, session: str, deadline: Deadline | None = None
                 ) -> Iterator[tuple[dict, Callable[[], None]]]:
    ledger = locked_bytes or _single_file_ledger
    timeout = bounded_timeout(LOCK_TIMEOUT, deadline)
    with ledger(directory, f"{SAFE.sub('_', session)[:96]}.json", timeout) as (raw, write):
        try:
            state = json.loads(raw) if raw is not None else {}
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("agents", {})
        state.setdefault("emitted", [])
        state.setdefault("last_read", 0.0)

        def save() -> None:
            if deadline is not None and not deadline.remaining_ms():
                raise Skip("steering budget exhausted")
            state["agents"] = dict(list(state["agents"].items())[-MAX_AGENTS:])
            state["emitted"] = state["emitted"][-MAX_EMITTED:]
            write(json.dumps(state, sort_keys=True).encode("utf-8"))

        yield state, save


def count(state: dict, agent: str, failure: bool) -> None:
    counters = state["agents"].pop(agent, None) or {"tool_calls": 0, "failures": 0}
    counters["tool_calls"] += 1
    counters["failures"] += 1 if failure else 0
    state["agents"][agent] = counters


def read_rows(config: dict, deadline: Deadline | None = None) -> list[dict]:
    timeout = bounded_timeout(config["timeout"], deadline)
    result = subprocess.run(config["command"] + LIST_ARGS, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=timeout, check=True)
    lines = [line for line in result.stdout[:MAX_OUTPUT].decode("utf-8").splitlines() if line.strip()]
    if not lines:
        raise Skip("empty CLI output")
    frame = json.loads(lines[-1])
    data = frame.get("data") if isinstance(frame, dict) else None
    rows = data.get("rows") if isinstance(data, dict) else None
    if not (isinstance(rows, list) and all(isinstance(r, dict) for r in rows)):
        raise Skip("malformed snapshot rows")
    return rows


def over_estimate(rows: list[dict], session: str) -> list[dict]:
    selected = []
    for row in rows:
        steering, native = row.get("steering"), row.get("native")
        if (isinstance(steering, dict) and steering.get("level") in LEVELS
                and isinstance(native, dict) and native.get("session_id") == session
                and isinstance(row.get("id"), str)):
            selected.append(row)
    return selected


def describe(row: dict, agents: dict) -> str:
    steering = row["steering"]
    attempt = steering.get("attempt_id") or row.get("attempt_id")
    line = (f"- {row['id']} \"{row.get('title', '')}\" attempt {attempt}: {steering['level']}, "
            f"elapsed {steering.get('elapsed_seconds')}s vs estimate {steering.get('estimate_seconds')}s "
            f"(ratio {steering.get('ratio')})")
    agent = row.get("native_agent_id")
    if isinstance(agent, str) and agent:
        line += f"; bound worker {agent}"
        counters = agents.get(agent)
        if counters:
            failures = counters["failures"]
            line += (f" ({counters['tool_calls']} tool calls, "
                     f"{failures} failure{'' if failures == 1 else 's'} observed)")
    return line


def message(rows: list[dict], agents: dict) -> str:
    shown = rows[:MAX_REPORTED]
    lines = ["[task-steering] Tracked work is running past its estimate (advisory steering signal, not a cap):"]
    lines += [describe(row, agents) for row in shown]
    if len(rows) > len(shown):
        lines.append(f"- ...and {len(rows) - len(shown)} more over-estimate attempts.")
    lines.append(
        "Reassess before continuing: first ask the bound worker via write_agent for a checkpoint "
        "(progress, remaining work, blockers), then choose one: (1) continue, recording a stated "
        "justification; (2) decompose via expand/yield into smaller tasks; (3) change approach; "
        "(4) request_changes with hold, or escalate to the user. Nothing was stopped or changed.")
    return "\n".join(lines)


def output(event: str, snake: bool, text: str) -> dict:
    if snake:
        return {"hookSpecificOutput": {"hookEventName": EVENT_NAMES[event], "additionalContext": text}}
    return {"additionalContext": text}


def steer(event: dict, config: dict, *, failure: bool, deadline: Deadline | None = None) -> str | None:
    with locked_state(config["state_dir"], event["session"], deadline) as (state, save):
        if event["agent"] is not None:
            count(state, event["agent"], failure)
            save()
            return None
        if failure:
            return None
        now = time.time()
        if now - float(state["last_read"]) < config["throttle"]:
            return None
        state["last_read"] = now
        save()
    rows = over_estimate(read_rows(config, deadline), event["session"])
    with locked_state(config["state_dir"], event["session"], deadline) as (state, save):
        emitted = set(state["emitted"])
        fresh = []
        for row in rows:
            key = "|".join((row["id"], str(row["steering"].get("attempt_id") or row.get("attempt_id")),
                            row["steering"]["level"]))
            if key not in emitted:
                fresh.append(row)
                emitted.add(key)
                state["emitted"].append(key)
        if not fresh:
            return None
        text = message(fresh, state["agents"])
        save()
    return text


def run(argv: list[str]) -> dict | None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--config")
    parser.add_argument("--event", choices=tuple(EVENT_NAMES), required=True)
    args = parser.parse_args(argv)
    config = load_config(args.config)
    event = normalize(json.loads(sys.stdin.read(MAX_INPUT)))
    text = steer(event, config, failure=args.event == "after-tool-failure")
    return output(args.event, event["snake"], text) if text else None


def main() -> int:
    try:
        result = run(sys.argv[1:])
    except BaseException:
        return 0
    if result is not None:
        sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
