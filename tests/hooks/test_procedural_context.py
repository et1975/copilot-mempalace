"""Isolated adapter contracts; these fixtures do not prove native host delivery."""
from __future__ import annotations

import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import patch
import uuid

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "hooks" / "procedural_context.py"
DISPATCH = SCRIPT.with_name("dispatch.py")
EVENTS = {
    "start": "sessionStart", "prompt": "userPromptSubmitted", "before-tool": "preToolUse",
    "after-tool": "postToolUse", "failure": "postToolUseFailure", "compact": "preCompact",
    "stop": "agentStop",
}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n"


def packet():
    return {
        "policy_version": "procedural-v2", "as_of": "2026-09-26T20:00:00Z",
        "repository": "owner/repo", "status": "ok", "item_count": 1,
        "omitted_count": 0, "low_confidence_omitted_count": 0, "rules": [{
            "rule_id": "proc:" + "a" * 64, "rule_type": "rule", "statement": "Keep original evidence.",
            "applies_when": "Changing memory adapters", "exceptions": ["Not generated lineage"],
            "maturity": "established", "effective_score": 1.0, "relevance": 0.8,
            "confidence": {"band": "low", "reasons": ["never reviewed"]},
            "latest_validation": "2026-09-26T20:00:00Z",
            "evidence": [{"source_kind": "session_turn", "source_id": "original-one"}],
            "delivery": "guidance",
        }], "anti_patterns": [], "trials": [],
    }


