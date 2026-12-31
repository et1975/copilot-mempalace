"""Tests for the dream_decide helper CLI."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest

import dream_decide


def _test_tmpdir():
    return tempfile.TemporaryDirectory(
        prefix="dream-decide-",
        dir=os.environ.get("DREAMING_TEST_TMPDIR", os.getcwd()),
    )


def _dump_json(path, value):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(value, fh)


def _load_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _derive_worklist():
    return {
        "version": 1,
        "task": "contemplate",
        "items": [
            {"kind": "derive", "candidate_id": "derive:a", "conclusion": {"subject_id": 1}},
            {"kind": "derive", "candidate_id": "derive:b", "conclusion": {"subject_id": 2}},
        ],
    }


class DreamDecideTests(unittest.TestCase):
    def _run(self, worklist, args):
        with _test_tmpdir() as td:
            worklist_path = os.path.join(td, "worklist.json")
            out_path = os.path.join(td, "decisions.json")
            _dump_json(worklist_path, worklist)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = dream_decide.main(["--worklist", worklist_path, "--out", out_path, *args])
            output = _load_json(out_path) if os.path.exists(out_path) else None
            return rc, output, stderr.getvalue()

    def _check(self, worklist):
        with _test_tmpdir() as td:
            path = os.path.join(td, "decisions.json")
            _dump_json(path, worklist)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                rc = dream_decide.main(["--worklist", path, "--check"])
            self.assertEqual(_load_json(path), worklist)
            return rc, stderr.getvalue()

    def test_partial_skip_without_reason_still_writes_a_draft(self):
        rc, output, _ = self._run(_derive_worklist(), ["--only", "derive:a", "--action", "skip"])
        self.assertEqual(rc, 0)
        self.assertEqual(output["items"][0]["decision"], {"action": "skip"})
        self.assertNotIn("decision", output["items"][1])

    def test_check_distinguishes_pending_skipped_and_invalid_decisions(self):
        worklist = {
            "task": "reflect",
            "items": [
                {"kind": "reflect", "seed_id": "a"},
                {"kind": "reflect", "seed_id": "b", "decision": None},
                {"kind": "reflect", "seed_id": "c", "decision": {"action": "skip", "reason": "covered"}},
                {"kind": "reflect", "seed_id": "d", "decision": {"action": "merge"}},
                {"kind": "reflect", "seed_id": "e", "decision": {"action": "surface"}},
            ],
        }
        rc, report = self._check(worklist)
        self.assertNotEqual(rc, 0)
        for count in ("total=5", "pending=2", "skipped=1", "invalid=1", "decided=1"):
            self.assertIn(count, report)

    def test_check_requires_an_explicit_valid_action_and_a_nonblank_skip_reason(self):
        for decision in (None, {}, "skip", {"action": []}, {"action": "keep"}, {"action": "skip"},
                         {"action": "skip", "reason": " \t"}, {"action": "skip", "reason": 2}):
            with self.subTest(decision=decision):
                rc, report = self._check({"task": "merge", "items": [{"cluster_id": 0, "decision": decision}]})
                self.assertNotEqual(rc, 0)
                if isinstance(decision, dict) and decision.get("action") == "skip":
                    self.assertIn("missing_reason=1", report)

    def test_check_accepts_manual_actions_without_enabling_blanket_approvals(self):
        for task, action in (("merge", "merge"), ("contradiction", "invalidate"),
                             ("pattern", "surface"), ("reflect", "surface"),
                             ("contemplate", "reject_rule"), ("prune", "keep"),
                             ("procedural-review", "needs_review")):
            with self.subTest(task=task):
                kind = "derive" if task == "contemplate" else task
                item = {"kind": kind, "decision": {"action": action}}
                if task == "procedural-review":
                    item["rule_id"] = "one"
                    item["decision"].update(reason="evidence is stale", evidence_refs=["original"])
                worklist = {"task": task, "items": [item]}
                rc, report = self._check(worklist)
                self.assertEqual(rc, 0, report)
                if task != "prune":
                    self.assertNotEqual(self._run(worklist, ["--all", action])[0], 0)

    def test_check_does_not_mistake_blocked_or_malformed_worklists_for_empty_reviews(self):
        for worklist in ({"task": "merge", "status": "blocked", "items": []},
                         {"task": "unknown", "items": []}, {"task": "prune"}, {"items": [None]},
                         {"task": "merge", "items": [{"kind": "prune", "decision": {"action": "merge"}}]}):
            with self.subTest(worklist=worklist):
                self.assertNotEqual(self._check(worklist)[0], 0)
        self.assertEqual(self._check({"task": "merge", "items": []})[0], 0)

    def test_partial_edits_never_erase_prior_decisions(self):
        worklist = _derive_worklist()
        first = worklist["items"][0]
        first["decision"] = {"action": "reject_rule", "reason": "counterexample"}
        for args in (["--only", "derive:b", "--action", "materialize"], ["--all", "materialize"]):
            with self.subTest(args=args):
                rc, output, _ = self._run(worklist, args)
                self.assertEqual(rc, 0)
                self.assertEqual(output["items"][0], first)
                self.assertEqual(output["items"][1]["decision"], {"action": "materialize"})

    def test_explicit_keep_rejects_a_prior_prune_without_publishing_partial_edits(self):
        prior = {"id": "A", "decision": {"action": "prune", "reason": "obsolete"}}
        worklist = {"task": "prune", "items": [{"id": "B"}, prior]}
        for ids in ("A", "B,A"):
            with self.subTest(ids=ids):
                rc, output, report = self._run(worklist, ["--only", ids, "--action", "keep"])
                self.assertNotEqual(rc, 0)
                self.assertIsNone(output)
                self.assertIn("A", report)

        rc, output, report = self._run(worklist, ["--only", "B", "--action", "keep"])
        self.assertEqual(rc, 0, report)
        self.assertEqual(output["items"], [{"id": "B", "decision": {"action": "keep"}}, prior])

    def test_blank_unknown_or_excluded_selectors_cannot_publish_unintended_actions(self):
        worklist = {"task": "prune", "items": [{"id": "A"}, {"id": "B"}]}
        for args in (["--only", " , ", "--action", "prune"],
                     ["--only", "missing", "--action", "keep"],
                     ["--only", "A,missing", "--action", "keep"],
                     ["--only", "A", "--action", "keep", "--except", "A"],
                     ["--all", "prune", "--except", "missing"]):
            with self.subTest(args=args):
                rc, output, _ = self._run(worklist, args)
                self.assertNotEqual(rc, 0)
                self.assertIsNone(output)

    def test_blanket_stamp_does_not_shadow_legacy_flat_derive_actions(self):
        worklist = _derive_worklist()
        first = worklist["items"][0]
        first.update(action="skip", reason="not established")
        rc, output, report = self._run(worklist, ["--all", "materialize"])
        self.assertEqual(rc, 0, report)
        self.assertEqual(output["items"][0], first)
        rc, report = self._check(output)
        self.assertEqual(rc, 0, report)
        self.assertIn("skipped=1", report)

    def test_reflect_and_pattern_skips_can_finish_partial_reviews(self):
        for task, key in (("reflect", "seed_id"), ("pattern", "seed_id"), ("pattern", "cluster_id")):
            with self.subTest(task=task, key=key):
                kind = "reflect" if key == "seed_id" else "pattern"
                first = {"kind": kind, key: "a", "decision": {"action": "surface", "text": "retain"}}
                seed = {"kind": kind, key: "b", "decision": None}
                if kind == "reflect":
                    seed.update(reflect_kind="converge", status="undrafted", draft={"premises": []})
                worklist = {"task": task, "items": [first, seed]}
                rc, output, report = self._run(worklist, ["--all", "skip", "--reason", "already covered"])
                self.assertEqual(rc, 0, report)
                skipped = dict(seed, decision={"action": "skip", "reason": "already covered"})
                self.assertEqual(output["items"], [first, skipped])
                self.assertEqual(self._check(output)[0], 0)

    def test_procedural_skip_preserves_strict_item_and_decision_keys(self):
        item = {"kind": "procedural-review", "rule_id": "rule-b", "decision": None, "reasons": ["age"]}
        worklist = {
            "task": "procedural-review",
            "items": [dict(item, rule_id="rule-a", decision={"action": "skip"}), item],
            "skip_reasons": {"rule-a": "awaiting evidence"},
        }
        rc, output, report = self._run(worklist, ["--only", "rule-b", "--action", "skip", "--reason", "uncertain"])
        self.assertEqual(rc, 0, report)
        self.assertEqual(output["items"], [worklist["items"][0], dict(item, decision={"action": "skip"})])
        self.assertEqual(output["skip_reasons"], {"rule-a": "awaiting evidence", "rule-b": "uncertain"})
        self.assertEqual(self._check(output)[0], 0)
        output["skip_reasons"]["rule-b"] = " "
        self.assertNotEqual(self._check(output)[0], 0)
        output["items"][1]["decision"]["reason"] = "incompatible with adoption"
        self.assertNotEqual(self._check(output)[0], 0)

    def test_can_complete_a_reasonless_skip_without_replacing_existing_reasons(self):
        worklist = _derive_worklist()
        worklist["items"][0]["decision"] = {"action": "skip"}
        worklist["items"][1]["decision"] = {"action": "skip", "reason": "preserve"}
        rc, output, report = self._run(worklist, ["--all", "skip", "--reason", "unsupported"])
        self.assertEqual(rc, 0, report)
        self.assertEqual([i["decision"]["reason"] for i in output["items"]], ["unsupported", "preserve"])
        self.assertEqual(self._check(output)[0], 0)

    def test_all_materialize_on_derive_sets_nested_decisions(self):
        rc, output, stderr = self._run(_derive_worklist(), ["--all", "materialize"])

        self.assertEqual(rc, 0)
        self.assertEqual(
            [item["decision"]["action"] for item in output["items"]],
            ["materialize", "materialize"],
        )
        self.assertIn("decide: task=derive action=materialize applied=2/2", stderr)

    def test_only_action_materialize_applies_only_to_matching_candidate_id(self):
        rc, output, _stderr = self._run(
            _derive_worklist(),
            ["--only", "derive:b", "--action", "materialize"],
        )

        self.assertEqual(rc, 0)
        self.assertNotIn("decision", output["items"][0])
        self.assertEqual(output["items"][1]["decision"], {"action": "materialize"})

    def test_except_excludes_matching_candidate_id(self):
        rc, output, _stderr = self._run(
            _derive_worklist(),
            ["--all", "materialize", "--except", "derive:a"],
        )

        self.assertEqual(rc, 0)
        self.assertNotIn("decision", output["items"][0])
        self.assertEqual(output["items"][1]["decision"], {"action": "materialize"})

    def test_prune_keep_and_prune_are_supported(self):
        for action in ("keep", "prune"):
            with self.subTest(action=action):
                worklist = {
                    "version": 1,
                    "task": "prune",
                    "items": [
                        {"kind": "prune", "id": "drawer-a", "text": "a"},
                        {"kind": "prune", "id": "drawer-b", "text": "b"},
                    ],
                }

                rc, output, stderr = self._run(worklist, ["--all", action])

                self.assertEqual(rc, 0)
                self.assertEqual(
                    [item["decision"]["action"] for item in output["items"]],
                    [action, action],
                )
                self.assertIn(f"decide: task=prune action={action} applied=2/2", stderr)

    def test_illegal_actions_exit_nonzero_with_helpful_message(self):
        cases = [
            (
                {"version": 1, "task": "merge", "items": [{"kind": "merge", "id": "m1"}]},
                "materialize",
                "merge requires manual text",
            ),
            (
                {
                    "version": 1,
                    "task": "contradiction",
                    "items": [{"kind": "contradiction", "cluster_id": 0}],
                },
                "invalidate",
                "contradiction blanket decisions only support: skip",
            ),
        ]
        for worklist, action, expected in cases:
            with self.subTest(action=action):
                rc, output, stderr = self._run(worklist, ["--all", action])

                self.assertNotEqual(rc, 0)
                self.assertIsNone(output)
                self.assertIn(expected, stderr)


if __name__ == "__main__":
    unittest.main()
