"""Fail-open Copilot hook router.

Ports export HANDLER from handlers.<name>, importing Handler from dispatch.
Use canonical event names (e.g. pre_tool) in events and BUDGET_MS[name] for
the default budgets. A matcher matches the entire tool name.
run(payload, config, deadline) receives only the
handler-specific config object and its own monotonic deadline. Return untagged
text or None; don't print host output. Subprocess handlers must keep synchronous
children in their process group so a timeout can stop the entire operation.
"""
from __future__ import annotations

import os
import sys
import time


if __name__ == "__main__":
    started_ns = time.monotonic_ns()
    # Import even our own dependencies inside the fail-open boundary. Importing
    # by name also gives handler modules the same Handler class as the router.
    output = "{}"
    host = os.dup(1)
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 1)
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        from dispatch import main
        output = main(started_ns)
    except BaseException:
        pass
    with os.fdopen(host, "w", encoding="utf-8") as stream:
        print(output, file=stream)
    sys.exit(0)


import argparse
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
import json
import re
from typing import Callable, Literal, Sequence

from _hooklib import defaults, diagnostics, state
from _hooklib.budget import Deadline
from _hooklib.payload import MAX_INPUT, Payload, normalize_event, parse_json


HANDLER_MODULES = ("reflex", "steering", "procedural", "save")
LEGACY_REGISTRATIONS = {
    "reflex": "palace-reflex.json", "steering": "task-steering.json",
    "procedural": "procedural-context.json", "save": "mempalace-save.json",
}
CONTEXT_LIMIT = 8192
# The tightest default slot (user_prompt) leaves 200 ms for startup and exit.
EXIT_RESERVE_MS = 100
TIMEOUT_SEC = {
    "session_start": 4, "user_prompt": 4, "pre_tool": 4, "post_tool": 10,
    "post_tool_failure": 6, "pre_compact": 35, "agent_stop": 35, "session_end": 30,
}
BUDGET_MS = {
    "reflex": {"pre_tool": 300},
    "steering": {"user_prompt": 2800, "post_tool": 2800, "post_tool_failure": 2800},
    "procedural": {
        "session_start": 3000, "user_prompt": 1000, "pre_tool": 2500,
        "post_tool": 5000, "post_tool_failure": 2000, "pre_compact": 5000,
        "agent_stop": 5000,
    },
    "save": {"pre_compact": 25000, "agent_stop": 25000, "session_end": 25000},
}


@dataclass(frozen=True)
class Handler:
    name: str
    events: frozenset[str]
    matcher: re.Pattern | None
    budget_ms: dict[str, int]
    kind: Literal["inline", "subprocess"]
    run: Callable[[Payload, dict, Deadline], str | None]


@dataclass(frozen=True)
class HandlerConfig:
    enabled: bool
    budget_ms: dict[str, int]
    config: dict
    overridden: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DispatchConfig:
    handlers: dict[str, HandlerConfig]
    error: str | None = None


def _settings(data: dict, error: str | None = None) -> DispatchConfig:
    entries = data.get("handlers", {})
    if (set(data) - {"version", "handlers"} or type(data.get("version", 1)) is not int
            or data.get("version", 1) != 1 or not isinstance(entries, dict)
            or set(entries) - set(HANDLER_MODULES)):
        raise ValueError("invalid configuration envelope")
    handlers = {}
    for name in HANDLER_MODULES:
        entry = entries.get(name, {})
        if not isinstance(entry, dict) or set(entry) - {"enabled", "budget_ms", "config"}:
            raise ValueError("invalid handler settings")
        base = defaults.DEFAULT_HANDLERS[name]
        config = entry.get("config", base.get("config", {}).copy())
        enabled = entry.get("enabled", base["enabled"])
        if error and name in ("procedural", "steering"):
            enabled = False
        budgets = entry.get("budget_ms", {})
        if not isinstance(config, dict) or not isinstance(enabled, bool) or not isinstance(budgets, dict):
            raise ValueError("invalid handler options")
        if name == "procedural" and "path" in config and (
                len(config) != 1 or not isinstance(config["path"], str) or not config["path"].strip()):
            raise ValueError("invalid legacy configuration reference")
        overrides = {}
        for key, ms in budgets.items():
            event = key if key in TIMEOUT_SEC else normalize_event(key)
            if event not in BUDGET_MS[name] or event in overrides or type(ms) is not int or ms <= 0:
                raise ValueError("invalid budget")
            overrides[event] = ms
        handlers[name] = HandlerConfig(enabled, {**BUDGET_MS[name], **overrides}, config,
                                       frozenset(overrides))
    return DispatchConfig(handlers, error)


def load_config(path: Path | None = None) -> DispatchConfig:
    """Read an optional private JSON file; never trust a public or linked config."""
    explicit = path is not None or "COPILOT_MEMPALACE_HOOKS_CONFIG" in os.environ
    try:
        if path is None:
            path = (Path(os.environ["COPILOT_MEMPALACE_HOOKS_CONFIG"]) if explicit else
                    defaults.copilot_home() / "hooks" / "mempalace-hooks.config.json")
        data = parse_json(state.read_private(path.absolute()))
        if "version" not in data:
            raise ValueError("missing configuration version")
        return _settings(data)
    except FileNotFoundError:
        return _settings({}, "FileNotFoundError" if explicit else None)
    except (OSError, ValueError, KeyError, RuntimeError, AttributeError) as exc:
        return _settings({}, type(exc).__name__)


def _warn_once(root: Path | None, kind: str, error: str, message: str) -> None:
    if root is None:
        return
    try:
        with state.locked_state(root, "dispatch-warnings.json") as warnings:
            if warnings.get(kind):
                return
            warnings[kind] = True
    except (OSError, ValueError):
        return
    diagnostics.record(root, "dispatch", kind, error)
    print(f"mempalace: {message}", file=sys.stderr)