class AdapterTests(unittest.TestCase):
    dispatched = False
    session = "session-one"

    def setUp(self):
        # Fail closed rather than allowing tempfile's fallback to the user's HOME or /tmp.
        base = os.environ.get("DREAMING_TEST_TMPDIR")
        if not base or not Path(base).is_absolute():
            self.fail("Set DREAMING_TEST_TMPDIR to an external session files directory")
        self.root = Path(base) / str(uuid.uuid4())
        self.root.mkdir(mode=0o700, parents=True)
        self.addCleanup(shutil.rmtree, self.root)
        self.repo = self.root / "repo"
        self.repo.mkdir(mode=0o700)
        (self.repo / ".git").mkdir(mode=0o700)
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.palace = self.root / "palace"
        self.palace.mkdir(mode=0o700)
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.backend = self.root / "procedure.py"
        self.result = self.root / "backend-result.json"
        self.result.write_text(encode(packet()), encoding="utf-8")
        self.calls = self.root / "calls.jsonl"
        # The child double records the read/draft seam without an actual hub.
        self.backend.write_text(
            "import json, pathlib, sys\n"
            "base = pathlib.Path(__file__).parent\n"
            "args = sys.argv[1:]\n"
            "assert args[0] in ('precheck', 'guidance', 'draft'), args\n"
            "with (base/'calls.jsonl').open('a') as f: f.write(json.dumps(args)+'\\n')\n"
            "if args[0] == 'precheck':\n"
            "    import os, time\n"
            "    time.sleep(float(os.getenv('DELAY', '0')))\n"
            "    print(json.dumps({'health':os.getenv('HEALTH', 'ok'),\n"
            "                      'wing':args[args.index('--wing')+1] if '--wing' in args else 'demo',\n"
            "                      'wing_status':os.getenv('WING_STATUS', 'explicit'),\n"
            "                      'palace':args[args.index('--palace')+1] if '--palace' in args\n"
            "                               else os.environ['MEMPALACE_PALACE_PATH'],\n"
            "                      'has_rules':not os.getenv('COLD')}))\n"
            "elif args[0] == 'guidance':\n"
            "    sys.stdout.write((base/'backend-result.json').read_text())\n"
            "else:\n"
            "    assert '--file-in-palace' in args and '--out' not in args\n"
            "    print(json.dumps({'status':'filed','drawer_id':'drawer_demo'}))\n", encoding="utf-8")
        self.backend.chmod(0o600)
        core = SCRIPT.parent.parent / "skills" / "dreaming" / "scripts"
        for name in ("dream_metadata", "dream_procedural", "dream_procedural_guidance"):
            shutil.copyfile(core / f"{name}.py", self.backend.parent / f"{name}.py")
        self.config = self.root / "config.json"
        self.settings = {
            "schema_version": 1, "mode": "guidance_drafts", "python": sys.executable,
            "procedure_script": str(self.backend), "state_root": str(self.state),
            "repositories": [{"root": str(self.repo), "repository": "owner/repo",
                              "palace": str(self.palace), "wing": "wing_demo"}],
        }
        self.write_config()
        self.env = {
            "HOME": str(self.home), "USERPROFILE": str(self.home), "XDG_CONFIG_HOME": str(self.home),
            "XDG_CACHE_HOME": str(self.home), "COPILOT_HOME": str(self.home),
            "TMPDIR": str(self.root), "PATH": os.defpath, "PYTHONDONTWRITEBYTECODE": "1",
        }
        # setup-python uses this to load its libpython instead of the system copy.
        if "LD_LIBRARY_PATH" in os.environ:
            self.env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]

    def write_config(self):
        self.config.write_text(encode(self.settings), encoding="utf-8")
        self.config.chmod(0o600)

    def event(self, mode, *, dialect="camel", **overrides):
        payload = {"sessionId": self.session, "cwd": str(self.repo), "timestamp": 1790443200000}
        if mode == "prompt":
            payload["prompt"] = "Implement evidence adapter"
        if mode in ("before-tool", "after-tool"):
            payload.update(toolName="mempalace-mempalace_search", toolArgs={"query": "adapters"})
        if mode == "after-tool":
            payload["toolResult"] = {
                "resultType": "success",
                "textResultForLlm": encode({
                    "query": "adapters", "filters": {"wing": None, "room": None},
                    "total_before_filter": 0, "results": [],
                }),
            }
        payload.update(overrides)
        if dialect == "snake":
            rename = {"sessionId": "session_id", "toolName": "tool_name",
                      "toolArgs": "tool_input", "toolResult": "tool_result"}
            payload = {rename.get(k, k): v for k, v in payload.items()}
            if "tool_result" in payload:
                value = payload["tool_result"]
                payload["tool_result"] = {"result_type": value["resultType"],
                                          "text_result_for_llm": value["textResultForLlm"]}
            payload["hook_event_name"] = {
                "prompt": "UserPromptSubmit", "before-tool": "PreToolUse",
                "after-tool": "PostToolUse", "start": "SessionStart",
                "stop": "Stop", "compact": "PreCompact",
            }[mode]
        return payload

    def command(self, mode, config=True):
        command = [sys.executable, str(SCRIPT), "--event", mode]
        if config:
            command += ["--config", str(self.config)]
        return command

    def invoke(self, mode, payload=None, *, config=True, timeout=5):
        result = subprocess.run(self.command(mode, config), input=encode(payload or self.event(mode)),
                                text=True, capture_output=True, cwd=self.repo,
                                env=self.env, timeout=timeout)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 1024)
        if result.stdout:
            parsed = json.loads(result.stdout)
            self.assertNotIn("permissionDecision", result.stdout)
            self.assertNotIn("modifiedResult", parsed)
            self.assertNotIn("decision", parsed)
            if self.dispatched:
                if not parsed:
                    self.assertEqual(parsed, {})
                    result.stdout = ""
                else:
                    self.assertEqual(set(parsed), {"additionalContext"})
                    self.assertTrue(parsed["additionalContext"].startswith("[procedural] "))
        return result

    def recorded_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def pointer(self, result):
        self.assertTrue(result.stdout, result.stderr)
        output = json.loads(result.stdout)
        context = output.get("additionalContext") or output["hookSpecificOutput"]["additionalContext"]
        return Path(context.split("packet: ", 1)[1])

    def deliver(self, *, dialect="camel"):
        self.invoke("prompt", self.event("prompt", dialect=dialect))
        self.invoke("before-tool", self.event("before-tool", dialect=dialect))
        return self.invoke("after-tool", self.event("after-tool", dialect=dialect))

    def test_pointer_shows_band_and_only_budget_omissions(self):
        data = packet()
        data.update(omitted_count=3, low_confidence_omitted_count=2)
        data["rules"][0]["confidence"] = {"band": "medium", "reasons": ["private reason"]}
        self.result.write_text(encode(data))
        result = self.deliver()
        self.assertIn("confidence: medium", result.stdout)
        self.assertIn("2 low-confidence items omitted; run explain --rule-id ID", result.stdout)
        self.assertIn("impact --repository REPO", result.stdout)
        self.assertIn("rules[].rule_id", result.stdout)
        self.assertIn("--palace P --wing W", result.stdout)
        self.assertNotIn("private reason", result.stdout)
        self.assertNotIn(data["rules"][0]["statement"], result.stdout)
        self.assertEqual(json.loads(self.pointer(result).read_text()), data)

    def test_standalone_hook_uses_separately_configured_checkout_for_delivery_and_receipt(self):
        standalone = self.root / "standalone"
        standalone.mkdir()
        hook = standalone / "procedural_context.py"
        shutil.copyfile(SCRIPT, hook)
        if self.dispatched:
            shutil.copyfile(DISPATCH, standalone / DISPATCH.name)
            for package in ("handlers", "_hooklib"):
                shutil.copytree(SCRIPT.parent / package, standalone / package)
        checkout = self.root / "configured-checkout"
        checkout.mkdir()
        for path in (self.backend, self.result, *[
                self.root / f"{name}.py" for name in
                ("dream_metadata", "dream_procedural", "dream_procedural_guidance")]):
            path.rename(checkout / path.name)
        self.backend = checkout / self.backend.name
        self.result = checkout / self.result.name
        self.calls = checkout / self.calls.name
        self.settings["procedure_script"] = str(self.backend)
        self.write_config()
        self.assertFalse((hook.parent.parent / "skills").exists())
        with patch(__name__ + ".SCRIPT", hook):
            result = self.deliver()
            self.assertEqual(json.loads(self.pointer(result).read_text()), packet())
            stopped = self.invoke("stop")
        self.assertIn("review-only draft", stopped.stderr)
        self.assertEqual([args[0] for args in self.recorded_calls()], ["guidance", "draft"])

    def test_configured_validator_absence_or_untrusted_path_never_falls_back_to_hook_checkout(self):
        validator = self.backend.parent / "dream_procedural_guidance.py"
        for defect in ("missing", "symlink", "writable"):
            with self.subTest(defect=defect):
                original = validator.read_bytes()
                if defect == "missing":
                    validator.unlink()
                elif defect == "symlink":
                    validator.unlink()
                    validator.symlink_to(SCRIPT.parent.parent / "skills" / "dreaming" / "scripts"
                                         / "dream_procedural_guidance.py")
                else:
                    validator.chmod(0o666)
                result = self.deliver()
                self.assertEqual(result.stdout, "")
                self.assertIn("unavailable", result.stderr)
                if validator.is_symlink():
                    validator.unlink()
                validator.write_bytes(original)
                validator.chmod(0o600)

    def test_foreign_import_cache_cannot_override_configured_validator_or_dependencies(self):
        from types import ModuleType
        foreign = {}
        for name in ("dream_metadata", "dream_procedural", "dream_procedural_guidance"):
            foreign[name] = ModuleType(name)
            foreign[name].__file__ = str(self.root / "foreign" / f"{name}.py")
        foreign["dream_procedural_guidance"].validate_guidance = lambda *args, **kwargs: packet()
        prior_path = list(sys.path)
        with patch.dict(sys.modules, foreign):
            malformed = dict(packet(), item_count=True)
            if self.dispatched:
                self.result.write_text(encode(malformed))
                self.invoke("prompt")
                self.invoke("before-tool")
                self.assertEqual(self.dispatch_here("after-tool"), {})
                self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance"])
                self.assertEqual(list(self.state.rglob("guidance-*.json")), [])
            else:
                module = self.load_adapter()
                cfg = module.load_config(str(self.config), str(self.repo))
                for mode in ("prompt", "before-tool"):
                    module.handle(cfg, module.normalize(mode, self.event(mode)))
                with self.assertRaisesRegex(module.Unavailable, "count"):
                    module.handle(cfg, module.normalize("after-tool", self.event("after-tool")),
                                  lambda *args: encode(malformed).encode())
            for name, cached in foreign.items():
                self.assertIs(sys.modules[name], cached)
            self.assertEqual(sys.path, prior_path)

    def test_missing_or_off_config_has_no_state_or_child_side_effects(self):
        self.invoke("prompt", config=False)
        self.settings["mode"] = "off"
        self.write_config()
        self.deliver()
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(self.recorded_calls(), [])

    def test_pointer_offers_reading_not_acknowledgment_or_current_use_permission(self):
        for dialect in ("camel", "snake"):
            with self.subTest(dialect=dialect):
                result = self.deliver(dialect=dialect)
                output = json.loads(result.stdout)
                text = (output.get("additionalContext")
                        or output["hookSpecificOutput"]["additionalContext"])
                self.assertIn("offered; not read, intended, applied or helpful", text)
                self.assertIn("Read fully; use task-guidance/use-check before advised action", text)
                self.assertIn("confidence: low", text)
                self.assertNotIn("items omitted", text)
                self.assertEqual(json.loads(self.pointer(result).read_text()), packet())
        self.assertEqual([args[0] for args in self.recorded_calls()],
                         ["guidance", "guidance"])

    def test_invalid_config_is_visible_but_never_denies_before_tool(self):
        self.config.write_text("{bad")
        result = self.invoke("before-tool")
        self.assertIn("unavailable", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.state.iterdir()), [])

    def test_exact_root_required_no_cwd_or_remote_inference(self):
        child = self.repo / "child"
        child.mkdir()
        result = self.invoke("prompt", self.event("prompt", cwd=str(child)))
        self.assertIn("scope", result.stderr)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_core_wing_spellings_are_preserved_in_state_and_both_commands(self):
        for wing in ("copilot-mempalace", "Team_ALPHA-2", "wing_demo"):
            with self.subTest(wing=wing):
                self.session = str(uuid.uuid4())
                self.settings["repositories"][0]["wing"] = wing
                self.write_config()
                result = self.deliver()
                state_path = self.pointer(result).parent / "state.json"
                self.assertEqual(json.loads(state_path.read_text())["identity"]["wing"], wing)
                self.assertEqual(self.recorded_calls()[-1][4], wing)
                self.invoke("stop")
                self.assertEqual(self.recorded_calls()[-1][0], "draft")
                self.assertEqual(self.recorded_calls()[-1][4], wing)

    def test_core_repository_names_are_canonical_in_state_commands_and_receipts(self):
        for configured, expected in (
            ("Owner/Repo", "owner/repo"),
            ("  Owner/Repo  ", "owner/repo"),
            ("owner/.github", "owner/.github"),
            ("Kowner/Repo", "kowner/repo"),
        ):
            with self.subTest(repository=configured):
                self.session = str(uuid.uuid4())
                self.settings["repositories"][0]["repository"] = configured
                self.write_config()
                value = packet()
                value["repository"] = expected
                self.result.write_text(encode(value))
                result = self.deliver()
                state_path = self.pointer(result).parent / "state.json"
                state = json.loads(state_path.read_text())
                self.assertEqual(state["identity"]["repository"], expected)
                self.assertEqual(state["receipt"]["repository"], expected)
                self.assertEqual(self.recorded_calls()[-1][6], expected)
                self.invoke("stop")
                draft_args = self.recorded_calls()[-1]
                self.assertEqual(draft_args[0], "draft")
                self.assertEqual(draft_args[6], expected)
                receipt = json.loads(Path(draft_args[draft_args.index("--input") + 1]).read_text())
                self.assertEqual(receipt["repository"], expected)

    def test_repository_case_only_config_change_keeps_same_pairing_identity(self):
        self.settings["repositories"][0]["repository"] = "Owner/Repo"
        self.write_config()
        self.invoke("prompt")
        self.invoke("before-tool")
        self.settings["repositories"][0]["repository"] = "owner/repo"
        self.write_config()
        result = self.invoke("after-tool")
        self.assertEqual(json.loads(self.pointer(result).read_text())["repository"], "owner/repo")
        self.assertEqual(len(list(self.state.iterdir())), 1)

    def test_canonical_repository_still_rejects_different_backend_scope(self):
        self.settings["repositories"][0]["repository"] = "Owner/Repo"
        self.write_config()
        value = packet()
        value["repository"] = "other/repo"
        self.result.write_text(encode(value))
        self.assertIn("repository scope mismatch", self.deliver().stderr)
        self.assertEqual(list(self.state.rglob("guidance-*.json")), [])

    def test_invalid_core_wing_values_never_create_state_or_invoke_backend(self):
        for wing in ("", " ", "wing/name", "../escape", "wing.name", "two words", "répo", None, 12):
            with self.subTest(wing=wing):
                self.settings["repositories"][0]["wing"] = wing
                self.write_config()
                result = self.invoke("before-tool")
                self.assertIn("unavailable", result.stderr)
                self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(self.recorded_calls(), [])

    def test_invalid_core_repository_values_never_create_state_or_invoke_backend(self):
        for repository in ("", " ", "owner", "/repo", "owner/", "owner//repo", "owner/repo/extra",
                           "two words/repo", "owner/repo?", "owner/répo", None, 12):
            with self.subTest(repository=repository):
                self.settings["repositories"][0]["repository"] = repository
                self.write_config()
                result = self.invoke("before-tool")
                self.assertIn("unavailable", result.stderr)
                self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(self.recorded_calls(), [])

    def test_successful_search_delivers_complete_private_packet_once(self):
        result = self.deliver()
        path = self.pointer(result)
        self.assertTrue(path.is_relative_to(self.state))
        self.assertEqual(path.read_bytes(), self.result.read_bytes())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("Keep original evidence", result.stdout)
        self.assertEqual(self.recorded_calls(), [[
            "guidance", "--palace", str(self.palace), "--wing", "wing_demo",
            "--repository", "owner/repo", "--task", "Implement evidence adapter",
            "--max-items", "5", "--max-chars", "6000", "--max-bytes", "8192",
        ]])
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.assertEqual(len(self.recorded_calls()), 1)

    def test_documented_snake_dialect_preserves_wrapper(self):
        result = self.deliver(dialect="snake")
        if self.dispatched:
            self.assertIn("additionalContext", json.loads(result.stdout))
        else:
            self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertEqual(json.loads(self.pointer(result).read_text()), packet())

    def test_transport_success_does_not_make_semantic_errors_successful(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        payload = self.event("after-tool")
        payload["toolResult"]["textResultForLlm"] = encode({"error": "source unavailable", "results": []})
        result = self.invoke("after-tool", payload)
        self.assertIn("unavailable", result.stderr)
        self.assertEqual(self.recorded_calls(), [])

    def test_old_generation_completion_cannot_borrow_new_prompt(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        self.invoke("prompt", self.event("prompt", prompt="New task"))
        self.invoke("after-tool")
        self.assertEqual(self.recorded_calls(), [])
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.assertEqual(self.recorded_calls()[0][8], "New task")

    def test_identical_overlaps_stay_ambiguous_across_prompt_until_drained(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        self.invoke("prompt")
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.invoke("after-tool")
        self.assertEqual(self.recorded_calls(), [])
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.assertEqual(len(self.recorded_calls()), 1)

    def test_dispatch_latches_abstention_even_after_next_prompt_and_resume(self):
        for name in ("task", "Agent", "run_factory"):
            with self.subTest(name=name):
                sid = "dispatch-" + name
                self.invoke("prompt", self.event("prompt", sessionId=sid))
                shared = self.invoke("before-tool", self.event("before-tool", sessionId=sid, toolName=name))
                self.invoke("start", self.event("start", sessionId=sid, source="resume"))
                self.invoke("prompt", self.event("prompt", sessionId=sid))
                self.invoke("before-tool", self.event("before-tool", sessionId=sid))
                result = self.invoke("after-tool", self.event("after-tool", sessionId=sid))
                if self.dispatched:
                    self.assertIn("latched off (shared session)", shared.stderr)
                    self.assertEqual(result.stderr, "")
                else:
                    self.assertIn("isolation", result.stderr)
        self.assertEqual(self.recorded_calls(), [])

    def test_start_and_compact_invalidate_task_and_old_completions(self):
        for mode in ("start", "compact"):
            with self.subTest(mode=mode):
                self.invoke("prompt")
                self.invoke("before-tool")
                self.invoke(mode)
                self.invoke("after-tool")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"] if self.dispatched else [])

    def test_rejects_symlink_config_and_public_state(self):
        original = self.root / "actual.json"
        self.config.rename(original)
        self.config.symlink_to(original)
        self.assertIn("unavailable", self.invoke("before-tool").stderr)
        self.config.unlink()
        original.rename(self.config)
        self.state.chmod(0o755)
        self.assertIn("private", self.invoke("prompt").stderr)
        self.assertEqual(self.recorded_calls(), [])

    def test_session_id_is_hashed_not_used_as_a_path(self):
        payload = self.event("prompt", sessionId="../../escape")
        self.invoke("prompt", payload)
        self.assertEqual(len(list(self.state.iterdir())), 1)
        self.assertFalse((self.root / "escape").exists())
        self.assertTrue(all(len(p.name) == 64 for p in self.state.iterdir()))

    def test_invalid_scope_trials_shape_and_unicode_budget_are_withheld_whole(self):
        variants = []
        wrong_scope = packet()
        wrong_scope["repository"] = "other/repo"
        variants.append(encode(wrong_scope))
        trial = packet()
        trial["trials"] = trial["rules"]
        variants.append(encode(trial))
        wrong_count = packet()
        wrong_count["item_count"] = 0
        variants.append(encode(wrong_count))
        huge_bytes = packet()
        huge_bytes["rules"][0]["statement"] = "🦄" * 2000
        self.assertLess(len(encode(huge_bytes)), 6000)
        self.assertGreater(len(encode(huge_bytes).encode("utf-8")), 8192)
        variants.append(encode(huge_bytes))
        huge_chars = packet()
        huge_chars["rules"][0]["statement"] = "a" * 6000
        variants.append(encode(huge_chars))
        variants.extend(["not json\n", encode({"status": "evidence_unavailable"})])
        for raw in variants:
            with self.subTest(raw=raw[:35]):
                self.result.write_text(raw, encoding="utf-8")
                result = self.deliver()
                self.assertIn("unavailable", result.stderr)
                self.assertNotIn("packet:", result.stdout)
        self.assertEqual(list(self.state.rglob("guidance-*.json")), [])

    def test_stop_uses_genuine_receipt_and_only_draft_command(self):
        self.invoke("stop")
        self.assertEqual(self.recorded_calls(), [])
        self.deliver()
        result = self.invoke("stop")
        calls = self.recorded_calls()
        self.assertEqual([c[0] for c in calls], ["guidance", "draft"])
        draft_args = calls[1]
        self.assertEqual(draft_args[:7], [
            "draft", "--palace", str(self.palace), "--wing", "wing_demo", "--repository", "owner/repo",
        ])
        self.assertEqual(draft_args[7], "--input")
        self.assertEqual(draft_args[9:], ["--file-in-palace"])
        self.assertEqual(Path(draft_args[8]).stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.state.rglob("draft-*.json")))
        receipt = json.loads(Path(draft_args[8]).read_text())
        self.assertEqual(receipt["schema_version"], 1)
        self.assertEqual(receipt["session_id"], "session-one")
        self.assertEqual(receipt["task_digest"], hashlib.sha256(b"Implement evidence adapter").hexdigest())
        self.assertEqual(receipt["delivered_rule_ids"], ["proc:" + "a" * 64])
        self.assertEqual(result.stdout, "")
        self.assertIn("draft", result.stderr)
        self.invoke("stop")
        self.assertEqual(len(self.recorded_calls()), 2)

    def load_adapter(self):
        spec = importlib.util.spec_from_file_location("procedural_context", SCRIPT)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def test_injected_runner_has_exact_read_only_argv_and_no_pretool_backend(self):
        if self.dispatched:
            self.invoke("prompt")
            self.invoke("before-tool")
            self.assertEqual(self.recorded_calls(), [])
            self.assertIn("packet:", self.invoke("after-tool").stdout)
            self.assertEqual(self.recorded_calls(), [[
                "guidance", "--palace", str(self.palace), "--wing", "wing_demo",
                "--repository", "owner/repo", "--task", "Implement evidence adapter",
                "--max-items", "5", "--max-chars", "6000", "--max-bytes", "8192",
            ]])
            return
        module = self.load_adapter()
        cfg = module.load_config(str(self.config), str(self.repo))
        calls = []

        def runner(argv, cwd, limit):
            calls.append((argv, cwd, limit))
            return self.result.read_bytes()

        output = io.BytesIO()
        wrapped = io.TextIOWrapper(output, encoding="utf-8")
        with patch.object(sys, "stdout", wrapped):
            module.handle(cfg, module.normalize("prompt", self.event("prompt")), runner)
            module.handle(cfg, module.normalize("before-tool", self.event("before-tool")), runner)
            self.assertEqual(calls, [])
            module.handle(cfg, module.normalize("after-tool", self.event("after-tool")), runner)
            wrapped.flush()
            raw = output.getvalue()
        self.assertIn(b"packet:", raw)
        self.assertEqual(calls, [([
            sys.executable, str(self.backend), "guidance", "--palace", str(self.palace),
            "--wing", "wing_demo", "--repository", "owner/repo",
            "--task", "Implement evidence adapter", "--max-items", "5",
            "--max-chars", "6000", "--max-bytes", "8192",
        ], self.repo, 8192)])

    def test_duplicate_and_unmatched_completions_never_start_guidance(self):
        self.invoke("prompt")
        self.invoke("after-tool")
        self.assertEqual(self.recorded_calls(), [])
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.invoke("after-tool")
        self.assertEqual(len(self.recorded_calls()), 1)

    def test_exact_native_tool_names_only_not_substring_lookalikes(self):
        self.invoke("prompt")
        for name in ("evil_mempalace_search", "bash", "capture-sources"):
            self.invoke("before-tool", self.event("before-tool", toolName=name))
            self.invoke("after-tool", self.event("after-tool", toolName=name))
        self.assertEqual(self.recorded_calls(), [])
        self.invoke("before-tool", self.event("before-tool", toolName="mempalace_search"))
        self.invoke("after-tool", self.event("after-tool", toolName="mempalace_search"))
        self.assertEqual(len(self.recorded_calls()), 1)

    def test_mixed_dialects_and_missing_identity_abstain_visibly(self):
        payloads = [
            self.event("prompt", session_id="different"),
            self.event("prompt", sessionId=""),
            self.event("prompt", tool_name="mempalace_search"),
        ]
        for payload in payloads:
            result = self.invoke("prompt", payload)
            if self.dispatched:
                # Invalid payloads are rejected before dispatch loads any handler.
                self.assertEqual(result.stdout, "")
            else:
                self.assertIn("unavailable", result.stderr)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_shared_identity_and_parallel_dispatch_never_create_parent_receipts(self):
        self.invoke("prompt")
        self.invoke("before-tool", self.event("before-tool", toolName="multi_tool_use.parallel", toolArgs={
            "tool_uses": [{"recipient_name": "functions.task", "parameters": {"prompt": "child"}}],
        }))
        self.invoke("prompt")
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.invoke("stop")
        self.assertEqual(self.recorded_calls(), [])
        shared = self.invoke("prompt", self.event("prompt", sessionId="child", agentId="child-id"))
        self.invoke("before-tool", self.event("before-tool", sessionId="child"))
        result = self.invoke("after-tool", self.event("after-tool", sessionId="child"))
        if self.dispatched:
            self.assertIn("latched off (shared session)", shared.stderr)
            self.assertEqual(result.stderr, "")
        else:
            self.assertIn("isolation", result.stderr)

    def test_new_prompt_does_not_draft_previous_receipt_but_compact_can_draft_current(self):
        self.deliver()
        self.invoke("prompt", self.event("prompt", prompt="Other task"))
        self.invoke("stop")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance"])
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.invoke("compact")
        self.invoke("stop")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance", "guidance", "draft"])

    def test_failed_filing_after_compact_keeps_receipt_and_next_guidance(self):
        directory = self.pointer(self.deliver()).parent
        backend = self.backend.read_text()
        self.backend.write_text("raise SystemExit(1)\n")
        result = self.invoke("compact")
        self.assertIn("unavailable", result.stderr)
        self.assertNotIn("review-only draft:", result.stderr)
        receipt, = directory.glob("receipt-*.json")
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(receipt.read_text())["delivered_rule_ids"], ["proc:" + "a" * 64])
        self.assertIsNone(json.loads((directory / "state.json").read_text())["task"])
        self.assertFalse((directory / "uncertain").exists())
        self.backend.write_text(backend)
        self.assertEqual(json.loads(self.pointer(self.deliver()).read_text()), packet())

    def test_palace_draft_passes_neither_original_store_nor_host_transcript(self):
        source = self.root / "original.db"
        source.touch(mode=0o600)
        self.settings["repositories"][0]["session_store"] = str(source)
        self.write_config()
        self.deliver()
        self.invoke("stop", self.event("stop", transcriptPath="/not-trusted/history.jsonl"))
        args = self.recorded_calls()[1]
        self.assertNotIn("--session-store", args)
        self.assertNotIn(str(source), args)
        self.assertNotIn("/not-trusted/history.jsonl", args)

    def test_session_store_disappearance_preserves_pairing_guidance_and_draft_path(self):
        host = self.root / "host"
        host.mkdir(mode=0o700)
        source = host / "sessions.db"
        source.touch(mode=0o600)
        self.settings["repositories"][0]["session_store"] = str(source)
        self.write_config()
        directory = self.pointer(self.deliver()).parent
        self.invoke("stop")
        self.invoke("prompt")
        self.invoke("before-tool")
        source.unlink()
        self.assertEqual(self.pointer(self.invoke("after-tool")).parent, directory)
        self.invoke("stop")
        self.invoke("prompt")
        self.invoke("before-tool")
        host.rmdir()
        self.assertEqual(self.pointer(self.invoke("after-tool")).parent, directory)
        self.invoke("compact")
        self.invoke("start")
        host.mkdir(mode=0o700)
        source.touch(mode=0o600)
        self.assertEqual(self.pointer(self.deliver()).parent, directory)
        self.invoke("stop")
        state = json.loads((directory / "state.json").read_text())
        self.assertEqual(state["identity"]["session_store"], str(source))
        self.assertEqual(list(self.state.iterdir()), [directory])
        calls = self.recorded_calls()
        if self.dispatched:
            self.assertEqual(calls.pop(6)[0], "precheck")
        self.assertEqual([c[0] for c in calls], ["guidance", "draft"] * 4)
        for args in calls[1::2]:
            self.assertIn("--file-in-palace", args)
            self.assertNotIn("--session-store", args)

    def test_session_store_lexical_errors_rejected_without_state_or_child(self):
        for source in ("relative.db", str(self.root / "a") + "/../sessions.db",
                       str(self.root) + "/./sessions.db", str(self.root) + "//sessions.db",
                       str(self.root / "sessions.db") + "/", str(self.root) + "/bad\0.db"):
            with self.subTest(source=source):
                self.settings["repositories"][0]["session_store"] = source
                self.write_config()
                self.assertIn("unavailable", self.invoke("prompt").stderr)
        self.assertEqual(list(self.state.iterdir()), [])
        self.assertEqual(self.recorded_calls(), [])

    def test_session_store_draft_access_still_rejects_unsafe_existing_paths(self):
        host = self.root / "host"
        host.mkdir(mode=0o700)
        source = host / "sessions.db"
        source.touch(mode=0o600)
        self.settings["repositories"][0]["session_store"] = str(source)
        self.write_config()
        for damage in ("public", "writable", "symlink", "dangling", "hardlink",
                       "directory", "fifo", "ancestor_symlink", "ancestor_writable"):
            with self.subTest(damage=damage):
                self.deliver()
                if damage in ("public", "writable"):
                    source.chmod(0o644 if damage == "public" else 0o622)
                elif damage == "hardlink":
                    os.link(source, self.root / "alias")
                elif damage == "directory":
                    source.unlink()
                    source.mkdir(mode=0o700)
                elif damage == "fifo":
                    source.unlink()
                    os.mkfifo(source, 0o600)
                elif damage in ("symlink", "dangling"):
                    source.unlink()
                    source.symlink_to(self.result if damage == "symlink" else self.root / "missing")
                elif damage == "ancestor_symlink":
                    host.rename(self.root / "moved-host")
                    host.symlink_to(self.root / "moved-host", target_is_directory=True)
                else:
                    host.chmod(0o722)
                before = len(self.recorded_calls())
                result = self.invoke("stop")
                self.assertIn("unavailable", result.stderr)
                self.assertEqual(len(self.recorded_calls()), before)
                self.assertEqual(list(self.state.rglob("draft-*.json")), [])
                if damage == "ancestor_symlink":
                    host.unlink()
                    (self.root / "moved-host").rename(host)
                elif damage == "hardlink":
                    (self.root / "alias").unlink()
                elif damage == "directory":
                    source.rmdir()
                    source.touch(mode=0o600)
                elif damage in ("symlink", "dangling", "fifo"):
                    source.unlink()
                    source.touch(mode=0o600)
                source.chmod(0o600)
                host.chmod(0o700)

    def test_private_packet_state_lock_symlinks_and_world_readable_config_are_rejected(self):
        self.config.chmod(0o644)
        self.assertIn("private", self.invoke("before-tool").stderr)
        self.config.chmod(0o600)
        victim = self.root / "victim"
        victim.write_text("untouched")
        for name in ("state.json", "lock"):
            # Each missed pre-hook permanently invalidates its session.
            self.session = str(uuid.uuid4())
            previous = set(self.state.iterdir())
            self.invoke("prompt")
            directory, = set(self.state.iterdir()) - previous
            target = directory / name
            saved = target.with_suffix(".original")
            target.rename(saved)
            target.symlink_to(victim)
            self.assertIn("unavailable", self.invoke("before-tool").stderr)
            self.assertEqual(victim.read_text(), "untouched")
            target.unlink()
            saved.rename(target)
            self.assertTrue((directory / "uncertain").exists())
            self.assertEqual(self.deliver().stdout, "")
        self.assertEqual(self.recorded_calls(), [])

    def test_before_tool_lock_contention_is_bounded_and_never_denies(self):
        self.invoke("prompt")
        directory = next(self.state.iterdir())
        with (directory / "lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            start = time.monotonic()
            result = self.invoke("before-tool")
            self.assertLess(time.monotonic() - start, 1.5)
            self.assertIn("lock busy", result.stderr)
        self.assertEqual(self.recorded_calls(), [])

    def test_lost_pretool_stamp_poisoning_is_persistent_not_assigned_to_old_call(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        directory = next(self.state.iterdir())
        with (directory / "lock").open("r+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("lock busy", self.invoke("before-tool").stderr)
        self.invoke("after-tool")
        self.invoke("prompt")
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.assertEqual(self.recorded_calls(), [])

    def test_actual_hook_working_directory_must_match_declared_scope(self):
        result = subprocess.run(
            self.command("prompt"),
            input=encode(self.event("prompt")), text=True, capture_output=True,
            cwd=self.root, env=self.env, timeout=3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("scope", result.stderr)
        self.assertEqual(list(self.state.iterdir()), [])

    def test_corrupt_receipt_cannot_trigger_a_draft(self):
        self.deliver()
        state_path = next(self.state.iterdir()) / "state.json"
        state = json.loads(state_path.read_text())
        state["receipt"]["task_digest"] = "0" * 64
        state_path.write_text(encode(state))
        result = self.invoke("stop")
        self.assertIn("unavailable", result.stderr)
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance"])

    def test_empty_guidance_is_a_complete_healthy_packet_not_error_fallback(self):
        data = packet()
        data.update(status="no_eligible_rules", item_count=0, rules=[])
        self.result.write_text(encode(data))
        result = self.deliver()
        self.assertEqual(json.loads(self.pointer(result).read_text()), data)
        self.assertIn("no_eligible_rules", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertIsNone(json.loads((self.pointer(result).parent / "state.json").read_text())["receipt"])
        self.invoke("stop")
        self.invoke("compact")
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance"])

    def test_transport_failure_drains_old_start_without_publishing(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        event = self.event("after-tool", error="native transport failed")
        event.pop("toolResult")
        self.invoke("after-tool", event)
        self.assertEqual(self.recorded_calls(), [])
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.assertEqual(len(self.recorded_calls()), 1)

    def test_failed_guidance_is_not_retried_in_same_generation(self):
        self.result.write_text('{"status":"evidence_unavailable"}\n')
        self.deliver()
        self.result.write_text(encode(packet()))
        self.invoke("before-tool")
        self.invoke("after-tool")
        self.assertEqual(len(self.recorded_calls()), 1)
        self.assertEqual(list(self.state.rglob("guidance-*.json")), [])
        self.deliver()
        self.assertEqual(len(self.recorded_calls()), 2)

    def block_backend(self):
        original = self.backend.read_text()
        self.backend.write_text(
            "import pathlib, time\n"
            "base = pathlib.Path(__file__).parent\n"
            "(base/'ready').touch()\n"
            "deadline = time.monotonic() + 6\n"
            "while not (base/'release').exists():\n"
            "    if time.monotonic() > deadline: raise RuntimeError('test barrier expired')\n"
            "    time.sleep(.01)\n" + original)

    def start_hook(self, mode="after-tool"):
        proc = subprocess.Popen(
            self.command(mode),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, cwd=self.repo, env=self.env)
        proc.stdin.write(encode(self.event(mode)))
        proc.stdin.close()
        proc.stdin = None
        self.addCleanup(self.finish_child, proc)
        return proc

    def finish_child(self, proc):
        (self.root / "release").touch()
        if proc.poll() is None:
            proc.communicate(timeout=8)

    def wait_ready(self):
        deadline = time.monotonic() + 3
        while not (self.root / "ready").exists():
            self.assertLess(time.monotonic(), deadline, "backend did not start")
            time.sleep(.01)

    def test_child_process_generation_cas_withholds_superseded_packet_without_holding_lock(self):
        self.block_backend()
        self.invoke("prompt")
        self.invoke("before-tool")
        process = self.start_hook()
        self.wait_ready()
        result = self.invoke("prompt", self.event("prompt", prompt="Changed during guidance"))
        self.assertEqual(result.stderr, "")
        self.assertIsNone(process.poll(), "guidance must still be waiting when the prompt commits")
        (self.root / "release").touch()
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout, "{}\n" if self.dispatched else "")
        self.assertIn("generation changed", stderr)
        self.assertEqual(list(self.state.rglob("guidance-*.json")), [])
        self.invoke("stop")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance"])

    def test_child_process_dispatch_cas_prevents_parent_receipt_reuse(self):
        self.block_backend()
        self.invoke("prompt")
        self.invoke("before-tool")
        process = self.start_hook()
        self.wait_ready()
        self.invoke("before-tool", self.event("before-tool", toolName="run_factory"))
        (self.root / "release").touch()
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(stdout, "{}\n" if self.dispatched else "")
        self.assertIn("generation changed", stderr)
        self.invoke("stop")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance"])

    def test_two_actual_hook_processes_cannot_publish_one_completion_twice(self):
        self.block_backend()
        self.invoke("prompt")
        self.invoke("before-tool")
        first = self.start_hook()
        self.wait_ready()
        second = self.start_hook()
        second_stdout, second_stderr = second.communicate(timeout=3)
        self.assertEqual(second.returncode, 0, second_stderr)
        self.assertEqual(second_stdout, "{}\n" if self.dispatched else "")
        (self.root / "release").touch()
        first_stdout, first_stderr = first.communicate(timeout=3)
        self.assertEqual(first.returncode, 0, first_stderr)
        self.assertIn("packet:", first_stdout)
        self.assertEqual(len(self.recorded_calls()), 1)

    def test_child_nonzero_stderr_and_invalid_utf8_fail_visibly_without_packet(self):
        cases = [
            "import sys; sys.exit(7)",
            "import sys; sys.stderr.write('x'*20000)",
            "import sys; sys.stdout.buffer.write(b'\\xff\\n')",
        ]
        for code in cases:
            self.backend.write_text(code + "\n")
            result = self.deliver()
            self.assertIn("unavailable", result.stderr)
            self.assertNotIn("packet:", result.stdout)
        self.assertEqual(list(self.state.rglob("guidance-*.json")), [])

    def test_timeout_kills_only_invocation_tree_including_term_ignoring_descendant(self):
        module = self.load_adapter()
        leaf = self.root / "leaf.py"
        leaf.write_text(
            "import os, pathlib, signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "(pathlib.Path(__file__).parent/'leaf.pid').write_text(str(os.getpid()))\n"
            "time.sleep(60)\n")
        parent = self.root / "parent.py"
        parent.write_text(
            "import pathlib, subprocess, sys, time\n"
            "subprocess.Popen([sys.executable, str(pathlib.Path(__file__).with_name('leaf.py'))])\n"
            "time.sleep(60)\n")
        sentinel = self.root / "sentinel.py"
        sentinel.write_text("import time\ntime.sleep(60)\n")
        other = subprocess.Popen([sys.executable, str(sentinel)], cwd=self.root, env=self.env)
        try:
            with patch.dict(os.environ, self.env, clear=True):
                with self.assertRaisesRegex(module.Unavailable, "timeout"):
                    module.run_child([sys.executable, str(parent)], self.root, 8192, timeout=5)
            self.assertIsNone(other.poll(), "timeout killed an unrelated process")
            pid = int((self.root / "leaf.pid").read_text())
            status = Path(f"/proc/{pid}/stat")
            # Reaping the leader doesn't imply its descendants have been
            # scheduled to process the same group SIGKILL yet.
            until = time.monotonic() + 0.5
            while True:
                try:
                    if status.read_text().split(") ", 1)[1][0] == "Z":
                        break
                except FileNotFoundError:
                    break
                self.assertLess(time.monotonic(), until, "backend descendant still alive")
                time.sleep(0.01)
        finally:
            other.terminate()
            other.wait(timeout=3)

    def test_capacity_overflow_latches_abstention_not_unpaired_new_search(self):
        self.invoke("prompt")
        directory = next(self.state.iterdir())
        state_path = directory / "state.json"
        state = json.loads(state_path.read_text())
        # Seed a valid full ledger, then exercise the real pre/post transition.
        module = self.load_adapter()
        key = module.normalize("before-tool", self.event("before-tool")).key
        state["starts"] = {key: {"count": 1024, "generation": state["generation"], "ambiguous": True}}
        state_path.write_text(encode(state))
        result = self.invoke("before-tool")
        self.assertIn("unavailable", result.stderr)
        self.invoke("prompt")
        state = json.loads(state_path.read_text())
        self.assertTrue(state["disabled"])

    def test_invalid_packet_cannot_smuggle_error_status_with_healthy_rules(self):
        value = packet()
        value["error"] = "evidence unavailable"
        self.result.write_text(encode(value))
        self.assertIn("unavailable", self.deliver().stderr)
        self.assertEqual(list(self.state.rglob("guidance-*.json")), [])

    def test_failed_bookkeeping_commit_never_publishes_packet(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        if self.dispatched:
            from handlers.procedural import adapter as module
        else:
            module = self.load_adapter()
        cfg = module.load_config(str(self.config), str(self.repo))
        original = module.State.write
        commits = 0

        def failing_write(store, name, raw):
            nonlocal commits
            if name == "state.json":
                commits += 1
                if commits == 2:
                    raise OSError("injected final commit failure")
            return original(store, name, raw)

        if self.dispatched:
            with patch.object(module.State, "write", failing_write):
                self.assertEqual(self.dispatch_here("after-tool"), {})
            path, = self.state.rglob("guidance-*.json")
            self.assertIsNone(json.loads((path.parent / "state.json").read_text())["receipt"])
            return

        output = io.BytesIO()
        wrapped = io.TextIOWrapper(output, encoding="utf-8")
        with patch.object(module.State, "write", failing_write), patch.object(sys, "stdout", wrapped):
            with self.assertRaises(OSError):
                module.handle(cfg, module.normalize("after-tool", self.event("after-tool")),
                              lambda argv, cwd, limit: self.result.read_bytes())
            wrapped.flush()
            self.assertEqual(output.getvalue(), b"")

    def test_partial_or_invalid_child_draft_is_not_acknowledged(self):
        self.deliver()
        self.backend.write_text("print('{\"status\":\"filed\"}')\n")
        result = self.invoke("stop")
        self.assertIn("unavailable", result.stderr)
        self.assertNotIn("review-only draft", result.stderr)
        self.assertEqual(list(self.state.rglob("draft-*.json")), [])
        self.assertEqual(list(self.state.rglob(".draft-stage-*")), [])


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, timeout=5,
                   env={"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": os.devnull})


@pytest.fixture
def worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "gitconfig"))
    monkeypatch.delenv("GIT_CONFIG_NOSYSTEM", raising=False)
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    root = tmp_path / "unrelated folder name"
    root.mkdir()
    git(root, "init", "--quiet")
    return root


@pytest.mark.parametrize("url, expected", [
    ("https://github.com/Some-Team/Repo.Name.git", "some-team/repo.name"),
    ("git@github.com:Owner/.github", "owner/.github"),
    ("ssh://git@github.com/Owner/My_Repo.git", "owner/my_repo"),
])
def test_subdir_cwd_resolves_toplevel(worktree, url, expected):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", url)
    git(worktree, "remote", "add", "upstream", "https://github.com/Other/Project")
    git(worktree, "remote", "set-url", "--push", "origin", "git@github.com:Other/Push.git")
    child = worktree / "nested"
    child.mkdir()
    scope = procedural.derive_repository(child)
    assert scope == procedural.RepoScope(worktree.resolve(), expected)


@pytest.fixture
def linked(worktree, tmp_path):
    git(worktree, "-c", "user.name=Example", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "initial")
    linked = tmp_path / "linked"
    git(worktree, "worktree", "add", "--detach", str(linked))
    return linked


def test_linked_worktree_same_repository(worktree, linked):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", "git@github.com:Owner/Repo.git")
    assert procedural.derive_repository(worktree) == procedural.RepoScope(worktree.resolve(), "owner/repo")
    assert procedural.derive_repository(linked) == procedural.RepoScope(linked.resolve(), "owner/repo")


def test_linked_worktree_origin_is_local_but_multiple_origins_abstain(worktree, linked):
    from handlers import procedural

    git(worktree, "config", "extensions.worktreeConfig", "true")
    git(linked, "config", "--worktree", "remote.origin.url", "https://github.com/Owner/Repo.git")
    assert procedural.derive_repository(linked) == procedural.RepoScope(linked.resolve(), "owner/repo")
    assert isinstance(procedural.derive_repository(worktree), procedural.Abstain)
    git(worktree, "config", "--local", "remote.origin.url", "https://github.com/Other/Repo.git")
    assert isinstance(procedural.derive_repository(linked), procedural.Abstain)


def test_no_origin_abstains(worktree):
    from handlers import procedural

    git(worktree, "remote", "add", "upstream", "https://github.com/Other/Project")
    assert isinstance(procedural.derive_repository(worktree), procedural.Abstain)


def test_multiple_fetch_urls_abstain(worktree):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", "https://github.com/Owner/Repo")
    git(worktree, "remote", "set-url", "--add", "origin", "https://github.com/Other/Repo")
    assert isinstance(procedural.derive_repository(worktree), procedural.Abstain)


@pytest.mark.parametrize("source", ["https://example.org/", "https://github.com/Owner/"])
def test_rewritten_origin_abstains(worktree, source):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", source + "Repo")
    git(worktree, "config", "url.https://github.com/Other/.insteadOf", source)
    assert isinstance(procedural.derive_repository(worktree), procedural.Abstain)


@pytest.mark.parametrize("config", [".gitconfig", "gitconfig"])
@pytest.mark.parametrize("setting", [
    '[url "https://github.com/Other/"]\n    insteadOf = https://github.com/Owner/\n',
    '[remote "origin"]\n    url = https://github.com/Other/Repo\n',
])
def test_effective_origin_disagreement_abstains(worktree, tmp_path, config, setting, capfd):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", "https://github.com/Owner/Repo")
    (tmp_path / config).write_text(setting)
    assert isinstance(procedural.derive_repository(worktree), procedural.Abstain)
    assert capfd.readouterr() == ("", "")


def test_global_only_origin_abstains(worktree, tmp_path):
    from handlers import procedural

    (tmp_path / ".gitconfig").write_text('[remote "origin"]\n    url = https://github.com/Other/Repo\n')
    assert isinstance(procedural.derive_repository(worktree), procedural.Abstain)


@pytest.mark.parametrize("url", [
    "https://gitlab.com/Owner/Repo", "https://github.com.example.org/Owner/Repo",
    "https://example.org/github.com/Owner/Repo", "https://github.com/Owner/Repo/extra",
    "https://github.com/Owner/Repo?token=secret", "https://secret@github.com/Owner/Repo",
    "https://github.com/Owner/..", "git@github.com:Owner/.git",
    "https://github.com/Owner/Repo\n", "github.com/Owner/Repo",
])
def test_non_github_remote_abstains(worktree, url, capfd):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", url)
    result = procedural.derive_repository(worktree)
    assert isinstance(result, procedural.Abstain)
    assert "secret" not in result.reason
    assert capfd.readouterr() == ("", "")


def test_non_git_cwd_abstains(tmp_path, worktree, monkeypatch):
    from handlers import procedural

    git(worktree, "remote", "add", "origin", "https://github.com/Other/Repo")
    monkeypatch.setenv("GIT_DIR", str(worktree / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(worktree))
    assert isinstance(procedural.derive_repository(tmp_path), procedural.Abstain)


class DispatchAdapterTests(AdapterTests):
    dispatched = True

    def test_precheck_cached_once_per_session(self):
        self.invoke("start")
        self.invoke("start", self.event("start", source="resume"))
        self.invoke("start", self.event("start", sessionId="second"))
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck", "precheck"])
        check = self.recorded_calls()[0]
        self.assertEqual(check[check.index("--cwd") + 1], str(self.repo))
        self.assertEqual(check[check.index("--repository") + 1], "owner/repo")
        self.assertEqual(json.loads(self.pointer(self.deliver()).read_text()), packet())

    def test_no_rules_skips_guidance_child(self):
        self.env["COLD"] = "true"
        self.invoke("start")
        del self.env["COLD"]
        self.assertEqual(self.deliver().stdout, "")
        self.invoke("compact")
        self.invoke("stop")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])
        self.settings["repositories"][0]["wing"] = "new_wing"
        self.write_config()
        self.invoke("start")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])
        self.session = "new-session"
        self.invoke("start")
        self.assertEqual(json.loads(self.pointer(self.deliver()).read_text()), packet())
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck", "precheck", "guidance"])

    def test_precheck_scope_drift_mid_session_never_pairs_or_reprobes(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        self.settings["repositories"][0]["wing"] = "other"
        self.write_config()
        self.assertEqual(self.deliver().stdout, "")
        self.invoke("start")
        self.settings["repositories"][0]["wing"] = "wing_demo"
        self.write_config()
        self.assertEqual(self.invoke("after-tool").stdout, "")
        self.assertEqual(self.recorded_calls(), [])
        self.assertEqual(len(list(self.state.iterdir())), 1)

    def test_precheck_shared_event_in_another_scope_revokes_inflight_pairing(self):
        self.block_backend()
        self.invoke("prompt")
        self.invoke("before-tool")
        process = self.start_hook()
        self.wait_ready()
        self.settings["repositories"][0]["wing"] = "other"
        self.write_config()
        shared = self.invoke("before-tool", self.event("before-tool", toolName="functions.task"))
        self.assertIn("latched off (shared session)", shared.stderr)
        (self.root / "release").touch()
        stdout, _ = process.communicate(timeout=3)
        self.assertEqual(stdout, "{}\n")
        self.settings["repositories"][0]["wing"] = "wing_demo"
        self.write_config()
        self.assertEqual(self.invoke("start").stderr, "")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance"])
        self.assertFalse(list(self.state.rglob("guidance-*.json")))

    def test_precheck_shared_latch_survives_configured_state_root_change(self):
        first = self.invoke("prompt", self.event("prompt", agentId="child"))
        self.assertIn("latched off (shared session)", first.stderr)
        other = self.root / "other-state"
        other.mkdir(mode=0o700)
        self.settings["state_root"] = str(other)
        self.write_config()
        self.assertEqual(self.invoke("start").stderr, "")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual(self.recorded_calls(), [])
        self.assertEqual(list(other.iterdir()), [])

    def test_precheck_guard_contention_cannot_mispair_an_old_search(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        lock, = self.home.rglob(".procedural-*.json.lock")
        with lock.open("r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("lock busy", self.invoke("before-tool").stderr)
        self.assertEqual(self.invoke("after-tool").stdout, "")
        self.assertEqual(self.recorded_calls(), [])

    def test_precheck_guard_contention_shared_event_revokes_other_wing_search(self):
        self.invoke("prompt")
        self.invoke("before-tool")
        lock, = self.home.rglob(".procedural-*.json.lock")
        self.settings["repositories"][0]["wing"] = "other"
        self.write_config()
        with lock.open("r+") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            shared = self.invoke("before-tool", self.event("before-tool", toolName="functions.task"))
        self.settings["repositories"][0]["wing"] = "wing_demo"
        self.write_config()
        result = self.invoke("after-tool")
        self.assertEqual(result.stdout, "")
        self.assertIn("latched off (shared session)", shared.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual(self.recorded_calls(), [])
        self.assertEqual(len(list(self.state.iterdir())), 1)

    def test_precheck_guard_rejects_an_unrelated_pairing_directory(self):
        self.invoke("prompt")
        path, = self.home.rglob("procedural-*.json")
        guard = json.loads(path.read_text())
        guard["pairing"] = str(self.palace)
        path.write_text(encode(guard))
        self.settings["repositories"][0]["wing"] = "other"
        self.write_config()
        self.invoke("start")
        self.assertEqual(list(self.palace.iterdir()), [])
        self.assertEqual(self.recorded_calls(), [])

    def test_precheck_timeout_latches(self):
        self.env["DELAY"] = "5"
        start = time.monotonic()
        result = self.invoke("start", timeout=4)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 2.45)
        self.assertLess(elapsed, 3.0)
        self.assertIn("precheck_timeout", result.stderr)
        self.env.pop("DELAY")
        self.assertEqual(self.invoke("start").stderr, "")
        self.settings["repositories"][0]["wing"] = "other"
        self.write_config()
        self.assertEqual(self.invoke("start").stderr, "")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])

    def test_precheck_respects_smaller_deadline(self):
        self.write_dispatch_config(self.settings, budget_ms={"session_start": 600})
        self.env["DELAY"] = "2"
        self.assertIn("precheck_timeout", self.invoke("start", timeout=1.5).stderr)
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])

    def test_precheck_unavailable_not_a_healthy_empty_session(self):
        self.env["HEALTH"] = "hub_unavailable"
        self.assertIn("hub_unavailable", self.invoke("start").stderr)
        self.assertEqual(self.invoke("start").stderr, "")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])

    def test_precheck_off_or_fleet_never_starts_child(self):
        self.write_dispatch_config({"mode": "off"})
        self.invoke("start")
        self.assertEqual(list(self.state.iterdir()), [])
        self.write_dispatch_config({"path": str(self.config)})
        first = self.invoke("start", self.event("start", parentAgentId="other"))
        self.assertIn("latched off (shared session)", first.stderr)
        self.assertEqual(self.invoke("start").stderr, "")
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual(self.recorded_calls(), [])

    def test_precheck_concurrent_resume_and_dispatch_cannot_revive_session(self):
        self.block_backend()
        process = self.start_hook("start")
        self.wait_ready()
        self.invoke("start", timeout=1)
        dispatch = self.invoke("before-tool", self.event("before-tool", toolName="task"))
        self.assertIn("latched off (shared session)", dispatch.stderr)
        (self.root / "release").touch()
        self.assertEqual(process.communicate(timeout=3), ("{}\n", ""))
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])

    def test_precheck_rejects_mismatched_wing(self):
        self.backend.write_text(self.backend.read_text().replace("args[args.index('--wing')+1]", "'other'"))
        self.assertIn("latched off", self.invoke("start").stderr)
        self.assertEqual(self.deliver().stdout, "")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["precheck"])

    def test_pointer_shows_band_only_if_encoded_dispatch_output_fits(self):
        # The dispatcher escapes non-ASCII paths; raw UTF-8 size alone is insufficient.
        self.state = self.state / ("界" * 70) / ("界" * 40)
        self.state.mkdir(parents=True, mode=0o700)
        self.settings["state_root"] = str(self.state)
        self.write_config()
        result = self.deliver()
        self.assertIn("pointer exceeds", result.stderr)
        self.assertEqual(result.stdout, "")
        self.invoke("stop")
        self.assertEqual([c[0] for c in self.recorded_calls()], ["guidance"])

    def test_exact_configuration_wins_over_conflicting_origin(self):
        git(self.repo, "init", "--quiet")
        git(self.repo, "remote", "add", "origin", "https://github.com/Other/Repo")
        self.deliver()
        self.assertEqual(self.recorded_calls()[-1][6], "owner/repo")

    def pause_receipt_validation(self, mode):
        directory = self.pointer(self.deliver()).parent
        with (self.root / "dream_procedural_guidance.py").open("a") as source:
            source.write(
                "\nimport pathlib, time\n"
                "base = pathlib.Path(__file__).parent\n"
                "if not (base/'ready').exists():\n"
                "    (base/'ready').touch()\n"
                "    deadline = time.monotonic() + 4\n"
                "    while not (base/'release').exists():\n"
                "        if time.monotonic() >= deadline: raise RuntimeError('barrier expired')\n"
                "        time.sleep(.01)\n")
        process = self.start_hook(mode)
        self.wait_ready()
        return directory / "state.json", process

    def complete_validation(self, process, path):
        self.assertIsNone(process.poll())
        (self.root / "release").touch()
        stdout, stderr = process.communicate(timeout=3)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(json.loads(stdout), {})
        return json.loads(path.read_text())

    def test_shared_dispatch_during_receipt_validation_blocks_draft(self):
        path, process = self.pause_receipt_validation("stop")
        shared = self.invoke("before-tool", self.event("before-tool", toolName="functions.task"))
        state = self.complete_validation(process, path)
        self.assertIn("latched off (shared session)", shared.stderr)
        self.assertTrue(state["disabled"])
        self.assertFalse(state["drafted"])
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance"])

    def test_compact_validation_does_not_invalidate_a_concurrent_new_prompt(self):
        path, process = self.pause_receipt_validation("compact")
        self.invoke("prompt", self.event("prompt", prompt="Newer task"))
        state = self.complete_validation(process, path)
        self.assertEqual(state["task"], "Newer task")
        self.assertIsNone(state["receipt"])
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance"])

    def test_compact_still_invalidates_if_concurrent_stop_claimed_draft(self):
        path, process = self.pause_receipt_validation("compact")
        stopped = self.invoke("stop")
        state = self.complete_validation(process, path)
        self.assertIn("review-only draft", stopped.stderr)
        self.assertIsNone(state["task"])
        self.assertIsNone(state["receipt"])
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance", "draft"])

    def test_changed_receipt_is_not_claimed_after_validation(self):
        path, process = self.pause_receipt_validation("stop")
        state = json.loads(path.read_text())
        state["receipt"]["task_digest"] = "0" * 64
        path.write_text(encode(state))
        state = self.complete_validation(process, path)
        self.assertFalse(state["drafted"])
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance"])

    def test_pairing_uncertainty_during_validation_blocks_compact_draft(self):
        path, process = self.pause_receipt_validation("compact")
        path.with_name("uncertain").touch(mode=0o600)
        state = self.complete_validation(process, path)
        self.assertTrue(state["disabled"])
        self.assertIsNone(state["task"])
        self.assertIsNone(state["receipt"])
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance"])

    def test_handler_rejects_mixed_path_and_inline_config_without_reading_path(self):
        from handlers.procedural import HANDLER, adapter
        from _hooklib.budget import Deadline
        from _hooklib.payload import Payload

        payload = Payload.from_dict(self.event("prompt"), "user_prompt")
        with patch.object(adapter, "read_private", side_effect=AssertionError("opened legacy path")):
            for mode in ("off", "guidance_drafts"):
                with self.subTest(mode=mode):
                    config = {"path": str(self.config), "schema_version": 1, "mode": mode}
                    self.assertIsNone(HANDLER.run(payload, config, Deadline(1000)))
        self.assertEqual(list(self.state.iterdir()), [])

    def dispatch_here(self, mode):
        """Use the real forked dispatcher while inheriting in-process fault injection."""
        from dispatch import dispatch
        cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, self.env, clear=True):
                settings = {"version": 1, "handlers": {
                    "procedural": {"config": {"path": str(self.config)}},
                }}
                return json.loads(dispatch(EVENTS[mode], encode(self.event(mode)).encode(), settings))
        finally:
            os.chdir(cwd)

    def command(self, mode, config=True):
        command = [sys.executable, "-I", str(SCRIPT.with_name(DISPATCH.name)), "--event", EVENTS[mode]]
        if config:
            path = self.root / "hooks.json"
            if not path.exists():
                self.write_dispatch_config({"path": str(self.config)})
            command += ["--config", str(path)]
        return command

    def write_dispatch_config(self, config, **options):
        path = self.root / "hooks.json"
        path.write_text(encode({"version": 1, "handlers": {
            "procedural": {"config": config, **options},
            "save": {"enabled": False}, "reflex": {"enabled": False},
        }}))
        path.chmod(0o600)

    def test_hook_example_exec_argv_drives_full_synthetic_lifecycle(self):
        registration = json.loads(DISPATCH.with_name("mempalace-hooks.json").read_text())
        self.write_dispatch_config({"path": str(self.config)})
        self.env.update(COPILOT_MEMPALACE_HOOKS_CONFIG=str(self.root / "hooks.json"),
                        COPILOT_HOOK_DIR=str(DISPATCH.parent))
        for mode in ("start", "prompt", "before-tool", "after-tool", "stop"):
            entry, = registration["hooks"][EVENTS[mode]]
            result = subprocess.run(["/bin/sh", "-c", entry["command"]], input=encode(self.event(mode)),
                                    text=True, capture_output=True, cwd=self.repo,
                                    env=self.env, timeout=entry["timeoutSec"])
            self.assertEqual(result.returncode, 0, result.stderr)
            if mode == "after-tool":
                self.assertEqual(json.loads(self.pointer(result).read_text()), packet())
            else:
                self.assertEqual(json.loads(result.stdout), {})
        self.assertEqual([call[0] for call in self.recorded_calls()], ["precheck", "guidance", "draft"])

    def test_dispatch_routes_procedural_events(self):
        self.write_dispatch_config(self.settings)
        self.config.unlink()
        self.invoke("start")
        self.invoke("prompt", self.event("prompt", hook_event_name="userPromptSubmitted"))
        self.invoke("before-tool")
        self.assertEqual(json.loads(self.pointer(self.invoke("after-tool")).read_text()), packet())
        self.invoke("compact")
        self.invoke("stop")
        self.assertEqual([call[0] for call in self.recorded_calls()], ["precheck", "guidance", "draft"])

    def test_validator_runs_with_configured_interpreter_not_dispatch(self):
        python = self.root / "configured-python"
        python.symlink_to(sys.executable)
        self.settings["python"] = str(python)
        self.write_config()
        validator = self.root / "dream_procedural_guidance.py"
        with validator.open("a") as source:
            source.write("\nimport sys\nif sys.executable != " + repr(str(python)) +
                         ":\n    raise ValueError('wrong validator runtime')\n")
        self.assertEqual(json.loads(self.pointer(self.deliver()).read_text()), packet())
        self.invoke("stop")
        self.assertEqual([call[0] for call in self.recorded_calls()], ["guidance", "draft"])

    def test_default_config_example_does_not_enable_steering(self):
        from dispatch import load_config
        path = self.root / "hooks.json"
        shutil.copyfile(DISPATCH.with_name("hooks.config.example.json"), path)
        path.chmod(0o600)
        settings = load_config(path)
        self.assertIsNone(settings.error)
        self.assertFalse(settings.handlers["steering"].enabled)
        self.assertTrue(settings.handlers["procedural"].enabled)
        self.assertEqual(settings.handlers["procedural"].config, {"mode": "guidance_drafts"})

    def test_failed_event_drains_start_even_with_success_shaped_payload(self):
        for dialect in ("camel", "snake"):
            with self.subTest(dialect=dialect):
                self.invoke("prompt")
                self.invoke("before-tool")
                payload = self.event("after-tool", dialect=dialect)
                if dialect == "snake":
                    payload["hook_event_name"] = "PostToolUseFailure"
                before = len(self.recorded_calls())
                self.invoke("failure", payload)
                self.assertEqual(len(self.recorded_calls()), before)
                self.invoke("before-tool")
                self.assertEqual(json.loads(self.pointer(self.invoke("after-tool")).read_text()), packet())

    def test_timeout_kills_only_invocation_tree_including_term_ignoring_descendant(self):
        self.write_dispatch_config(self.settings, budget_ms={"post_tool": 600})
        self.backend.write_text(
            "import os, pathlib, signal, time\n"
            "base = pathlib.Path(__file__).parent\n"
            "if not os.fork():\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    (base/'ready').touch()\n"
            "    time.sleep(1)\n"
            "    (base/'escaped').touch()\n"
            "time.sleep(2)\n")
        self.invoke("prompt")
        self.invoke("before-tool")
        other = subprocess.Popen(["sleep", "10"], cwd=self.root, env=self.env)
        try:
            started = time.monotonic()
            result = self.invoke("after-tool", timeout=2)
            self.assertLess(time.monotonic() - started, 1.5)
            self.assertTrue((self.root / "ready").exists())
            self.assertEqual(result.stdout, "")
            time.sleep(1.05)
            self.assertFalse((self.root / "escaped").exists())
            self.assertIsNone(other.poll(), "timeout killed an unrelated process")
        finally:
            other.terminate()
            other.wait(timeout=3)


