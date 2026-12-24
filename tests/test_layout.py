"""Keep test-only assets outside deployable source trees."""

from collections import Counter
import importlib.util
import json
import os
from pathlib import Path
import subprocess

import pytest


REPOSITORY = Path(__file__).resolve().parents[1]
SUPPORT_FILES = {
    "authority_fixture.py",
    "portable_lifecycle_fixture.py",
    "runtime_support.py",
    "runtime_worker.py",
    "service_fixture.py",
}


def test_deployable_trees_do_not_contain_test_assets():
    misplaced = []
    for directory in ("hooks", "skills", "sidecar/src", "sidecar/tests"):
        root = REPOSITORY / directory
        for path in root.rglob("*"):
            if path.name.startswith(".") or "__pycache__" in path.parts:
                continue
            if (
                path.name in SUPPORT_FILES
                or (path.is_file() and path.match("test_*.py"))
                or (path.is_dir() and path.name == "tests")
            ):
                misplaced.append(str(path.relative_to(REPOSITORY)))
    assert not misplaced, f"Test assets in deployable trees: {misplaced}"


def test_test_module_basenames_are_unique():
    counts = Counter(path.name for path in (REPOSITORY / "tests").rglob("test_*.py"))
    assert {name: count for name, count in counts.items() if count > 1} == {}


def test_test_directories_are_not_packages():
    assert list((REPOSITORY / "tests").rglob("__init__.py")) == []


@pytest.mark.parametrize(
    ("module", "relative_path"),
    [
        ("copilot_transcript", "hooks/copilot_transcript.py"),
        ("dispatch", "hooks/dispatch.py"),
        ("_hooklib", "hooks/_hooklib/__init__.py"),
        ("mempalace_tasks", "sidecar/src/mempalace_tasks/__init__.py"),
        ("dream_procedure", "skills/dreaming/scripts/dream_procedure.py"),
        ("dream_hub", "skills/dreaming/scripts/dream_hub.py"),
        ("dream_wing", "skills/dreaming/scripts/dream_wing.py"),
        ("dream_procedural_store", "skills/dreaming/scripts/dream_procedural_store.py"),
        ("dream_procedural_sources", "skills/dreaming/scripts/dream_procedural_sources.py"),
        ("dream_procedural_drafts", "skills/dreaming/scripts/dream_procedural_drafts.py"),
        ("procedural_context", "hooks/procedural_context.py"),
        ("palace_backup", "skills/mempalace-backup/scripts/palace_backup.py"),
        ("palace_wing", "skills/mempalace-backup/scripts/palace_wing.py"),
        ("palace_wing_lib", "skills/mempalace-backup/scripts/palace_wing_lib.py"),
        ("authority_fixture", "tests/sidecar/authority_fixture.py"),
        ("test_snapshot", "tests/sidecar/test_snapshot.py"),
        ("test_dream_procedural_palace", "tests/dreaming/test_dream_procedural_palace.py"),
    ],
)
def test_imports_resolve_to_checkout(module, relative_path):
    specification = importlib.util.find_spec(module)
    assert specification is not None
    assert Path(specification.origin).resolve() == REPOSITORY / relative_path


def test_sidecar_workers_stay_beside_their_consumers():
    sidecar = REPOSITORY / "tests" / "sidecar"
    for name in SUPPORT_FILES | {"test_execution.py", "test_cli.py"}:
        assert (sidecar / name).is_file()


def test_readme_install_registers_only_dispatcher(tmp_path):
    home = tmp_path / "custom copilot"
    hooks = home / "hooks"
    hooks.mkdir(parents=True)
    for name in ("palace-reflex", "mempalace-save", "task-steering", "procedural-context", "fsx"):
        (hooks / f"{name}.json").write_text("unrelated" if name == "fsx" else "{}")
    previous = tmp_path / "old-checkout.py"
    previous.write_text("previous")
    (hooks / "palace-reflex.py").symlink_to(previous)
    section = (REPOSITORY / "README.md").read_text().split("# 1.3 ", 1)[1]
    commands = section.split("\n", 1)[1].split("```", 1)[0]
    subprocess.run(["bash", "-ec", commands], cwd=REPOSITORY, check=True,
                   env={"PATH": os.defpath, "HOME": str(tmp_path), "COPILOT_HOME": str(home)})
    assert (hooks / "fsx.json").read_text() == "unrelated"
    assert previous.read_text() == "previous"
    assert not (hooks / "palace-reflex.py").is_symlink()
    assert {p.name for p in hooks.glob("*.json")} == {"fsx.json", "mempalace-hooks.json"}
    registrations = [p.name for p in (REPOSITORY / "hooks").glob("*.json")
                     if "hooks" in json.loads(p.read_text())]
    assert registrations == ["mempalace-hooks.json"]
    assert not list((REPOSITORY / "hooks").glob("*.json.example"))
    for path in ("dispatch.py", "palace-reflex.py", "copilot_capture.py", "copilot_transcript.py",
                 "procedural_context.py", "task_steering.py", "_hooklib/state.py",
                 "handlers/procedural.py", "../skills/dreaming/scripts/dream_procedure.py"):
        assert (hooks / path).read_bytes() == (REPOSITORY / "hooks" / path).read_bytes()
