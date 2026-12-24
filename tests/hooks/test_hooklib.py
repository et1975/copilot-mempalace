"""Contracts shared by the dispatcher and the independently runnable adapters."""
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

import pytest

import procedural_context
import task_steering
from _hooklib import defaults, diagnostics, state
from _hooklib.budget import Deadline
from _hooklib.payload import Payload, normalize_event
from _hooklib.state import StateUnavailable, locked_state, read_private


@pytest.mark.parametrize(("claude", "camel", "event"), [
    ("PreToolUse", "preToolUse", "pre_tool"),
    ("PostToolUse", "postToolUse", "post_tool"),
    ("PostToolUseFailure", "postToolUseFailure", "post_tool_failure"),
    ("UserPromptSubmit", "userPromptSubmitted", "user_prompt"),
    ("SessionStart", "sessionStart", "session_start"),
    ("SessionEnd", "sessionEnd", "session_end"),
    ("Stop", "agentStop", "agent_stop"),
    ("PreCompact", "preCompact", "pre_compact"),
])
def test_normalize_event_both_dialects(claude, camel, event):
    assert normalize_event(claude) == normalize_event(camel) == event


def test_unknown_event_raises():
    with pytest.raises(KeyError):
        normalize_event("pre_tool")


def test_payload_snake_equals_camel():
    snake = Payload.parse(b'{"session_id":"s","cwd":"/w","tool_name":"git",'
                          b'"tool_input":{"arg":1},"prompt":"check"}', "PreToolUse")
    camel = Payload.parse(b'{"sessionId":"s","cwd":"/w","toolName":"git",'
                          b'"toolArgs":"{\\"arg\\":1}","prompt":"check"}', "pre_tool")
    assert (snake.dialect, camel.dialect) == ("claude", "camel")
    for payload in (snake, camel):
        assert payload.event == "pre_tool"
        assert (payload.session_id, payload.cwd, payload.tool_name,
                payload.tool_args, payload.prompt) == ("s", "/w", "git", {"arg": 1}, "check")
    assert Payload.parse(b"{}", "sessionStart").session_id is None


@pytest.mark.parametrize("raw", [
    b'{"session_id":"s","sessionId":"t"}',
    b'{"sessionId":"s","tool_input":{}}',
    b'{"sessionId":"s","sessionId":"t"}',
    b'{"toolArgs":"[]"}',
    b'{"hook_event_name":"Stop"}',
])
def test_bad_payload_cannot_confuse_sessions_or_events(raw):
    with pytest.raises(ValueError):
        Payload.parse(raw, "preToolUse")


def test_deadline_uses_elapsed_time_and_clamps_at_zero(monkeypatch):
    now = 123_000_000
    monkeypatch.setattr(time, "monotonic_ns", lambda: now)
    budget = Deadline(10)
    now += 7_000_000
    assert budget.remaining_ms() == 3
    now += 4_000_000
    assert budget.remaining_ms() == 0


def test_read_private_rejects_symlink_and_oversize(tmp_path):
    path = tmp_path / "data"
    path.write_bytes(b"safe")
    path.chmod(0o600)
    assert read_private(path, 4) == b"safe"
    with pytest.raises(StateUnavailable):
        read_private(path, 3)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(StateUnavailable):
        read_private(link)
    link.unlink()
    os.link(path, link)
    with pytest.raises(StateUnavailable):
        read_private(path)


def test_locked_state_commits_only_on_success(tmp_path):
    with locked_state(tmp_path, "counter") as data:
        data["count"] = 1
    with pytest.raises(RuntimeError), locked_state(tmp_path, "counter") as data:
        data["count"] = 2
        raise RuntimeError
    with locked_state(tmp_path, "counter") as data:
        assert data == {"count": 1}
    assert stat.S_IMODE((tmp_path / "counter").stat().st_mode) == 0o600


def test_locked_state_times_out_after_0_3s(tmp_path):
    with locked_state(tmp_path, "counter"):
        started = time.monotonic()
        with pytest.raises(StateUnavailable, match="busy"), locked_state(tmp_path, "counter"):
            pytest.fail("concurrent writer acquired the lock")
        assert 0.29 <= time.monotonic() - started < 1