def test_zero_config_python_resolution_order(tmp_path, monkeypatch):
    from _hooklib import defaults
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MEMPALACE_PYTHON", raising=False)
    fallback = tmp_path / ".local/share/uv/tools/mempalace/bin/python"
    fallback.parent.mkdir(parents=True)
    fallback.touch()
    assert defaults.resolve_python() is None
    fallback.chmod(0o700)
    assert defaults.resolve_python() == fallback
    monkeypatch.setenv("MEMPALACE_PYTHON", sys.executable)
    assert defaults.resolve_python() == Path(sys.executable)


@pytest.fixture
def automatic():
    hook = DispatchAdapterTests()
    hook.setUp()
    try:
        git(hook.repo, "init", "-q")
        git(hook.repo, "remote", "add", "origin", "https://github.com/Owner/Repo.git")
        scripts = hook.home / "skills/dreaming/scripts"
        scripts.mkdir(parents=True)
        hook.backend = hook.backend.rename(scripts / "dream_procedure.py")
        hook.settings["procedure_script"] = str(hook.backend)
        hook.write_config()
        for path in (*hook.root.glob("dream_*.py"), hook.result):
            path.rename(scripts / path.name)
        hook.calls = scripts / "calls.jsonl"
        hook.env.update(MEMPALACE_PYTHON=sys.executable, MEMPALACE_PALACE_PATH=str(hook.palace))
        yield hook
    finally:
        hook.doCleanups()


