"""Exercise the installed command boundary as well as routing in isolation."""
import json
import multiprocessing
from multiprocessing import connection
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from dispatch import Handler, dispatch, load_config, main


HOOKS = Path(__file__).resolve().parents[2] / "hooks"
PRE = b'{"sessionId":"s","toolName":"bash","toolArgs":"{\\"command\\":\\"pwd\\"}"}'


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_HOME", str(tmp_path))
    monkeypatch.delenv("COPILOT_MEMPALACE_HOOKS_CONFIG", raising=False)
    monkeypatch.delenv("COPILOT_MEMPALACE_HOOKS_DISABLE", raising=False)


@pytest.fixture
def installed(tmp_path):
    directory = tmp_path / "hooks"
    shutil.copytree(HOOKS / "_hooklib", directory / "_hooklib")
    shutil.copyfile(HOOKS / "dispatch.py", directory / "dispatch.py")
    (directory / "handlers").mkdir()
    shutil.copyfile(HOOKS / "handlers/__init__.py", directory / "handlers/__init__.py")
    return directory


def cli(directory, *args, raw=PRE, event="preToolUse"):
    result = subprocess.run(
        [sys.executable, "-I", str(directory / "dispatch.py"), "--event", event, *args],
        input=raw, capture_output=True, timeout=3,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout), result.stderr


def install_handler(directory, name="reflex", *, body="return 'ok'", kind="inline", event="pre_tool"):
    (directory / f"handlers/{name}.py").write_text(f"""
from dispatch import Handler

def run(payload, config, deadline):
    {body}

HANDLER = Handler({name!r}, frozenset({{{event!r}}}), None, {{{event!r}: 300}}, {kind!r}, run)
""")


def write_config(path, **handlers):
    path.write_text(json.dumps({"version": 1, "handlers": handlers}))
    path.chmod(0o600)
    return path


def records(home):
    ring = home / "session-state/s/files/mempalace-hooks/dispatch-diagnostics.jsonl"
    return [json.loads(line) for line in ring.read_bytes().splitlines()]


def test_reflex_legacy_equivalence(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_MEMPALACE_HOOKS_DISABLE", "procedural")
    calls = [
        ("Grep", {}, "ws_grep", False),
        ("grep_search", {}, "ws_grep", True),
        ("web_fetch", {}, "web", True),
        ("Bash", {"command": "ls -R"}, "terminal", True),
        ("store_memory", {"fact": "use hooks/example.py"}, "store_memory", True),
        ("mempalace-mempalace_search", {}, "satisfy", False),
        ("web_fetch", {}, "web", False),
    ]
    expected = []
    for mode in ("legacy", "dispatch"):
        root = tmp_path / mode
        root.mkdir()
        monkeypatch.setenv("TMPDIR", str(root))
        ring = root / "copilot-palace-reflex-s.log"
        tokens = []
        for index, (name, args, token, nudged) in enumerate(calls):
            raw = json.dumps({"session_id": "s", "hook_event_name": "PreToolUse",
                              "tool_name": name, "tool_input": args}).encode()
            if mode == "legacy":
                result = subprocess.run([sys.executable, "-I", str(HOOKS / "palace-reflex.py")],
                                        input=raw, capture_output=True, timeout=3)
                assert result.returncode == 0, result.stderr
                output = json.loads(result.stdout or b"{}")
                context = output.get("hookSpecificOutput", {}).get("additionalContext")
                assert bool(context) == nudged
                expected.append(context)
            else:
                output, _ = cli(HOOKS, raw=raw)
                context = f"[reflex] {expected[index]}" if nudged else None
            assert output == ({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "additionalContext": context,
            }} if nudged else {})
            tokens.append(token)
            assert ring.read_text().splitlines() == tokens[-6:]