def test_no_fcntl_raises_state_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "HAVE_FCNTL", False)
    with pytest.raises(StateUnavailable), locked_state(tmp_path, "counter"):
        pytest.fail("state writer ran without locking")
    diagnostics.record(tmp_path, "save", "timeout", "ignored")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("hook", [procedural_context, task_steering])
def test_legacy_hooks_silently_abstain_without_fcntl(tmp_path, monkeypatch, capsys, hook):
    monkeypatch.setattr(state, "HAVE_FCNTL", False)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"command": ["unused"], "state_dir": str(tmp_path / "state")}))
    monkeypatch.setattr(sys, "argv", ["hook", "--config", str(config), "--event", "prompt"])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b'{"sessionId":"s","agentId":"a"}')))
    assert hook.main() == 0
    assert capsys.readouterr() == ("", "")
    assert not (tmp_path / "state").exists()


def test_malformed_prompt_still_invalidates_legacy_pairing(tmp_path):
    scope = procedural_context.Scope(tmp_path, "owner/repo", tmp_path, "wing", None)
    cfg = procedural_context.Config(Path(sys.executable), tmp_path / "script", tmp_path, scope)
    with pytest.raises(ValueError):
        event = procedural_context.normalize("prompt", {"sessionId": "s", "prompt": 123})
        procedural_context.handle(cfg, event)
    assert len(list(tmp_path.glob("*/uncertain"))) == 1


@pytest.mark.parametrize("hook", [procedural_context, task_steering])
def test_isolated_python_legacy_entrypoints_do_not_require_pythonpath(hook):
    env = {"PATH": os.defpath}
    if "LD_LIBRARY_PATH" in os.environ:
        env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
    result = subprocess.run([sys.executable, "-I", hook.__file__, "--event", "prompt"],
                            env=env, input=b"{}", capture_output=True, timeout=5)
    assert result.returncode == 0 and not result.stdout and not result.stderr


@pytest.mark.parametrize("hook", [procedural_context, task_steering])
@pytest.mark.parametrize("init", ["", "raise RuntimeError('broken installation')"])
def test_broken_or_partial_hooklib_never_denies_or_uses_fallback(tmp_path, hook, init):
    script = tmp_path / Path(hook.__file__).name
    shutil.copyfile(hook.__file__, script)
    package = tmp_path / "_hooklib"
    package.mkdir()
    (package / "__init__.py").write_text(init)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"command": ["unused"], "state_dir": str(tmp_path / "state")}))
    result = subprocess.run([sys.executable, str(script), "--event", "prompt", "--config", str(config)],
                            input=b'{"sessionId":"s","agentId":"worker"}', capture_output=True, timeout=5)
    assert result.returncode == 0 and not result.stdout and not result.stderr
    assert not (tmp_path / "state").exists()


@pytest.mark.parametrize("defect", [
    "oversized-read", "oversized-write", "public-data", "public-lock", "hardlink-data", "hardlink-lock",
])
def test_standalone_steering_rejects_unsafe_ledger_without_replacing_it(tmp_path, defect):
    script = tmp_path / "task_steering.py"
    shutil.copyfile(task_steering.__file__, script)
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    config = tmp_path / "steering.json"
    config.write_text(json.dumps({"command": ["unused"], "state_dir": str(root)}))
    path = root / "s.json"
    original = b"{}" + (b" " * (256 * 1024) if defect == "oversized-read" else b"")
    path.write_bytes(original)
    path.chmod(0o600)
    target = root / ".s.json.lock" if defect.endswith("-lock") else path
    target.touch(mode=0o600, exist_ok=True)
    if defect.startswith("public-"):
        target.chmod(0o644)
    elif defect.startswith("hardlink-"):
        os.link(target, tmp_path / "other")
    agent = "x" * (256 * 1024) if defect == "oversized-write" else "worker"
    before = path.stat().st_ino
    result = subprocess.run([sys.executable, str(script), "--event", "after-tool", "--config", str(config)],
                            input=json.dumps({"sessionId": "s", "agentId": agent}).encode(),
                            capture_output=True, timeout=5)
    assert result.returncode == 0 and not result.stdout and not result.stderr
    assert path.stat().st_ino == before and path.read_bytes() == original