@pytest.mark.parametrize("reason", [
    "no_mempalace_python", "no_procedure_script", "no_state_root", "no_repo",
    "hub_unavailable", "wing_ambiguous", "precheck_timeout", "shared session",
])
def test_each_latch_emits_one_line_then_silent(automatic, reason):
    hook = automatic
    event = hook.event("start")
    if reason == "no_mempalace_python":
        hook.env.pop("MEMPALACE_PYTHON")
    elif reason == "no_procedure_script":
        hook.backend.unlink()
    elif reason == "no_state_root":
        (hook.home / "session-state").symlink_to(hook.state)
    elif reason == "no_repo":
        git(hook.repo, "remote", "remove", "origin")
    elif reason == "hub_unavailable":
        hook.env["HEALTH"] = "hub_unavailable"
    elif reason == "wing_ambiguous":
        hook.env["WING_STATUS"] = "ambiguous"
    elif reason == "precheck_timeout":
        hook.env["DELAY"] = "5"
    else:
        event["parentAgentId"] = "parent"
    result = hook.invoke("start", event, config=False)
    assert result.stderr.splitlines() == [f"procedural: latched off ({reason})"]
    assert not result.stdout
    calls = hook.recorded_calls()
    assert not hook.invoke("start", config=False).stderr
    assert not hook.invoke("before-tool", config=False).stderr
    assert hook.recorded_calls() == calls
    assert not list(hook.state.iterdir())