def test_reflex_camel_tool_args_update_same_ring(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("COPILOT_MEMPALACE_HOOKS_DISABLE", "procedural")
    raw = json.dumps({"sessionId": "s", "toolName": "task",
                      "toolArgs": json.dumps({"agent_type": "explore"})}).encode()
    output, _ = cli(HOOKS, raw=raw)
    assert "mempalace_search" in output["hookSpecificOutput"]["additionalContext"]
    assert (tmp_path / "copilot-palace-reflex-s.log").read_text() == "subagent\n"


@pytest.mark.parametrize("kind", ["inline", "subprocess"])
def test_handler_exception_outputs_empty_exit0(installed, tmp_path, kind):
    install_handler(installed, body="print('noise'); raise SystemExit('private text')", kind=kind)
    assert cli(installed) == ({}, b"")
    entry, = records(tmp_path)
    assert entry["handler"] == "reflex" and entry["kind"] == "error"
    assert "private text" not in entry["detail"]


@pytest.mark.parametrize("module", ["handlers/reflex.py", "_hooklib/__init__.py"])
def test_broken_handler_import_outputs_empty_exit0(installed, module):
    (installed / module).write_text("print('noise'); raise RuntimeError('bad import')")
    assert cli(installed) == ({}, b"")


@pytest.mark.parametrize("raw", [b"null", b"{", b'{"session_id":"s","sessionId":"s"}',
                                 b'{"hook_event_name":"Stop"}',
                                 pytest.param(PRE + b" " * (1024 * 1024), id="oversize")])
def test_bad_input_never_runs_handler(installed, raw):
    install_handler(installed)
    assert cli(installed, raw=raw) == ({}, b"")


@pytest.mark.parametrize("kind", ["inline", "subprocess"])
def test_pre_tool_never_emits_permission_decision(installed, kind):
    install_handler(installed, body="""print('{"permissionDecision":"deny"}')
    return payload.tool_name + ':' + payload.tool_args['command']""", kind=kind)
    assert cli(installed) == ({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "additionalContext": "[reflex] bash:pwd",
    }}, b"")


def test_non_text_result_cannot_publish_handler_output(installed, tmp_path):
    install_handler(installed, body="return {'permissionDecision': 'deny'}")
    assert cli(installed) == ({}, b"")
    assert records(tmp_path)[0]["kind"] == "error"


def test_registered_command_enforces_configured_child_timeout(installed, tmp_path, monkeypatch):
    install_handler(installed, body="return payload.data['toolName']")
    install_handler(installed, "procedural", kind="subprocess",
                    body="import time; time.sleep(10)")
    write_config(installed / "mempalace-hooks.config.json",
                 procedural={"enabled": True, "budget_ms": {"preToolUse": 150}})
    monkeypatch.setenv("COPILOT_HOOK_DIR", str(installed))
    entry, = json.loads((HOOKS / "mempalace-hooks.json").read_text())["hooks"]["preToolUse"]
    result = subprocess.run(["/bin/sh", "-c", entry["command"]], input=PRE,
                            capture_output=True, timeout=1)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "additionalContext": "[reflex] bash",
    }}
    assert records(tmp_path)[0]["kind"] == "timeout"


def test_unrelated_handler_not_imported(installed):
    marker = installed / "imported"
    (installed / "handlers/save.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()")
    assert cli(installed) == ({}, b"")
    assert not marker.exists()


def test_kill_switch(installed, monkeypatch, tmp_path):
    (installed / "handlers/reflex.py").write_text("raise RuntimeError('disabled')")
    install_handler(installed, "procedural")
    config = write_config(tmp_path / "config", procedural={"enabled": True})
    monkeypatch.setenv("COPILOT_MEMPALACE_HOOKS_DISABLE", "save, reflex")
    assert cli(installed, "--config", config)[0]["hookSpecificOutput"]["additionalContext"] == "[procedural] ok"
    monkeypatch.setenv("COPILOT_MEMPALACE_HOOKS_DISABLE", "reflex,procedural")
    assert cli(installed, "--config", config) == ({}, b"")