def _child(channel, handler: Handler, payload: Payload, config: dict, deadline: Deadline) -> None:
    try:
        os.setsid()
        text = handler.run(payload, config, deadline)
        # Preserve overflow as a whole omitted block, not a truncated result.
        raw = b"" if text is None else text.encode()
        channel.send(raw if len(raw) <= CONTEXT_LIMIT else b" " * (CONTEXT_LIMIT + 1))
    except BaseException:
        sys.exit(1)


def _subprocess(handler: Handler, payload: Payload, config: dict, budget: int) -> str:
    import multiprocessing
    from multiprocessing.connection import wait
    import signal
    import socket

    # One bounded datagram avoids blocking on inherited pipes in grandchildren.
    reader, writer = socket.socketpair(type=socket.SOCK_DGRAM)
    with reader, writer:
        deadline = Deadline(budget)
        process = multiprocessing.get_context("fork").Process(
            target=_child, args=(writer, handler, payload, config, deadline))
        process.start()
        terminate_group = True
        try:
            # A timed join returns None on both success and timeout. A later
            # liveness poll could miss the timeout if the leader just exited.
            if not wait([process.sentinel], timeout=deadline.remaining_ms() / 1000):
                raise TimeoutError
            terminate_group = False
            process.join()
            if process.exitcode:
                raise ChildProcessError
            reader.setblocking(False)
            return reader.recv(CONTEXT_LIMIT + 1).decode()
        finally:
            # Once timed out, the group still needs killing even if its leader exits.
            if terminate_group:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:  # Not yet in setsid().
                    process.kill()
                process.join()
            process.close()


def _load(name: str) -> Handler | None:
    module = f"handlers.{name}"
    try:
        handler = import_module(module).HANDLER
    except ModuleNotFoundError as exc:
        if exc.name in ("handlers", module):
            return None
        raise
    if not isinstance(handler, Handler) or handler.name != name:
        raise ValueError("invalid handler registration")
    return handler


def _route(payload: Payload, settings: DispatchConfig, handlers: Sequence[Handler] | None,
           deadline: Deadline) -> str:
    event = payload.event
    root = defaults.state_root(payload.session_id)
    if settings.error:
        _warn_once(root, "invalid_config", settings.error,
                   "invalid hooks config; steering and procedural disabled")
    disabled = {s.strip() for s in os.environ.get("COPILOT_MEMPALACE_HOOKS_DISABLE", "").split(",")}
    directory = Path(os.environ.get("COPILOT_HOOK_DIR") or Path(__file__).parent)
    legacy = {name: file for name, file in LEGACY_REGISTRATIONS.items() if (directory / file).is_file()}
    if legacy:
        disabled.update(legacy)
        files = ", ".join(legacy.values())
        _warn_once(root, "legacy_registration", files,
                   f"remove legacy registrations ({files}); skipping duplicate handlers")
    supplied = {h.name: h for h in handlers} if handlers is not None else None
    blocks = []
    used = 0
    for name in HANDLER_MODULES:
        cfg = settings.handlers[name]
        if not cfg.enabled or name in disabled:
            continue
        if supplied is None and event not in cfg.budget_ms:
            continue
        try:
            handler = _load(name) if supplied is None else supplied.get(name)
            if not handler or event not in handler.events:
                continue
            if handler.matcher and not handler.matcher.fullmatch(payload.tool_name):
                continue
            if event in cfg.overridden or event not in handler.budget_ms:
                budget = cfg.budget_ms[event]
            else:
                budget = handler.budget_ms[event]
            if deadline.remaining_ms() < budget:
                diagnostics.record(root, name, "skipped_budget", event)
                continue
            if handler.kind == "subprocess":
                try:
                    text = _subprocess(handler, payload, cfg.config, budget)
                except TimeoutError:
                    diagnostics.record(root, name, "timeout", event)
                    continue
            else:
                text = handler.run(payload, cfg.config, Deadline(budget))
            if text is not None and not isinstance(text, str):
                raise TypeError("expected context text")
            if text and used <= CONTEXT_LIMIT:
                block = f"[{name}] {text}"
                used += len(block.encode()) + bool(blocks)
                if used <= CONTEXT_LIMIT:
                    blocks.append(block)
        except BaseException as exc:
            diagnostics.record(root, name, "error", type(exc).__name__)
    if not blocks:
        return "{}"
    merged = "\n".join(blocks)
    if event == "pre_tool":
        return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": merged}})
    if event in ("user_prompt", "post_tool"):
        return json.dumps({"additionalContext": merged})
    return "{}"


def dispatch(event: str, raw: bytes, config: dict | DispatchConfig,
             handlers: Sequence[Handler] | None = None, *, started_ns: int | None = None) -> str:
    """Route a host event using a parsed config or a raw version-1 envelope."""
    try:
        if started_ns is None:
            started_ns = time.monotonic_ns()
        payload = Payload.parse(raw, event)
        elapsed_ms = (time.monotonic_ns() - started_ns + 999_999) // 1_000_000
        deadline = Deadline(TIMEOUT_SEC[payload.event] * 1000 - elapsed_ms - EXIT_RESERVE_MS)
        if isinstance(config, dict):
            try:
                config = _settings(config)
            except (ValueError, KeyError, TypeError) as exc:
                config = _settings({}, type(exc).__name__)
        return _route(payload, config, handlers, deadline)
    except BaseException:
        return "{}"


def main(started_ns: int | None = None) -> str:
    if started_ns is None:
        started_ns = time.monotonic_ns()
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--event", required=True)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    return dispatch(args.event, sys.stdin.buffer.read(MAX_INPUT + 1), load_config(args.config),
                    started_ns=started_ns)