def test_missing_legacy_config_never_falls_back_to_discovery(automatic):
    hook = automatic
    hook.write_dispatch_config({"path": str(hook.root / "missing.json")})
    assert "configured file is missing" in hook.invoke("start").stderr
    assert hook.recorded_calls() == []


@pytest.mark.parametrize("defect", ["unwritable_marker", "unreadable_marker", "marker_only"])
def test_no_state_root_latch_without_marker_reports_only_at_start(automatic, defect):
    hook = automatic
    if defect != "marker_only":
        (hook.home / "session-state").symlink_to(hook.state)
    fallback = hook.home / "hooks-state"
    if defect == "unwritable_marker":
        fallback.symlink_to(hook.state)
    else:
        fallback.touch()
    for mode in ("start", "prompt", "before-tool", "after-tool"):
        result = hook.invoke(mode, config=False)
        assert not result.stdout
        assert result.stderr.splitlines() == (["procedural: latched off (no_state_root)"]
                                               if mode == "start" else [])
    assert not list(hook.state.iterdir())
    assert hook.recorded_calls() == []


@pytest.mark.parametrize("change", ["origin", "palace", "shared", "configured"])
def test_zero_config_session_guard_cannot_rebind(automatic, change):
    hook = automatic
    hook.invoke("start", config=False)
    hook.invoke("prompt", config=False)
    hook.invoke("before-tool", config=False)
    if change == "origin":
        git(hook.repo, "remote", "set-url", "origin", "git@github.com:Owner/Other.git")
        hook.invoke("start", config=False)
        git(hook.repo, "remote", "set-url", "origin", "git@github.com:Owner/Repo.git")
    elif change == "palace":
        hook.env["MEMPALACE_PALACE_PATH"] = str(hook.home)
        hook.invoke("start", config=False)
        hook.env["MEMPALACE_PALACE_PATH"] = str(hook.palace)
    elif change == "configured":
        assert not hook.invoke("start").stderr
    else:
        result = hook.invoke("before-tool", hook.event("before-tool", toolName="task"), config=False)
        assert result.stderr.splitlines() == ["procedural: latched off (shared session)"]
    assert not hook.invoke("after-tool", config=False).stdout
    hook.invoke("start", config=False)
    assert [args[0] for args in hook.recorded_calls()] == ["precheck"]


