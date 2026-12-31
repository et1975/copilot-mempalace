"""CLI rendering tests for dream_show worklist digests."""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

import dream_harvest
import dream_lib
import dream_show


def _test_tmpdir():
    return tempfile.TemporaryDirectory(
        prefix="dream-show-",
        dir=os.environ.get("DREAMING_TEST_TMPDIR", os.getcwd()),
    )


def _dump_json(path, value):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(value, fh)


def _render(worklist, *args):
    with _test_tmpdir() as td:
        path = os.path.join(td, "worklist.json")
        _dump_json(path, worklist)
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            rc = dream_show.main(["--worklist", path, *args])
        return rc, stdout.getvalue()


class TestSeedDrafts(unittest.TestCase):
    def test_new_seeds_have_independent_drafts_separate_from_decisions(self):
        members = [{"id": "a", "text": "alpha"}, {"id": "b", "text": "beta"}]
        theme = {"members": members, "support": 2, "support_ids": ["s1", "s2"], "pair_sims": []}
        seeds = [{"kind": "reflect", "seed_id": mid, "members": members} for mid in ("a", "b")]
        for worklist in (
            dream_lib.build_pattern_worklist([theme, theme], scope={}, params={}),
            dream_lib.build_reflect_worklist(seeds, scope={}, params={}),
        ):
            with self.subTest(task=worklist["task"]):
                first, second = worklist["items"]
                self.assertEqual(first["status"], "undrafted")
                self.assertEqual(first["draft"]["premises"], [])
                first["draft"]["premises"].append({"drawer_id": "a", "quote": "alpha"})
                self.assertIsNone(first["decision"])
                self.assertEqual(second["draft"]["premises"], [])

    def test_pattern_harvest_alias_returns_undrafted_converge_seed(self):
        entries = [
            {"id": "a", "text": "first observation", "embedding": [1.0, 0.0], "session_id": "s1"},
            {"id": "b", "text": "second observation", "embedding": [1.0, 0.0], "session_id": "s2"},
        ]
        with _test_tmpdir() as td, \
                mock.patch.object(dream_harvest.dream_palace, "bind_palace", return_value=td), \
                mock.patch.object(dream_harvest.dream_palace, "load_observation_entries", return_value=entries):
            path = os.path.join(td, "worklist.json")
            rc = dream_harvest.main(["--palace", td, "--task", "pattern", "--min-support", "2", "--out", path])
            self.assertEqual(rc, 0)
            with open(path, encoding="utf-8") as fh:
                worklist = json.load(fh)
        item, = worklist["items"]
        self.assertEqual(worklist["task"], "reflect")
        self.assertEqual(item["reflect_kind"], "converge")
        self.assertEqual(item["status"], "undrafted")
        self.assertEqual(item["draft"]["premises"], [])
        self.assertIsNone(item["decision"])


class TestDreamShowReflect(unittest.TestCase):
    def test_converge_summary_uses_distinct_support_and_member_text(self):
        worklist = dream_lib.build_reflect_worklist([{
            "kind": "reflect", "reflect_kind": "converge", "seed_id": "a",
            "coverage": 3, "score": 2.0, "evidence": {"support_ids": ["s1", "s1", "s2"]},
            "members": [{"id": "a", "text": "first\nobservation"}, {"id": "b", "text": "next source"}],
        }], scope={}, params={})

        rc, out = _render(worklist)

        self.assertEqual(rc, 0)
        for field in ("task=reflect", "seed=a", "kind=converge", "coverage=3", "score=2.0",
                      "support=2 distinct sessions", "status=undrafted", "draft.premises=0",
                      "decision=null", "a: first observation", "b: next source"):
            self.assertIn(field, out)

    def test_legacy_cluster_snippets_and_full_override(self):
        seed_id = "long-drawer-identifier-0123456789"
        text = "observation " * 20 + "tail"
        worklist = {"task": "reflect", "items": [{
            "kind": "reflect", "seed_id": seed_id, "reflect_kind": None,
            "snippets": [{"id": seed_id, "snippet": "source preview"}],
            "members": [{"id": seed_id, "text": text}], "decision": None,
        }]}

        _, compact = _render(worklist)
        self.assertIn("kind=cluster-seed", compact)
        self.assertIn("source preview", compact)
        self.assertNotIn(seed_id, compact)
        self.assertNotIn("tail", compact)
        _, full = _render(worklist, "--task", "reflect", "--full")
        self.assertIn(seed_id, full)
        self.assertIn(text, full)

    def test_real_decision_overrides_stale_seed_status_and_draft(self):
        item = {"kind": "reflect", "status": "undrafted", "draft": {"premises": []},
                "decision": {"action": "surface", "conclusion": {"kind": "distill", "text": "joined fact"},
                             "premises": [{"drawer_id": "a", "quote": "alpha"}, {"drawer_id": "b", "quote": "beta"}]}}
        _, out = _render({"task": "reflect", "items": [item, {**item, "decision": {"action": "skip"}}]})
        self.assertIn("decision=surface", out)
        self.assertIn("kind=distill", out)
        self.assertIn("premises=2", out)
        self.assertIn("joined fact", out)
        self.assertIn("decision=skip", out)
        self.assertNotIn("undrafted", out)

    def test_legacy_pattern_keeps_theme_support_and_preview(self):
        item = {"kind": "pattern", "cluster_id": 0, "members": [{"id": "a", "text": "sample"}],
                "evidence": {"support_ids": ["s1", "s2", "s1"]}, "decision": None}
        _, out = _render({"task": "pattern", "items": [item]})
        self.assertIn("theme=cluster:0", out)
        self.assertIn("support=2 distinct sessions", out)
        self.assertIn("sample", out)


