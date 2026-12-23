"""Parent-side estimate steering hook, exercised against a fake task CLI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "hooks" / "task_steering.py"
SESSION = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
AGENT = "worker-agent-1"

FAKE_CLI = r'''
import sys, time
from pathlib import Path
response, log = Path(sys.argv[1]), Path(sys.argv[2])
with log.open("a") as handle:
    handle.write(" ".join(sys.argv[3:]) + "\n")
body = response.read_text()
if body.startswith("SLEEP"):
    time.sleep(10)
if body.startswith("FAIL"):
    sys.exit(3)
sys.stdout.write(body)
'''


def row(task="tsk_a", attempt="att_a", level="over", session=SESSION, agent=AGENT, ratio=1.3):
    return {
        "id": task, "title": f"Title {task}", "status": "in_progress",
        "attempt_id": attempt, "attempt_status": "running",
        "coordination_mode": "cooperative_native",
        "native": {"session_id": session, "session_generation": 1},
        "native_agent_id": agent, "needs_attention": True,
        "steering": {"code": "over_estimate", "level": level, "estimate_seconds": 600,
                     "elapsed_seconds": int(600 * ratio), "ratio": ratio,
                     "attempt_id": attempt, "since": "2026-12-23T12:00:00Z"},
    }


def frame(*rows):
    return json.dumps({"inspection_schema_version": 1, "command": "list",
                       "data": {"rows": list(rows), "next_cursor": None}, "error": None}) + "\n"


class Harness:
    def __init__(self, root: Path, throttle=0, timeout=2.0):
        self.root = root
        self.response = root / "response.txt"
        self.log = root / "calls.log"
        fake = root / "fake_cli.py"
        fake.write_text(FAKE_CLI)
        self.state = root / "state"
        self.config = root / "steering.json"
        self.config.write_text(json.dumps({
            "command": [sys.executable, str(fake), str(self.response), str(self.log)],
            "throttle_seconds": throttle, "timeout_seconds": timeout,
            "state_dir": str(self.state),
        }))
        self.respond(frame())

    def respond(self, body: str) -> None:
        self.response.write_text(body)

    def calls(self) -> int:
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def run(self, event: str, payload: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--config", str(self.config), "--event", event],
            input=json.dumps(payload), capture_output=True, text=True, timeout=30)

    def dispatch(self, event, payload, **options):
        path = self.root / "hooks.config.json"
        path.write_text(json.dumps({"version": 1, "handlers": {
            "steering": {"config": json.loads(self.config.read_text()), **options},
            "procedural": {"enabled": False},
        }}))
        path.chmod(0o600)
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT.with_name("dispatch.py")),
             "--config", str(path), "--event", event],
            env={**os.environ, "COPILOT_HOME": str(self.root), "COPILOT_MEMPALACE_HOOKS_DISABLE": ""},
            input=json.dumps(payload), capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)


def copilot(**extra):
    return {"sessionId": SESSION, "timestamp": 1, "cwd": "/w", "toolName": "bash",
            "toolArgs": "{}", **extra}


def claude(event="PostToolUse", **extra):
    return {"session_id": SESSION, "hook_event_name": event, "cwd": "/w",
            "tool_name": "Bash", "tool_input": {}, **extra}


def context(result: subprocess.CompletedProcess) -> str | None:
    assert result.returncode == 0, result.stderr
    if not result.stdout.strip():
        return None
    body = json.loads(result.stdout)
    if "hookSpecificOutput" in body:
        return body["hookSpecificOutput"]["additionalContext"]
    return body["additionalContext"]


@pytest.fixture
def hook(tmp_path):
    return Harness(tmp_path)


def test_steering_disabled_by_default(hook):
    hook.respond(frame(row()))
    assert hook.dispatch("postToolUse", copilot(agentId=AGENT)) == {}
    assert hook.dispatch("userPromptSubmitted", copilot(prompt="go")) == {}
    assert hook.calls() == 0 and not hook.state.exists()


def test_parent_failure_does_not_consume_legacy_notification(hook):
    hook.respond(frame(row()))
    assert context(hook.run("after-tool-failure", copilot())) is None
    assert hook.calls() == 0
    assert "tsk_a" in context(hook.run("prompt", copilot(prompt="go")))


def test_steering_enabled_legacy_equivalence(hook, tmp_path):
    other = tmp_path / "dispatched"
    other.mkdir()
    routed = Harness(other)

    def compare(legacy_event, event, payload):
        text = context(hook.run(legacy_event, payload))
        expected = {"additionalContext": f"[steering] {text}"} if text else {}
        assert routed.dispatch(event, payload, enabled=True) == expected
        assert routed.calls() == hook.calls()

    for target in (hook, routed):
        target.respond(frame(row(), row(task="ignored", session=OTHER)))
    compare("after-tool", "postToolUse", copilot(agentId=AGENT))
    compare("after-tool-failure", "postToolUseFailure", claude("PostToolUseFailure", agent_id=AGENT))
    compare("after-tool-failure", "postToolUseFailure", copilot())
    assert hook.calls() == 0
    compare("prompt", "userPromptSubmitted", copilot(prompt="go"))
    compare("after-tool", "postToolUse", copilot())
    for target in (hook, routed):
        target.respond(frame(row(level="far_over", ratio=2.4)))
    compare("after-tool", "postToolUse", claude())
    assert hook.calls() == 3


def test_steering_caps_slow_cli_by_inline_budget(hook):
    hook.respond("SLEEP")
    start = time.monotonic()
    assert hook.dispatch("postToolUse", copilot(), enabled=True, budget_ms={"postToolUse": 200}) == {}
    assert time.monotonic() - start < 1.5
    assert hook.calls() == 1
    hook.respond(frame(row()))
    assert "tsk_a" in hook.dispatch("postToolUse", copilot(), enabled=True)["additionalContext"]


def test_steering_caps_ledger_wait_by_inline_budget(hook, monkeypatch):
    from _hooklib.state import locked_bytes
    from dispatch import dispatch

    monkeypatch.setenv("COPILOT_HOME", str(hook.root))
    monkeypatch.delenv("COPILOT_MEMPALACE_HOOKS_DISABLE", raising=False)
    settings = {"handlers": {
        "steering": {"enabled": True, "config": json.loads(hook.config.read_text()),
                     "budget_ms": {"postToolUseFailure": 20}},
        "procedural": {"enabled": False},
    }}
    with locked_bytes(hook.state, f"{SESSION}.json"):
        start = time.monotonic()
        assert dispatch("postToolUseFailure", json.dumps(copilot(agentId=AGENT)).encode(),
                        settings) == "{}"
        assert time.monotonic() - start < 0.2
    assert not (hook.state / f"{SESSION}.json").exists()


def test_subagent_events_only_count_and_never_emit(hook):
    hook.respond(frame(row()))
    for _ in range(3):
        assert context(hook.run("after-tool", copilot(agentId=AGENT, agentType="general-purpose"))) is None
    assert context(hook.run("after-tool-failure", claude("PostToolUseFailure", agent_id=AGENT))) is None
    assert hook.calls() == 0
    message = context(hook.run("after-tool", copilot()))
    assert "4 tool calls" in message and "1 failure" in message


def test_parent_event_emits_once_then_dedups(hook):
    hook.respond(frame(row()))
    message = context(hook.run("after-tool", copilot()))
    assert "tsk_a" in message and "Title tsk_a" in message and "1.3" in message
    assert "write_agent" in message and AGENT in message
    for option in ("justification", "expand", "yield", "approach", "request_changes", "hold", "user"):
        assert option in message
    assert "advisory" in message
    assert context(hook.run("after-tool", copilot())) is None
    assert hook.calls() == 2


def test_level_escalation_emits_again(hook):
    hook.respond(frame(row()))
    assert context(hook.run("prompt", copilot(prompt="hi"))) is not None
    hook.respond(frame(row(level="far_over", ratio=2.4)))
    message = context(hook.run("prompt", copilot(prompt="hi")))
    assert "far_over" in message and "2.4" in message


def test_other_session_and_within_rows_ignored(hook):
    hook.respond(frame(row(session=OTHER), row(task="tsk_b", level="within"),
                       {"id": "tsk_c", "steering": None, "native": {"session_id": SESSION}}))
    assert context(hook.run("after-tool", copilot())) is None


def test_throttle_skips_cli_reads(tmp_path):
    hook = Harness(tmp_path, throttle=120)
    assert context(hook.run("after-tool", copilot())) is None
    hook.respond(frame(row()))
    assert context(hook.run("after-tool", copilot())) is None
    assert hook.calls() == 1


def test_claude_dialect_output_shape(hook):
    hook.respond(frame(row()))
    result = hook.run("prompt", {"session_id": SESSION, "hook_event_name": "UserPromptSubmit",
                                 "prompt": "go"})
    body = json.loads(result.stdout)
    assert body["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "tsk_a" in body["hookSpecificOutput"]["additionalContext"]


def test_copilot_dialect_output_shape(hook):
    hook.respond(frame(row()))
    body = json.loads(hook.run("after-tool", copilot()).stdout)
    assert set(body) == {"additionalContext"}


@pytest.mark.parametrize("body", ["FAIL", "not json\n", json.dumps({"data": {"rows": "x"}}), "[]"])
def test_cli_failures_are_silent(hook, body):
    hook.respond(body)
    result = hook.run("after-tool", copilot())
    assert result.returncode == 0 and result.stdout == ""


def test_cli_timeout_is_silent(tmp_path):
    hook = Harness(tmp_path, timeout=0.5)
    hook.respond("SLEEP")
    result = hook.run("after-tool", copilot())
    assert result.returncode == 0 and result.stdout == ""


@pytest.mark.parametrize("stdin", ["", "garbage", "[]", json.dumps({"toolName": "x"})])
def test_bad_payloads_are_silent(hook, stdin):
    hook.respond(frame(row()))
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(hook.config), "--event", "after-tool"],
        input=stdin, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and result.stdout == ""


def test_missing_config_is_off(hook):
    result = subprocess.run([sys.executable, str(SCRIPT), "--event", "after-tool"],
                            input=json.dumps(copilot()), capture_output=True, text=True, timeout=30,
                            env={"PATH": "/usr/bin:/bin"})
    assert result.returncode == 0 and result.stdout == ""


def test_cli_invoked_with_needs_attention_json(hook):
    hook.run("after-tool", copilot())
    call = hook.log.read_text()
    assert "list" in call and "--needs-attention" in call and "--json" in call


def test_permissive_state_dir_is_skipped(hook):
    hook.state.mkdir(mode=0o700)
    hook.state.chmod(0o755)
    hook.respond(frame(row()))
    result = hook.run("after-tool", copilot())
    assert result.returncode == 0 and result.stdout == "" and hook.calls() == 0


def test_symlinked_state_dir_is_skipped(hook, tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    hook.state.symlink_to(real)
    hook.respond(frame(row()))
    result = hook.run("after-tool", copilot())
    assert result.returncode == 0 and result.stdout == "" and hook.calls() == 0
    assert list(real.iterdir()) == []


def test_symlink_at_lock_or_state_path_is_not_followed(hook, tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    hook.state.mkdir(mode=0o700)
    hook.run("after-tool", copilot(agentId=AGENT))
    for path in hook.state.iterdir():
        path.unlink()
        path.symlink_to(victim)
    hook.respond(frame(row()))
    result = hook.run("after-tool", copilot())
    assert result.returncode == 0 and result.stdout == ""
    assert victim.read_text() == "keep"


def test_default_state_dir_is_per_user(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("task_steering", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    assert module.default_state_dir() == tmp_path / "run" / "copilot-task-steering"
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert module.default_state_dir() == tmp_path / "home" / ".cache" / "copilot-task-steering"