def test_config_path_resolution_flag_env_default(installed, tmp_path, monkeypatch):
    install_handler(installed, body="return config['source']")
    write_config(installed / "mempalace-hooks.config.json", reflex={"config": {"source": "home"}})
    env = write_config(tmp_path / "env", reflex={"config": {"source": "env"}})
    flag = write_config(tmp_path / "flag", reflex={"config": {"source": "flag"}})
    assert cli(installed)[0]["hookSpecificOutput"]["additionalContext"] == "[reflex] home"
    monkeypatch.setenv("COPILOT_MEMPALACE_HOOKS_CONFIG", str(env))
    assert cli(installed)[0]["hookSpecificOutput"]["additionalContext"] == "[reflex] env"
    assert cli(installed, "--config", flag)[0]["hookSpecificOutput"]["additionalContext"] == "[reflex] flag"


@pytest.mark.parametrize("source", ["default", "flag", "environment"])
def test_missing_config_enables_procedural_not_steering(tmp_path, monkeypatch, source):
    path = tmp_path / "absent"
    if source == "environment":
        monkeypatch.setenv("COPILOT_MEMPALACE_HOOKS_CONFIG", str(path))
    cfg = load_config(path if source == "flag" else None)
    assert cfg.error is None
    assert cfg.handlers["reflex"].enabled and cfg.handlers["save"].enabled
    assert not cfg.handlers["steering"].enabled
    assert cfg.handlers["procedural"].enabled
    assert cfg.handlers["procedural"].config == {"mode": "guidance_drafts"}


def test_unreadable_dispatch_config_never_enables_procedural(tmp_path):
    path = write_config(tmp_path / "unsafe", steering={"enabled": True})
    path.chmod(0o644)
    cfg = load_config(path)
    assert cfg.error and cfg.handlers["reflex"].enabled and cfg.handlers["save"].enabled
    assert not cfg.handlers["steering"].enabled
    assert not cfg.handlers["procedural"].enabled


@pytest.mark.parametrize(("name", "legacy"), [
    ("reflex", "palace-reflex.json"), ("save", "mempalace-save.json"),
    ("steering", "task-steering.json"), ("procedural", "procedural-context.json"),
])
def test_legacy_registration_files_warn_once_and_do_not_double_fire(
        installed, tmp_path, monkeypatch, name, legacy):
    monkeypatch.setenv("COPILOT_HOOK_DIR", str(installed))
    (installed / legacy).write_text("{}")
    (installed / "fsx.json").write_text("{}")
    path = write_config(tmp_path / "config", **{name: {"enabled": True}})
    # Exercise each real event slot, including handlers with no pre-tool registration.
    event, canonical = {"save": ("agentStop", "agent_stop"),
                        "steering": ("userPromptSubmitted", "user_prompt")}.get(
                            name, ("preToolUse", "pre_tool"))
    install_handler(installed, name, event=canonical, body="open(__file__ + '.ran', 'w').close()")
    marker = installed / "handlers" / f"{name}.py.ran"
    _, warning = cli(installed, "--config", path, event=event)
    assert len(warning.splitlines()) == 1 and legacy.encode() in warning
    assert cli(installed, "--config", path, event=event)[1] == b""
    assert not marker.exists()
    (installed / legacy).unlink()
    assert cli(installed, "--config", path, event=event)[1] == b""
    assert marker.exists()


def test_explicit_procedural_config_passes_legacy_path_unchanged(tmp_path):
    path = write_config(tmp_path / "config", procedural={"config": {"path": "/private/legacy"}})
    cfg = load_config(path)
    assert cfg.error is None
    assert cfg.handlers["procedural"].enabled
    assert cfg.handlers["procedural"].config == {"path": "/private/legacy"}