@pytest.mark.parametrize("cold", [True, False])
def test_zero_config_shared_latch_revokes_pairing_even_with_busy_guard(automatic, cold):
    hook = automatic
    if cold:
        hook.env["COLD"] = "1"
    for mode in ("start", "prompt", "before-tool"):
        hook.invoke(mode, config=False)
    lock, = hook.home.rglob(".procedural-*.json.lock")
    with lock.open("r+") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        shared = hook.invoke("before-tool", hook.event("before-tool", toolName="task"), config=False)
    assert shared.stderr.splitlines() == ["procedural: latched off (shared session)"]
    assert not hook.invoke("after-tool", config=False).stdout
    assert not hook.invoke("start", config=False).stderr
    assert [args[0] for args in hook.recorded_calls()] == ["precheck"]


def test_zero_config_resume_invalidates_unfinished_search(automatic):
    hook = automatic
    for mode in ("start", "prompt", "before-tool", "start", "after-tool"):
        assert not hook.invoke(mode, config=False).stdout
    assert [args[0] for args in hook.recorded_calls()] == ["precheck"]


def test_discovery_timeout_reserves_cleanup_and_revokes_pending_search(automatic, monkeypatch):
    from handlers import procedural

    for mode in ("start", "prompt", "before-tool"):
        automatic.invoke(mode, config=False)
    for key, value in automatic.env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(automatic.repo)
    timeouts = []

    def stalled_git(*args, timeout):
        timeouts.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(procedural.adapter, "run_child", stalled_git)
    payload = procedural.Payload.parse(encode(automatic.event("prompt")).encode(), "user_prompt")
    assert procedural.run(payload, {}, procedural.Deadline(300)) is None
    assert len(timeouts) == 1 and 0 < timeouts[0] <= .15
    assert not automatic.invoke("after-tool", config=False).stdout
    assert [args[0] for args in automatic.recorded_calls()] == ["precheck"]


