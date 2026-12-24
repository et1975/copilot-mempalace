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
from dream_procedural_store import StoreUnavailable


@dataclass(frozen=True)
class WingResolution:
    wing: str | None
    status: Literal["explicit", "existing", "proposed", "ambiguous"]
    candidates: list[str]
    remote_repo: str | None = None
    alias_subjects: tuple[str, ...] = ()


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


def _repository(remote_repo: str | None) -> str | None:
    if not remote_repo:
        return None
    try:
        return repository_key(remote_repo)
    except ValueError:
        return None


def _active_aliases(call, **query) -> set[tuple[str, str]]:
    result = call("mempalace_kg_query", query)
    payload = result.value
    if (not result.handled or result.unknown_outcome or not isinstance(payload, dict)
            or payload.get("error") or payload.get("success") is False
            or not isinstance(payload.get("active_facts"), list)):
        raise StoreUnavailable("cannot verify active repository aliases")
    aliases = set()
    for fact in payload["active_facts"]:
        if not isinstance(fact, dict) or not all(
            isinstance(fact.get(k), str) for k in ("subject", "predicate", "object")
        ):
            raise StoreUnavailable("invalid repository alias response")
        if fact["predicate"] == "has_remote" and (repo := _repository(fact["object"])):
            aliases.add((fact["subject"], repo))
    return aliases


def resolve_wing(cwd: Path, *, known_wings: Iterable[str], override: str | None,
                 remote_repo: str | None, call=hub_call) -> WingResolution:
    """Combine name matches with active aliases for the full observed repository."""
    cwd = cwd.resolve()
    root = next((p for p in (cwd, *cwd.parents) if (p / ".git").exists()), cwd)
    if explicit := override or _configured_wing(root):
        wing = canonical_wing(explicit)
        return WingResolution(wing, "explicit", [wing])

    directory = normalize_wing_name((main_worktree_dir(cwd) or root).name)
    repo = _repository(remote_repo)
    remote = normalize_wing_name(repo.split("/")[1]) if repo else None
    candidates = [remote, directory] if remote and remote != directory else [directory]
    known = set(known_wings)
    subjects = {
        name
        for candidate in candidates
        for name in wing_aliases(candidate, known=known)
        if name in known
    }
    matches = {normalize_wing_name(name) for name in subjects}
    if repo:
        aliases = _active_aliases(call, entity=repo, direction="incoming")
        for wing, target in aliases:
            if target == repo:
                matches.add(canonical_wing(wing))
                subjects.add(wing)
    if len(matches) > 1:
        return WingResolution(None, "ambiguous", candidates, repo)
    if matches:
        return WingResolution(matches.pop(), "existing", candidates, repo, tuple(sorted(subjects)))
    return WingResolution(canonical_wing(directory), "proposed", candidates, repo)


def record_alias_fact(res: WingResolution, remote_repo: str | None, *,
                      call=hub_call) -> Literal["written", "exists", "skipped"]:
    """Record an observed origin only after a reliable active-fact lookup."""
    repo = _repository(remote_repo)
    if (not repo or repo != res.remote_repo or not res.wing
            or res.status not in {"existing", "proposed"} or len(set(res.candidates)) != 2):
        return "skipped"
    # KG entity IDs preserve punctuation. An exact canonical hit can hide the
    # legacy entity entirely, so query its spelling too, not just its slug.
    targets = set()
    for subject in wing_aliases(res.wing, known=res.alias_subjects):
        if normalize_wing_name(subject) != res.wing:
            continue
        try:
            aliases = _active_aliases(call, entity=subject)
        except StoreUnavailable:
            return "skipped"
        targets.update(target for wing, target in aliases if normalize_wing_name(wing) == res.wing)
    if repo in targets:
        return "exists"
    if any(target.split("/")[1] == repo.split("/")[1] for target in targets):
        return "skipped"

    triple = {"subject": res.wing, "predicate": "has_remote", "object": repo}
    result = call("mempalace_kg_add", {**triple, "source_file": "Origin: observed · git remote origin"})
    if (result.handled and not result.unknown_outcome and isinstance(result.value, dict)
            and result.value.get("success") is True and not result.value.get("error")):
        return "written"
    return "skipped"