class TestDreamShowDerive(unittest.TestCase):
    def test_renders_nested_conclusion_and_proof_depth(self):
        worklist = {
            "version": 1,
            "task": "contemplate",
            "ontology_version": "onto:abcdef1234567890",
            "items": [
                {
                    "kind": "derive",
                    "candidate_id": "derive:0123456789abcdef",
                    "conclusion": {
                        "subject": "Common@1.2.560",
                        "predicate": "depends_on_closure",
                        "object": "Posh-SSH@3.2.7",
                    },
                    "rule": {"id": "transitive:depends_on"},
                    "proof": {"depth": 2, "premise_ids": ["t1", "t2"]},
                    "evidence": {"confidence": 1.0},
                    "decision": None,
                    "ontology_version": "onto:abcdef1234567890",
                }
            ],
        }

        rc, out = _render(worklist)

        self.assertEqual(rc, 0)
        self.assertIn("task=derive", out)
        self.assertIn("depth=2", out)
        self.assertIn("Common@1.2.560", out)
        self.assertIn("depends_on_closure", out)
        self.assertIn("Posh-SSH@3.2.7", out)
        self.assertIn("rule transitive:depends_on", out)


class TestDreamShowPrune(unittest.TestCase):
    def test_renders_salience_and_room(self):
        worklist = {
            "version": 1,
            "task": "prune",
            "items": [
                {
                    "kind": "prune",
                    "id": "drawer-abcdef123456",
                    "text": "temporary note for now with a lot of extra words",
                    "wing": "wing",
                    "room": "diary",
                    "salience": {
                        "v": 0.12,
                        "age_days": 45,
                        "kg_degree": 0,
                        "redundancy": 0.94,
                        "negatives": True,
                    },
                    "decision": None,
                }
            ],
        }

        rc, out = _render(worklist)

        self.assertEqual(rc, 0)
        self.assertIn("task=prune", out)
        self.assertIn("diary/drawer-", out)
        self.assertIn("v=0.12", out)
        self.assertIn("age=45d", out)
        self.assertIn("kg_degree=0", out)
        self.assertIn("neg=True", out)


class TestDreamShowContradiction(unittest.TestCase):
    def test_renders_all_candidate_objects(self):
        worklist = {
            "version": 1,
            "task": "contradiction",
            "items": [
                {
                    "kind": "contradiction",
                    "subject": "Alice",
                    "predicate": "lives_in",
                    "candidates": [
                        {"object": "Seattle"},
                        {"object": "Portland"},
                    ],
                    "evidence": {"newest_object": "Seattle"},
                    "decision": None,
                }
            ],
        }

        rc, out = _render(worklist)

        self.assertEqual(rc, 0)
        self.assertIn("Alice -lives_in->", out)
        self.assertIn("Seattle", out)
        self.assertIn("Portland", out)
        self.assertIn("newest=Seattle", out)