def test_cold_start_no_pointer_no_draft(automatic):
    hook = automatic
    hook.env["COPILOT_MEMPALACE_HOOKS_DISABLE"] = "save"
    hook.env["COLD"] = "1"
    hook.invoke("start", config=False)
    del hook.env["COLD"]
    for mode in ("start", "prompt", "before-tool", "after-tool", "compact", "stop"):
        result = hook.invoke(mode, config=False)
        assert not result.stdout and not result.stderr
    assert [args[0] for args in hook.recorded_calls()] == ["precheck"]
    assert not list(hook.home.rglob("receipt-*.json"))


def test_state_root_defaults_to_session_workspace(automatic):
    hook = automatic
    child = hook.repo / "src"
    child.mkdir()
    for mode in ("start", "start", "prompt", "before-tool", "after-tool"):
        result = hook.invoke(mode, hook.event(mode, cwd=str(child)), config=False)
    pointer = hook.pointer(result)
    root = hook.home / "session-state" / hook.session / "files/mempalace-hooks"
    assert pointer.is_relative_to(root)
    assert root.stat().st_mode & 0o777 == 0o700
    assert pointer.stat().st_mode & 0o777 == 0o600
    hook.invoke("compact", config=False)
    assert [args[0] for args in hook.recorded_calls()] == ["precheck", "guidance", "draft"]


def test_no_fcntl_platform_noop(automatic, monkeypatch, capsys):
    from _hooklib import state
    from _hooklib.budget import Deadline
    from _hooklib.payload import Payload
    from handlers.procedural import run
    monkeypatch.setattr(state, "HAVE_FCNTL", False)
    payload = Payload.from_dict(automatic.event("start"), "sessionStart")
    assert run(payload, {"mode": "guidance_drafts"}, Deadline(3000)) is None
    assert not capsys.readouterr().err
    assert automatic.recorded_calls() == []


