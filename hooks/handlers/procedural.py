"""Discover a scoped CLI on session start or use an explicit legacy mapping."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import sys

from _hooklib import defaults, state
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


def derive_repository(cwd: Path, deadline: Deadline | None = None) -> RepoScope | Abstain:
    """Zero-config fallback only; configured worktrees keep their explicit scope."""
    discovery = Deadline(1000)

    def git(*args: str) -> bytes:
        # Discover the worktree from cwd, but preserve Git's configured URL rewrites.
        command = ["env", "-u", "GIT_DIR", "-u", "GIT_WORK_TREE", "-u", "GIT_COMMON_DIR",
                   "-u", "GIT_CONFIG",
                   "git", "--no-pager", *args]
        remaining = discovery.remaining_ms()
        if deadline is not None:
            remaining = min(remaining, deadline.remaining_ms() - 150)
        return adapter.run_child(command, cwd, 16384, timeout=remaining / 1000)

    try:
        root = Path(os.fsdecode(git("rev-parse", "--show-toplevel").removesuffix(b"\n")))
        if not root.is_absolute() or not cwd.resolve().is_relative_to(root):
            return Abstain("invalid_worktree")
        # --local alone misses config.worktree. Require exactly one URL across
        # all scopes and compare it with Git's fetch URL after insteadOf rewrites.
        origins = git("config", "--show-scope", "--null", "--get-all", "remote.origin.url")
        scope, raw, extra = origins.split(b"\0", 2)
        if extra or scope not in (b"local", b"worktree"):
            return Abstain("ambiguous_origin")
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


@dataclass(frozen=True)
class Precheck:
    python: Path
    procedure: Path
    scope: RepoScope
    palace: Path | None = None
    wing: str | None = None

    def probe(self, deadline: Deadline) -> dict:
        command = [str(self.python), str(self.procedure), "precheck",
                   "--cwd", str(self.scope.root), "--repository", self.scope.repository]
        if self.palace is not None:
            command.extend(["--palace", str(self.palace)])
        if self.wing is not None:
            command.extend(["--wing", self.wing])
        try:
            timeout = min(2.5, (deadline.remaining_ms() - 150) / 1000)
            data = parse_json(adapter.run_child(command, self.scope.root, 4096, timeout=timeout))
            if data.get("health") != "ok":
                return {"latch": "hub_unavailable"}
            if data.get("wing_status") == "ambiguous":
                return {"latch": "wing_ambiguous"}
            return self.checked(data)
        except (ValueError, OSError, RecursionError) as error:
            if isinstance(error, TimeoutError) or str(error) in ("backend timeout", "backend cleanup timeout"):
                return {"latch": "precheck_timeout"}
            return {"latch": "hub_unavailable"}

    def checked(self, data: dict) -> dict:
        wing = data.get("wing")
        palace = adapter.canonical_path(data.get("palace"))
        adapter.require(data.get("health") == "ok" and type(data.get("has_rules")) is bool
                        and data.get("wing_status") in ("explicit", "existing", "proposed")
                        and isinstance(wing, str) and re.fullmatch(r"[A-Za-z0-9_-]+", wing)
                        and (self.palace is None or palace == self.palace)
                        and (self.wing is None or (
                            data["wing_status"] == "explicit" and
                            wing in (self.wing, self.wing.lower().replace("-", "_").strip("_")))),
                        "invalid procedural precheck")
        # An explicit legacy wing spelling is part of the pairing identity.
        return {"health": "ok", "wing_status": data["wing_status"], "wing": self.wing or wing,
                "palace": str(palace), "has_rules": data["has_rules"]}

    def cached(self, value: dict) -> dict | None:
        if value.get("disabled"):
            return None
        if "precheck" in value:
            cached = value["precheck"]
            adapter.require(isinstance(cached, dict), "invalid precheck cache")
            return None if cached.get("pending") else self.checked(cached)
        # Configured legacy hosts can start sending events mid-session.
        if self.wing and self.palace:
            return {"wing": self.wing, "palace": str(self.palace), "has_rules": True}
        return None


def shared_session(event: adapter.Event) -> bool:
    return (event.shared or adapter.dispatch(event.tool, event.args)
            or any(key in event.payload for key in ("parentAgentId", "parent_agent_id")))


def session_precheck(request: Precheck, event: adapter.Event, deadline: Deadline, locked) -> dict | None:
    """Use a scope-bound private ledger; never hold its pairing lock during hub I/O."""
    with locked() as value:
        if value.get("disabled"):
            return None
        if shared_session(event):
            value["disabled"] = True
            value["precheck"] = {"latch": "shared session"}
            print("procedural: latched off (shared session)", file=sys.stderr)
            return None
        if event.mode == "start" and "generation" in value:
            adapter.invalidate(value)
        if "precheck" in value or event.mode != "start":
            return request.cached(value)
        value["precheck"] = {"pending": True}

    result = request.probe(deadline)
    with locked() as value:
        if value.get("disabled") or value.get("precheck") != {"pending": True}:
            return None
        value["precheck"] = result
        if reason := result.get("latch"):
            value["disabled"] = True
            print(f"procedural: latched off ({reason})", file=sys.stderr)
            return None
        return result


def _guard_path(event: adapter.Event) -> Path:
    try:
        state.check_name(event.session_id)
        root = defaults.state_root(event.session_id)
    except ValueError:
        # Legacy session IDs are opaque strings, not necessarily path components.
        root = defaults.state_root(None)
    adapter.require(root is not None, "no_state_root")
    return root / f"procedural-{adapter.digest(event.session_id)}.json"


def _unavailable_path(event: adapter.Event) -> Path:
    # Never put prompts or pairing data outside the session on discovery failure.
    return (defaults.copilot_home() / "hooks-state/mempalace" /
            f"unavailable-{adapter.digest(event.session_id)}.json")


def _no_marker_notice(event: adapter.Event) -> None:
    # Without writable state, only the host's start event can bound diagnostics.
    if event.mode == "start":
        print("procedural: latched off (no_state_root)", file=sys.stderr)


def _fallback_disabled(event: adapter.Event) -> bool:
    try:
        # exists() can conflate an inaccessible marker with an absent one.
        _unavailable_path(event).lstat()
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        _no_marker_notice(event)
    return True


def _revoke_pairing(guard: dict, event: adapter.Event) -> None:
    path = adapter.trusted_path(guard.get("pairing"), directory=True, private=True)
    value = parse_json(state.read_private(path / "state.json"))
    identity = value.get("identity")
    adapter.require(isinstance(identity, dict) and identity.get("session_id") == event.session_id
                    and path.name == adapter.digest(identity), "mismatched pairing directory")
    with state.locked_bytes(path, "uncertain") as (marker, mark):
        if marker is None:
            mark(b"")
            if shared_session(event) and not value.get("disabled"):
                print("procedural: latched off (shared session)", file=sys.stderr)


def session_store(cfg: adapter.Config, event: adapter.Event,
                  discovery: str | None = None) -> adapter.State | None:
    """Pin one pairing ledger per host session, independently of configured state roots."""
    path = _guard_path(event)
    scope = cfg.scope
    binding = adapter.digest([str(cfg.state_root), str(scope.root), scope.repository,
                              str(scope.palace), scope.wing, str(scope.session_store)])
    with state.locked_bytes(path.parent, path.name) as (raw, write):
        guard = {} if raw is None else parse_json(raw)
        if guard.get("disabled") or _fallback_disabled(event):
            return None
        if guard.get("discovery") != discovery or guard.get("binding", binding) != binding:
            # Never let switching back resurrect an old search, receipt or probe.
            write(adapter.json_bytes({"disabled": True}))
            if "pairing" in guard:
                _revoke_pairing(guard, event)
            return None
        if "binding" not in guard:
            store = adapter.State(cfg, event)
            try:
                write(adapter.json_bytes({**guard, "binding": binding, "pairing": str(store.path)}))
            except BaseException:
                store.close()
                raise
            return store
        return adapter.State(cfg, event)


def _revoke_on_contention(event: adapter.Event) -> bool:
    # The guard is atomically replaced, never rebound. Even when its lock
    # is busy the last published pairing is safe to revoke.
    try:
        guard = parse_json(state.read_private(_guard_path(event)))
    except FileNotFoundError:
        return False
    if not guard.get("disabled") and "pairing" in guard:
        _revoke_pairing(guard, event)
        return True
    return False


def _active(cfg: adapter.Config, event: adapter.Event, deadline: Deadline,
            discovery: str | None = None) -> bool:
    store = None
    try:
        store = session_store(cfg, event, discovery)
        if store is None or store.uncertain():
            return False
        if discovery is not None:
            # Discovery has already checked eligibility. Resume still cancels
            # pending searches and receipts in the resolved pairing ledger.
            if event.mode == "start":
                with store.locked() as value:
                    adapter.invalidate(value)
            return True
        scope = cfg.scope
        request = Precheck(cfg.python, cfg.procedure, RepoScope(scope.root, scope.repository),
                           scope.palace, scope.wing)
        if event.mode == "start" or shared_session(event):
            result = session_precheck(request, event, deadline, store.locked)
        else:
            # Atomic replacement permits an inexpensive read without an extra
            # bookkeeping commit. The adapter rechecks pairing under lock.
            try:
                value = parse_json(store.read("state.json"))
            except FileNotFoundError:
                value = {}
            else:
                adapter.require(value.get("identity") == store.identity, "mismatched precheck scope")
            result = request.cached(value)
        return bool(result and result["has_rules"])
    except (ValueError, OSError, RecursionError) as error:
        if shared_session(event) or event.mode in ("before-tool", "prompt", "start", "compact"):
            if store is None and isinstance(error, state.StateUnavailable):
                _revoke_on_contention(event)
                if shared_session(event):
                    return False
                raise
            if store is None:
                store = adapter.State(cfg, event)
            store.mark_uncertain()
        raise
    finally:
        if store is not None:
            store.close()


def _latch(path: Path, event: adapter.Event, reason: str) -> None:
    with state.locked_bytes(path.parent, path.name) as (raw, write):
        guard = parse_json(raw) if raw is not None else {}
        if guard.get("disabled"):
            return
        write(adapter.json_bytes({"disabled": True, "latch": reason}))
        if "pairing" in guard:
            _revoke_pairing(guard, event)
            if shared_session(event):
                return
        print(f"procedural: latched off ({reason})", file=sys.stderr)


def _fallback_latch(event: adapter.Event, reason: str) -> None:
    try:
        _latch(_unavailable_path(event), event, reason)
    except (OSError, ValueError, RecursionError):
        _no_marker_notice(event)


def _automatic(event: adapter.Event, deadline: Deadline) -> adapter.Config | None:
    if _fallback_disabled(event):
        return None
    root = defaults.state_root(event.session_id)
    if root is None:
        _fallback_latch(event, "no_state_root")
        return None
    path = _guard_path(event)
    try:
        guard = parse_json(state.read_private(path))
    except FileNotFoundError:
        guard = {}
    if guard.get("disabled"):
        return None
    if shared_session(event):
        _latch(path, event, "shared session")
        return None
    if event.mode != "start" and not guard:
        return None

    python = defaults.resolve_python()
    procedure = defaults.resolve_procedure_script()
    try:
        if python is None:
            raise ValueError
        adapter.trusted_path(str(python.resolve(strict=True)))
    except (OSError, ValueError):
        _latch(path, event, "no_mempalace_python")
        return None
    try:
        procedure = adapter.trusted_path(str(procedure))
    except (OSError, ValueError):
        _latch(path, event, "no_procedure_script")
        return None

    cwd = Path(event.payload.get("cwd") or Path.cwd())
    scope = derive_repository(cwd, deadline)
    if isinstance(scope, Abstain) or Path.cwd() not in (scope.root, cwd.resolve()):
        _latch(path, event, "no_repo")
        return None
    discovery = adapter.digest([str(scope.root), scope.repository, os.getenv("MEMPALACE_PALACE_PATH"),
                                str(python), str(procedure)])
    request = Precheck(python, procedure, scope)

    @contextmanager
    def locked():
        with state.locked_state(root, path.name) as value:
            if value and value.get("discovery") != discovery and not value.get("disabled"):
                value["disabled"] = True
                if "pairing" in value:
                    _revoke_pairing(value, event)
            value.setdefault("discovery", discovery)
            yield value

    if event.mode == "start" or guard.get("discovery") != discovery:
        result = session_precheck(request, event, deadline, locked)
    else:
        result = request.cached(guard)
    if not result or not result["has_rules"]:
        return None
    resolved = adapter.Scope(scope.root, scope.repository, Path(result["palace"]), result["wing"], None)
    cfg = adapter.Config(python, procedure, root, resolved)
    return cfg if _active(cfg, event, deadline, discovery) else None


def run(payload: Payload, config: dict, deadline: Deadline) -> str | None:
    if config.get("mode") == "off" or not state.HAVE_FCNTL or not payload.session_id:
        return None

    def runner(argv: list[str], cwd: Path, limit: int, *, stdin: bytes = b"") -> bytes:
        # The adapter owns the backend process group. Reserve time to kill it
        # and reap its leader before the dispatcher terminates this worker.
        timeout = min(adapter.CHILD_TIMEOUT, (deadline.remaining_ms() - 150) / 1000)
        return adapter.run_child(argv, cwd, limit, timeout=timeout, stdin=stdin)

    context = None

    def format_pointer(_event, message: str) -> bytes:
        # Account for the dispatcher's tag, JSON escaping and newline before committing a receipt.
        wire = json.dumps({"additionalContext": f"[procedural] {message}"}) + "\n"
        adapter.require(len(wire.encode()) <= 1024, "packet pointer exceeds host output budget")
        return message.encode()

    def publish(raw: bytes) -> None:
        nonlocal context
        context = raw.decode()

    try:
        # Payload already checked the event name against both host dialects.
        data = dict(payload.data)
        data.pop("hook_event_name", None)
        if payload.event == "post_tool_failure":
            data["error"] = True
        event = adapter.normalize(_MODES[payload.event], data)
        if not config or config == {"mode": "guidance_drafts"}:
            try:
                cfg = _automatic(event, deadline)
            except state.StateUnavailable:
                revoked = _revoke_on_contention(event)
                if shared_session(event):
                    # A blocked discovery guard may not have a pairing yet.
                    if not revoked:
                        _fallback_latch(event, "shared session")
                    return None
                raise
        else:
            if "path" in config:
                adapter.require(len(config) == 1 and adapter.text(config["path"]),
                                "invalid legacy configuration reference")
                cfg = adapter.load_config(config["path"], payload.cwd)
            else:
                cfg = adapter.config_from_dict(config, payload.cwd)
            if cfg is None:
                return None
            adapter.require(Path.cwd() == cfg.scope.root, "actual hook cwd does not match configured scope")
            if not _active(cfg, event, deadline):
                return None
        if cfg is None or event.mode == "start":
            return None

        def validate(raw: bytes, repository: str, procedure: Path) -> dict:
            adapter.require(len(raw) <= adapter.MAX_PACKET, "guidance exceeds byte budget")
            command = [str(cfg.python), "-I", adapter.__file__, "--validate-packet",
                       repository, str(procedure)]
            result = parse_json(runner(command, cfg.scope.root, 4096, stdin=raw))
            adapter.require(result.get("valid") is True, result.get("error", "invalid guidance"))
            return parse_json(raw)

        adapter.handle(cfg, event, runner, publish=publish, validator=validate,
                       format_pointer=format_pointer)
        return context
    except (ValueError, OSError, RecursionError) as error:
        print(f"[procedural-context] unavailable: {error}", file=sys.stderr)
        return None


# No matcher: agent markers and dispatch tools must latch the session even
# when they aren't part of a native search.
HANDLER = Handler("procedural", frozenset(_MODES), None, BUDGET_MS["procedural"], "subprocess", run)