def test_invalid_config_disables_procedural_and_steering_once(installed, tmp_path):
    install_handler(installed)
    install_handler(installed, "procedural")
    path = write_config(tmp_path / "config", steering={"enabled": True},
                        procedural={"enabled": True}, reflex={"enabled": False}, unknown={})
    cfg = load_config(path)
    assert cfg.error and cfg.handlers["save"].enabled
    assert not cfg.handlers["procedural"].enabled and not cfg.handlers["steering"].enabled
    output, warning = cli(installed, "--config", path)
    assert output["hookSpecificOutput"]["additionalContext"] == "[reflex] ok"
    assert len(warning.splitlines()) == 1
    assert cli(installed, "--config", path) == (output, b"")
    entry, = records(tmp_path)
    assert entry["kind"] == "invalid_config"
    assert cli(installed, "--config", path, raw=b'{"sessionId":"other"}')[1] == warning


@pytest.mark.parametrize("entry", [
    {"enable": True}, {"enabled": 1}, {"config": []}, {"budget_ms": {"pre_tool": True}},
    {"budget_ms": {"pre_tool": -1}}, {"budget_ms": {"notAnEvent": 50}},
    {"config": {"path": "/legacy", "mode": "off"}},
])
def test_unknown_handler_key_rejected(tmp_path, entry):
    assert load_config(write_config(tmp_path / "config", procedural=entry)).error


@pytest.mark.parametrize("raw", ['{"version":true}', '{"version":2}', '{"version":1,"typo":{}}',
                                 '{"version":1,"handlers":{},"handlers":{}}', '{'])
def test_invalid_config_envelope_rejected(tmp_path, raw):
    path = write_config(tmp_path / "config")
    path.write_text(raw)
    assert load_config(path).error


def handler(name, run, *, kind="inline", event="post_tool", matcher=None, budget=100):
    return Handler(name, frozenset({event}), matcher, {event: budget}, kind, run)


def test_subprocess_handler_killed_at_budget(tmp_path):
    late = tmp_path / "late"
    started = tmp_path / "started"

    def slow(payload, config, deadline):
        subprocess.Popen([sys.executable, "-c", "import pathlib, sys, time; time.sleep(.4); "
                          "pathlib.Path(sys.argv[1]).touch()", str(late)])
        started.touch()
        time.sleep(10)

    handlers = [handler("procedural", slow, kind="subprocess", budget=200),
                handler("save", lambda *_: "continued")]
    start = time.monotonic()
    output = dispatch("postToolUse", PRE, {"handlers": {"procedural": {"enabled": True}}}, handlers)
    assert started.exists() and time.monotonic() - start < 1
    assert json.loads(output) == {"additionalContext": "[save] continued"}
    assert records(tmp_path)[0]["kind"] == "timeout"
    time.sleep(.45)
    assert not late.exists()


@pytest.mark.parametrize("exit_at", ["wait_timeout", "cleanup"])
def test_timeout_kills_group_even_if_leader_exits_during_cleanup(tmp_path, monkeypatch, exit_at):
    fork = multiprocessing.get_context("fork")
    release = fork.Event()
    late = tmp_path / "late"

    def slow(*args):
        subprocess.Popen([sys.executable, "-c", "import pathlib, sys, time; time.sleep(.6); "
                          "pathlib.Path(sys.argv[1]).touch()", str(late)])
        release.wait(3)

    # Force leader exit either before a possible liveness poll or just before SIGKILL.
    wait, killpg = connection.wait, os.killpg
    timed_out = []
    exited = []

    def finish_leader():
        release.set()
        exited.extend(wait(timed_out, timeout=1))

    def wait_for_leader(objects, timeout=None):
        ready = wait(objects, timeout)
        if not ready:
            timed_out.extend(objects)
            if exit_at == "wait_timeout":
                finish_leader()
        return ready

    def kill_group(pid, sig):
        if exit_at == "cleanup":
            finish_leader()
        killpg(pid, sig)

    monkeypatch.setattr(connection, "wait", wait_for_leader)
    monkeypatch.setattr(os, "killpg", kill_group)
    handlers = [handler("save", slow, kind="subprocess", event="agent_stop", budget=200)]
    assert json.loads(dispatch("agentStop", PRE, {}, handlers)) == {}
    assert exited and exited == timed_out
    time.sleep(.65)
    assert not late.exists()
    assert records(tmp_path)[0]["kind"] == "timeout"