class CoreCliTests(unittest.TestCase):
    adapter_class = AdapterTests

    def prepare_core(self, *, captured):
        from datetime import datetime, timedelta, timezone
        import sqlite3
        fixture_path = SCRIPT.parent.parent / "skills/dreaming/scripts"
        fixture_imports = patch.object(sys, "path", [str(fixture_path), *sys.path])
        fixture_imports.start()
        self.addCleanup(fixture_imports.stop)
        # Contain the installed runtime's first-import PYTHONPATH cleanup.
        with patch.object(sys, "path", list(sys.path)):
            import mempalace
        import dream_palace
        from chromadb.utils.embedding_functions.onnx_mini_lm_l6_v2 import ONNXMiniLM_L6_V2
        from dream_metadata import content_hash
        from dream_procedural import event_to_data, parse_event
        from dream_procedural_palace import append_event
        from dream_procedural_store import store_for
        from test_dream_procedural import event_data, sha, stamp
        from test_dream_procedural_palace import installed_palace
        from test_dream_procedural_validate import GroundedFixture

        adapter = self.adapter_class()
        adapter.setUp()
        self.addCleanup(adapter.doCleanups)
        fixture = GroundedFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.storage_patch.stop()
        fixture.path = str(adapter.palace)
        host = adapter.root / "host"
        host.mkdir(mode=0o700)
        source = host / "sessions.db"
        Path(fixture.store).rename(source)
        source.chmod(0o600)
        fixture.store = str(source)
        task = fixture.proposal().payload.definition.statement
        now = datetime.now(timezone.utc) - timedelta(seconds=1)
        pending_session = str(uuid.UUID(int=105))
        response = "The regression was isolated by following the rule."
        with sqlite3.connect(source) as con:
            con.execute("UPDATE turns SET timestamp=?", (stamp(now),))
            con.execute("UPDATE turns SET user_message=? WHERE session_id=?",
                        (task, fixture.refs[0]["session_id"]))
            fixture.refs[0].update(quote=task, source_hash=content_hash(task))
            con.execute("INSERT INTO sessions VALUES (?,?)", (pending_session, "owner/repo"))
            con.execute("INSERT INTO turns VALUES (?,?,?,?,?)",
                        (pending_session, 0, task, response, stamp(now)))
        for ref in fixture.refs:
            ref.update(source_kind="session_turn", source_id=ref["session_id"],
                       turn_index=0, field="user_message")
        evidence = fixture.refs[:3]
        if captured:
            evidence = [*evidence, dict(fixture.refs[0], field="assistant_response",
                                       quote=response, source_hash=content_hash(response))]
        review = event_to_data(fixture.review())["payload"]
        review["validation_packet"]["validated_at"] = stamp(now)
        review["validation_digest"] = sha(review["validation_packet"])
        events = [parse_event(event_data(at=now, origin_drawer_ids=[], evidence=evidence)),
                  parse_event(event_data("review", 2, at=now, **review))]
        events += [parse_event(event_data("outcome", 10 + i, at=now,
            source_session_id=ref["session_id"], evidence=[ref])) for i, ref in enumerate(fixture.refs)]
        cache = os.environ["DREAMING_TEST_MODEL_CACHE"]
        self.enterContext(installed_palace(fixture.path))
        with patch.object(ONNXMiniLM_L6_V2, "DOWNLOAD_PATH", cache):
            writer = dream_palace.MempalaceWriter()
            with writer.mutation():
                writer.add_drawer("w", "diary", "Disposable palace initialization.")
                for event in events:
                    append_event(fixture.path, "w", event,
                                 session_store=fixture.store, clock=lambda: now)
        store = store_for(fixture.path)
        before = {room: store.list_room("w", room)
                  for room in ("procedural", "procedural-sources", "procedural-receipts")}
        saved = adapter.root / "saved-sessions.db"
        shutil.copy2(source, saved)
        child_cache = adapter.home / ".cache/chroma/onnx_models/all-MiniLM-L6-v2"
        child_cache.parent.mkdir(parents=True)
        child_cache.symlink_to(cache, target_is_directory=True)
        adapter.settings["procedure_script"] = str(
            SCRIPT.parent.parent / "skills/dreaming/scripts/dream_procedure.py")
        adapter.settings["repositories"][0].update(wing="w", session_store=str(source))
        adapter.write_config()
        adapter.env.update(
            HOME=os.environ["HOME"],
            MEMPALACE_BACKEND="sqlite_exact", MEMPALACE_BACKEND_EXPLICIT="sqlite_exact",
            MEMPALACE_PALACE_PATH=str(adapter.palace), MEMPALACE_MCP_READ_ONLY="0",
            HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", ANONYMIZED_TELEMETRY="False")
        session = fixture.refs[0]["session_id"] if captured else pending_session
        return adapter, session, task, store, before, source, saved, response

    def check_store_lifetime(self, *, captured):
        adapter, session, task, store, before, source, saved, response = self.prepare_core(captured=captured)
        host = source.parent

        def invoke(mode):
            return adapter.invoke(mode, adapter.event(mode, sessionId=session, prompt=task), timeout=35)

        if adapter.dispatched:
            result = invoke("start")
            self.assertFalse(result.stdout, result.stderr)
            path, = adapter.state.rglob("state.json")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            cache = json.loads(path.read_text())["precheck"]
            self.assertTrue(cache["has_rules"], result.stderr)
            self.assertEqual((cache["wing"], cache["palace"]), ("w", str(adapter.palace)))

        directory = None
        for phase in ("existing", "missing_file", "missing_directory", "reappeared"):
            with self.subTest(captured=captured, phase=phase):
                if phase == "reappeared":
                    host.mkdir(mode=0o700)
                    shutil.copy2(saved, source)
                invoke("prompt")
                invoke("before-tool")
                if phase == "missing_file":
                    source.unlink()
                elif phase == "missing_directory":
                    host.rmdir()
                path = adapter.pointer(invoke("after-tool"))
                guidance = json.loads(path.read_text())
                self.assertEqual(guidance["item_count"], 1)
                self.assertEqual(guidance["rules"][0]["maturity"], "established")
                self.assertEqual(guidance["rules"][0]["confidence"]["band"], "low")
                self.assertIn("never reviewed", guidance["rules"][0]["confidence"]["reasons"])
                directory = directory or path.parent
                self.assertEqual(path.parent, directory)
                state = json.loads((directory / "state.json").read_text())
                self.assertEqual(state["identity"]["session_store"], str(source))
                existing = set(directory.glob("receipt-*.json"))
                result = invoke("compact" if phase.startswith("missing") else "stop")
                self.assertIn("review-only draft:", result.stderr)
                key = result.stderr.strip().split("review-only draft: ", 1)[1]
                row = store.get(key)
                self.assertEqual((row.metadata["wing"], row.metadata["room"]), ("w", "procedural-drafts"))
                self.assertNotIn(task, row.body)
                self.assertNotIn(response, row.body)
                self.assertFalse(list(directory.glob("draft-*.json")))
                receipt, = set(directory.glob("receipt-*.json")) - existing
                # A separate, explicit private export still resolves original evidence.
                draft_path = adapter.root / f"{phase}.json"
                exported = subprocess.run([
                    sys.executable, adapter.settings["procedure_script"], "draft",
                    "--palace", str(adapter.palace), "--wing", "w", "--repository", "owner/repo",
                    "--input", str(receipt), "--session-store", str(source), "--out", str(draft_path),
                ], env={**adapter.env, "MEMPALACE_MCP_READ_ONLY": "1"}, capture_output=True, timeout=35)
                self.assertEqual(exported.returncode, 0, exported.stderr)
                draft = json.loads(draft_path.read_text())
                missing = phase.startswith("missing") and not captured
                self.assertEqual(draft["status"],
                                 "pending_original_evidence" if missing else "requires_review")
                self.assertEqual(len(draft["original_references"]), 0 if missing else 2)
                self.assertEqual(draft["independent_sessions"], 0 if missing else 1)
                if missing:
                    self.assertIn("session_store_unavailable", draft["missing_requirements"])
                    self.assertNotIn("session_store_not_supplied", draft["missing_requirements"])
                else:
                    self.assertEqual({ref["field"] for ref in draft["original_references"]},
                                     {"user_message", "assistant_response"})
                if phase.startswith("missing"):
                    self.assertFalse(source.exists())
        self.assertEqual(len(list(adapter.state.iterdir())), 1)
        self.assertEqual({room: store.list_room("w", room) for room in before}, before)
        self.assertEqual(len(store.list_room("w", "procedural-drafts")), 4)
        self.assertEqual(source.read_bytes(), saved.read_bytes())
        self.assertFalse(adapter.calls.exists(), "the child double must not serve the core integration")

    def test_core_cli_uses_captured_fallback_after_store_and_directory_loss(self):
        self.check_store_lifetime(captured=True)

    def test_core_cli_keeps_missing_store_pending_without_captured_task(self):
        self.check_store_lifetime(captured=False)


class DispatchCoreCliTests(CoreCliTests):
    adapter_class = DispatchAdapterTests

    def test_no_config_defaults_to_guidance_drafts(self):
        hook, session, task, store, *_ = self.prepare_core(captured=True)
        hook.repo = hook.repo.rename(hook.root / "w")
        git(hook.repo, "init", "-q")
        git(hook.repo, "remote", "add", "origin", "https://github.com/Owner/Repo.git")
        hooks = hook.home / "hooks"
        checkout = SCRIPT.parent.parent
        section = (checkout / "README.md").read_text().split("# 1.3 ", 1)[1]
        commands = section.split("\n", 1)[1].split("```", 1)[0]
        subprocess.run(["bash", "-ec", commands], env=hook.env, cwd=checkout, check=True)
        hook.env.update(COPILOT_HOOK_DIR=str(hooks), MEMPALACE_PYTHON=sys.executable)
        registration = json.loads((hooks / "mempalace-hooks.json").read_text())["hooks"]

        def lifecycle(identity):
            transcript = hook.home / "session-state" / identity / "events.jsonl"
            transcript.parent.mkdir(mode=0o700, parents=True)
            transcript.write_text(encode({"type": "session.start", "data": {"sessionId": identity}}))
            for mode in ("start", "prompt", "before-tool", "after-tool", "stop"):
                entry, = registration[EVENTS[mode]]
                payload = hook.event(mode, sessionId=identity, prompt=task)
                result = subprocess.run(["/bin/sh", "-c", entry["command"]], input=encode(payload),
                                        text=True, capture_output=True, cwd=hook.repo,
                                        env=hook.env, timeout=entry["timeoutSec"])
                self.assertEqual(result.returncode, 0, result.stderr)
                if mode == "after-tool" and identity == session:
                    packet = json.loads(hook.pointer(result).read_text())
                    self.assertEqual(packet["item_count"], 1)
                    self.assertEqual(packet["repository"], "owner/repo")
                else:
                    self.assertEqual(json.loads(result.stdout), {}, result.stderr)
            self.assertEqual(json.loads(result.stderr.splitlines()[-1])["code"], "empty")
            return result

        for option in ({"enabled": False}, {"config": {"mode": "off"}},
                       {"config": {"path": str(hook.config)}}):
            with self.subTest(explicit_off=option):
                hook.settings["mode"] = "off"
                hook.write_config()
                config = hooks / "mempalace-hooks.config.json"
                config.write_text(encode({"version": 1, "handlers": {"procedural": option}}))
                config.chmod(0o600)
                lifecycle(str(uuid.uuid4()))
                self.assertFalse(list(hook.home.rglob("procedural-*.json")))
                config.unlink()
        git(hook.repo, "remote", "set-url", "origin", "https://github.com/Other/Repo.git")
        with self.subTest(cold_start=True):
            lifecycle(str(uuid.uuid4()))
            guard, = hook.home.rglob("procedural-*.json")
            cold = json.loads(guard.read_text())["precheck"]
            self.assertEqual((cold["health"], cold["has_rules"]), ("ok", False))
            self.assertFalse(list(hook.home.rglob("receipt-*.json")))
            self.assertEqual(len(store.list_room("w", "procedural-drafts")), 0)
        git(hook.repo, "remote", "set-url", "origin", "https://github.com/Owner/Repo.git")
        result = lifecycle(session)
        self.assertIn("review-only draft:", result.stderr)
        row = store.get(result.stderr.strip().split("review-only draft: ", 1)[1].splitlines()[0])
        self.assertEqual((row.metadata["wing"], row.metadata["room"]), ("w", "procedural-drafts"))
        self.assertNotIn(task, row.body)


if __name__ == "__main__":
    unittest.main()
