"""Resolve a project wing without renaming legacy drawers."""

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mempalace.config import canonical_wing, normalize_wing_name, wing_aliases
from mempalace.hooks_cli import _linked_worktree_project
from mempalace.project_config import find_project_config
import yaml

from dream_hub import hub_call
from dream_procedural import repository_key


@dataclass(frozen=True)
class WingResolution:
    wing: str | None
    status: Literal["explicit", "existing", "proposed", "ambiguous"]
    candidates: list[str]


def main_worktree_dir(cwd: Path) -> Path | None:
    """Keep linked and bare worktree handling identical to MemPalace's hooks."""
    project = _linked_worktree_project(str(cwd))
    return Path(project) if project else None


def _configured_wing(root: Path) -> str | None:
    config = find_project_config(root)
    if config is None:
        return None
    with config.open(encoding="utf-8") as stream:
        data = yaml.safe_load(stream)
    return data.get("wing") if data else None


def _remote_wing(remote_repo: str | None) -> str | None:
    if not remote_repo:
        return None
    try:
        key = repository_key(remote_repo)
    except ValueError:
        return None
    return normalize_wing_name(key.split("/")[1])


def resolve_wing(cwd: Path, *, known_wings: Iterable[str], override: str | None,
                 remote_repo: str | None) -> WingResolution:
    """Return distinct candidate slugs in origin, checkout order."""
    cwd = cwd.resolve()
    root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)
    if explicit := override or _configured_wing(root):
        wing = canonical_wing(explicit)
        return WingResolution(wing, "explicit", [wing])

    directory = normalize_wing_name((main_worktree_dir(cwd) or root).name)
    remote = _remote_wing(remote_repo)
    candidates = [remote, directory] if remote and remote != directory else [directory]
    known = set(known_wings)
    matches = {
        normalize_wing_name(name)
        for candidate in candidates
        for name in wing_aliases(candidate, known=known)
        if name in known
    }
    if len(matches) > 1:
        return WingResolution(None, "ambiguous", candidates)
    if matches:
        return WingResolution(matches.pop(), "existing", candidates)
    return WingResolution(canonical_wing(directory), "proposed", candidates)


def record_alias_fact(res: WingResolution, remote_repo: str | None, *,
                      call=hub_call) -> Literal["written", "exists", "skipped"]:
    """Record an observed origin only after a reliable active-fact lookup."""
    if (not remote_repo or not res.wing or res.status not in {"existing", "proposed"}
            or len(res.candidates) != 2):
        return "skipped"
    remote, directory = res.candidates
    if remote == directory or remote != _remote_wing(remote_repo):
        return "skipped"

    query = call("mempalace_kg_query", {"entity": res.wing})
    payload = query.value
    if (not query.handled or query.unknown_outcome or not isinstance(payload, dict)
            or payload.get("error") or payload.get("success") is False):
        return "skipped"
    facts = payload.get("active_facts")
    if not isinstance(facts, list):
        return "skipped"
    triple = {"subject": res.wing, "predicate": "has_remote", "object": remote_repo}
    for fact in facts:
        if not isinstance(fact, dict) or not all(isinstance(fact.get(k), str) for k in triple):
            return "skipped"
        if all(fact[k] == value for k, value in triple.items()):
            return "exists"

    result = call("mempalace_kg_add", {**triple, "source_file": "Origin: observed · git remote origin"})
    if (result.handled and not result.unknown_outcome and isinstance(result.value, dict)
            and result.value.get("success") is True and not result.value.get("error")):
        return "written"
    return "skipped"