@pytest.mark.parametrize("stage", ["input", "config", "parse", "headroom"])
def test_cli_charges_setup_and_reserves_time_to_reply(stage, tmp_path, monkeypatch):
    from _hooklib import state
    from _hooklib.payload import Payload

    now = 0
    monkeypatch.setattr(time, "monotonic_ns", lambda: now)

    def delayed(phase, operation):
        def call(*args):
            nonlocal now
            if phase == stage:
                now += 3_800_000_000
            return operation(*args)
        return call

    budget = 3950 if stage == "headroom" else 300
    path = write_config(tmp_path / "config", reflex={"budget_ms": {"preToolUse": budget}})
    monkeypatch.setattr(sys, "argv", ["dispatch", "--event", "preToolUse", "--config", str(path)])
    stdin = SimpleNamespace(read=delayed("input", lambda limit: PRE))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin))
    monkeypatch.setattr(state, "read_private", delayed("config", state.read_private))
    monkeypatch.setattr(Payload, "parse", staticmethod(delayed("parse", Payload.parse)))
    reflex = handler("reflex", lambda *_: "too late", event="pre_tool")
    monkeypatch.setitem(sys.modules, "handlers.reflex", SimpleNamespace(HANDLER=reflex))
    assert json.loads(main()) == {}
    assert records(tmp_path)[0]["kind"] == "skipped_budget"


def test_default_prompt_budgets_still_fit_with_cleanup_reserve(monkeypatch):
    now = 0
    monkeypatch.setattr(time, "monotonic_ns", lambda: now)

    def steer(*args):
        nonlocal now
        now += 2_800_000_000
        return "first"

    handlers = [handler("steering", steer, event="user_prompt", budget=2800),
                handler("procedural", lambda *_: "second", event="user_prompt", budget=1000)]
    config = {"handlers": {"steering": {"enabled": True}, "procedural": {"enabled": True}}}
    assert json.loads(dispatch("userPromptSubmitted", PRE, config, handlers)) == {
        "additionalContext": "[steering] first\n[procedural] second",
    }


def test_budget_exhaustion_skips_and_records_diagnostic(tmp_path):
    config = {"handlers": {"reflex": {"budget_ms": {"preToolUse": 4001}}}}
    handlers = [handler("reflex", lambda *_: "unexpected", event="pre_tool")]
    assert json.loads(dispatch("preToolUse", PRE, config, handlers)) == {}
    entry, = records(tmp_path)
    assert (entry["handler"], entry["kind"]) == ("reflex", "skipped_budget")


def test_explicit_budget_wins_even_if_equal_to_registry_default():
    config = {"handlers": {"reflex": {"budget_ms": {"preToolUse": 300}}}}
    handlers = [handler("reflex", lambda *_: "ran", event="pre_tool", budget=5000)]
    output = json.loads(dispatch("preToolUse", PRE, config, handlers))
    assert output["hookSpecificOutput"]["additionalContext"] == "[reflex] ran"


def test_diagnostics_written_under_state_root(tmp_path):
    def fail(*args):
        raise KeyboardInterrupt

    handlers = [handler("reflex", fail), handler("save", lambda *_: "next")]
    assert json.loads(dispatch("post_tool", PRE, {}, handlers)) == {"additionalContext": "[save] next"}
    assert records(tmp_path)[0]["kind"] == "error"