def test_steering_does_not_create_state_through_a_symlink(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    config = tmp_path / "steering.json"
    config.write_text(json.dumps({"command": ["unused"], "state_dir": str(link / "state")}))
    result = subprocess.run([sys.executable, task_steering.__file__, "--event", "after-tool",
                             "--config", str(config)], capture_output=True,
                            input=b'{"sessionId":"s","agentId":"worker"}', timeout=5)
    assert result.returncode == 0 and not result.stdout and not result.stderr
    assert not list(real.iterdir())


@pytest.mark.parametrize("name", ["../escape", ".", "..", "/absolute", "sub/file", ""])
def test_locked_state_rejects_unsafe_names(tmp_path, name):
    with pytest.raises(StateUnavailable), locked_state(tmp_path, name):
        pytest.fail("unsafe state name accepted")
    assert not list(tmp_path.iterdir())


def test_diagnostics_ring_keeps_last_64_and_is_0600(tmp_path):
    for i in range(66):
        diagnostics.record(tmp_path, "save", "error", f"line\n{i}")
    path = tmp_path / "dispatch-diagnostics.jsonl"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    assert [entry["detail"] for entry in events] == [f"line\n{i}" for i in range(2, 66)]
    assert events[-1]["handler"] == "save"
    assert events[-1]["kind"] == "error"


def test_diagnostics_noop_without_state_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    diagnostics.record(None, "save", "timeout", "")
    assert not list(tmp_path.iterdir())


def test_state_root_session_then_fallback_0700(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    session = defaults.state_root("session-one")
    assert session == tmp_path / "session-state/session-one/files/mempalace-hooks"
    fallback = defaults.state_root(None)
    assert fallback == tmp_path / "hooks-state/mempalace"
    for root in (session, fallback):
        assert stat.S_IMODE(root.stat().st_mode) == 0o700


@pytest.mark.parametrize("session", ["../oops", "..", ".", "a/b", "/x", "a\\b", "x\0y"])
def test_bad_session_never_becomes_a_state_path(tmp_path, monkeypatch, session):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    assert defaults.state_root(session) is None
    assert not list(tmp_path.iterdir())


def test_state_root_rejects_unsafe_ancestors_before_creating_children(tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(other)
    monkeypatch.setenv("COPILOT_HOME", str(alias / "missing"))
    assert defaults.state_root("session") is None
    assert not list(other.iterdir())
    other.chmod(0o777)
    monkeypatch.setenv("COPILOT_HOME", str(other))
    assert defaults.state_root(None) is None
    assert not list(other.iterdir())


def test_unsafe_state_artifacts_are_not_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    root = defaults.state_root(None)
    victim = tmp_path / "victim"
    victim.write_bytes(b"preserve")
    victim.chmod(0o600)
    ring = root / "dispatch-diagnostics.jsonl"
    ring.symlink_to(victim)
    diagnostics.record(root, "x", "error", "")
    assert ring.is_symlink() and victim.read_bytes() == b"preserve"
    (root / "counter").symlink_to(victim)
    with pytest.raises(StateUnavailable), locked_state(root, "counter"):
        pytest.fail("followed symlink")
    root.chmod(0o755)
    assert defaults.state_root(None) is None
    assert stat.S_IMODE(root.stat().st_mode) == 0o755


def test_steering_single_file_still_records_agent_counts(tmp_path):
    hook = tmp_path / "task_steering.py"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "hooks" / hook.name, hook)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"command": ["unused"], "state_dir": str(tmp_path / "state")}))
    result = subprocess.run([sys.executable, "-I", str(hook), "--event", "after-tool",
                             "--config", str(config)], capture_output=True,
                            input=b'{"sessionId":"s","agentId":"worker"}', timeout=5)
    assert result.returncode == 0 and not result.stdout and not result.stderr
    data = json.loads((tmp_path / "state/s.json").read_bytes())
    assert data["agents"]["worker"] == {"tool_calls": 1, "failures": 0}