def test_merge_order_tags_and_8192_cap():
    content = "é" * 4091 + "a"
    handlers = [handler("save", lambda *_: "small"),
                handler("procedural", lambda *_: "too large"),
                handler("reflex", lambda *_: content)]
    config = {"handlers": {"procedural": {"enabled": True}}}
    assert json.loads(dispatch("post_tool", PRE, config, handlers)) == {
        "additionalContext": "[reflex] " + content,
    }
    handlers[2] = handler("reflex", lambda *_: "one")
    assert json.loads(dispatch("post_tool", PRE, config, handlers)) == {
        "additionalContext": "[reflex] one\n[procedural] too large\n[save] small",
    }


def test_dropping_large_block_does_not_skip_later_side_effects(tmp_path):
    def save(*args):
        (tmp_path / "saved").touch()
        return "small"

    handlers = [handler("reflex", lambda *_: "ré" * 4000, kind="subprocess"),
                handler("save", save)]
    assert json.loads(dispatch("post_tool", PRE, {}, handlers)) == {}
    assert (tmp_path / "saved").exists()


def test_routing_matches_whole_tool_and_passes_configured_deadline():
    def context(payload, config, deadline):
        assert 0 < deadline.remaining_ms() <= 50
        return payload.event + config["suffix"]

    config = {"handlers": {"procedural": {"config": {"suffix": "!"}, "budget_ms": {"post_tool": 50}}}}
    handlers = [handler("procedural", context, matcher=re.compile("bash"))]
    assert json.loads(dispatch("PostToolUse", b'{"tool_name":"bash"}', config, handlers)) == {
        "additionalContext": "[procedural] post_tool!",
    }
    assert json.loads(dispatch("post_tool", b'{"toolName":"bashX"}', config, handlers)) == {}
    assert json.loads(dispatch("pre_tool", PRE, config, handlers)) == {}


@pytest.mark.parametrize("event", ["sessionStart", "postToolUseFailure", "agentStop",
                                    "preCompact", "sessionEnd", "userPromptSubmitted"])
def test_only_context_events_emit_output(event):
    from _hooklib.payload import normalize_event

    seen = []

    def run(payload, *_):
        seen.append(payload.prompt)
        return "note"

    handlers = [handler("reflex", run, event=normalize_event(event))]
    result = dispatch(event, b'{"prompt":"hello"}', {}, handlers)
    assert seen == ["hello"]
    expected = {"additionalContext": "[reflex] note"} if event == "userPromptSubmitted" else {}
    assert json.loads(result) == expected


def test_registration_covers_eight_events_with_timeoutSec():
    data = json.loads((HOOKS / "mempalace-hooks.json").read_text())
    table = {
        "sessionStart": (4, "session_start", {"procedural": 3000}),
        "userPromptSubmitted": (4, "user_prompt", {"steering": 2800, "procedural": 1000}),
        "preToolUse": (4, "pre_tool", {"reflex": 300, "procedural": 2500}),
        "postToolUse": (10, "post_tool", {"steering": 2800, "procedural": 5000}),
        "postToolUseFailure": (6, "post_tool_failure", {"steering": 2800, "procedural": 2000}),
        "preCompact": (35, "pre_compact", {"procedural": 5000, "save": 25000}),
        "agentStop": (35, "agent_stop", {"procedural": 5000, "save": 25000}),
        "sessionEnd": (30, "session_end", {"save": 25000}),
    }
    cfg = load_config(None)
    assert data["version"] == 1 and data["hooks"].keys() == table.keys()
    for event, (timeout, canonical, budgets) in table.items():
        entry, = data["hooks"][event]
        assert entry["type"] == "command" and entry["timeoutSec"] == timeout
        assert entry["command"] == f'python3 "$COPILOT_HOOK_DIR/dispatch.py" --event {event}'
        assert {name: handler.budget_ms[canonical] for name, handler in cfg.handlers.items()
                if canonical in handler.budget_ms} == budgets
