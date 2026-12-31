import json
import os
import tempfile
import unittest
from unittest import mock

import dream_survey as ds


def _merge_worklist(n=1):
    items = []
    for i in range(n):
        items.append({
            "kind": "merge",
            "cluster_id": f"c{i}",
            "members": [
                {"id": f"d{i}a", "wing": "avs", "room": "host-tracking", "text": "alpha"},
                {"id": f"d{i}b", "wing": "avs", "room": "host-tracking", "text": "beta"},
            ],
            "evidence": {"pair_sims": [{"a": f"d{i}a", "b": f"d{i}b", "sim": 0.91}], "size": 2},
        })
    return {"task": "merge", "items": items}


def _contradiction_worklist(objs=("x", "y")):
    return {"task": "contradiction", "items": [{
        "kind": "contradiction",
        "subject": "S",
        "predicate": "lives_in",
        "candidates": [{"object": o} for o in objs],
        "evidence": {"size": len(objs), "newest_object": objs[-1]},
    }]}


def _pattern_worklist():
    return {"task": "pattern", "items": [{
        "kind": "pattern",
        "members": [{"text": "observation text here"}],
        "evidence": {"support": 3, "support_ids": ["s1", "s2", "s3"]},
    }]}


def _prune_worklist(wing="icm_automation", n=1):
    return {"task": "prune", "items": [{
        "kind": "prune",
        "id": f"drawer_{wing}_general_{i}",
        "wing": wing,
        "room": "general",
        "topic": "general",
        "pinned": False,
        "salience": {"v": 0.09, "age_days": 38, "kg_degree": 0, "redundancy": 0.76, "negatives": False},
    } for i in range(n)]}


class TestCount(unittest.TestCase):
    def test_count_items(self):
        self.assertEqual(ds.count(_merge_worklist(3)), 3)
        self.assertEqual(ds.count({"items": []}), 0)
        self.assertEqual(ds.count({}), 0)


class TestExamples(unittest.TestCase):
    def test_merge_example(self):
        ex = ds.examples("merge", _merge_worklist(1), n=3)
        self.assertEqual(len(ex), 1)
        self.assertEqual(ex[0]["wing"], "avs")
        self.assertEqual(ex[0]["room"], "host-tracking")
        self.assertEqual(ex[0]["size"], 2)
        self.assertAlmostEqual(ex[0]["max_sim"], 0.91)

    def test_contradiction_example(self):
        ex = ds.examples("contradiction", _contradiction_worklist(("a", "b", "c")), n=3)
        self.assertEqual(ex[0]["subject"], "S")
        self.assertEqual(ex[0]["predicate"], "lives_in")
        self.assertEqual(ex[0]["objects"], ["a", "b", "c"])
        self.assertEqual(ex[0]["newest"], "c")

    def test_pattern_example(self):
        ex = ds.examples("pattern", _pattern_worklist(), n=3)
        self.assertEqual(ex[0]["support"], 3)
        self.assertIn("observation", ex[0]["sample"])

    def test_reflect_example(self):
        wl = {"task": "reflect", "items": [{
            "kind": "reflect", "reflect_kind": "generalize", "coverage": 3, "score": 0.82,
            "members": [{"text": "alpha depends on beta for tls"}],
        }]}
        ex = ds.examples("reflect", wl, n=3)
        self.assertEqual(ex[0]["reflect_kind"], "generalize")
        self.assertEqual(ex[0]["coverage"], 3)
        self.assertAlmostEqual(ex[0]["score"], 0.82)
        self.assertIn("alpha depends", ex[0]["sample"])

    def test_prune_example(self):
        ex = ds.examples("prune", _prune_worklist(n=1), n=3)
        self.assertEqual(ex[0]["wing"], "icm_automation")
        self.assertAlmostEqual(ex[0]["v"], 0.09)
        self.assertEqual(ex[0]["age_days"], 38)

    def test_examples_capped_at_n(self):
        ex = ds.examples("merge", _merge_worklist(10), n=3)
        self.assertEqual(len(ex), 3)


class TestPalaceTaskSummary(unittest.TestCase):
    def test_summary_shape(self):
        s = ds.palace_task_summary("contradiction", _contradiction_worklist(), n=3)
        self.assertEqual(s["total"], 1)
        self.assertEqual(len(s["examples"]), 1)

    def test_empty(self):
        s = ds.palace_task_summary("contradiction", {"items": []}, n=3)
        self.assertEqual(s["total"], 0)
        self.assertEqual(s["examples"], [])


class TestWingTaskSummary(unittest.TestCase):
    def test_aggregates_across_wings(self):
        by_wing = {
            "avs": _merge_worklist(1),
            "empty_wing": _merge_worklist(0),
            "other": _merge_worklist(2),
        }
        s = ds.wing_task_summary("merge", by_wing, n=5)
        self.assertEqual(s["total"], 3)
        self.assertEqual(s["by_wing"], {"avs": 1, "other": 2})  # zero-count wings omitted
        self.assertEqual(len(s["examples"]), 3)
        for ex in s["examples"]:
            self.assertIn("wing", ex)  # each example annotated with its source wing

    def test_examples_capped(self):
        by_wing = {"w1": _prune_worklist("w1", 20), "w2": _prune_worklist("w2", 20)}
        s = ds.wing_task_summary("prune", by_wing, n=4)
        self.assertEqual(s["total"], 40)
        self.assertEqual(len(s["examples"]), 4)


class TestRulesSummary(unittest.TestCase):
    def test_rules(self):
        rules = [
            {"id": "inverse:a:b", "family": "inverse", "predicate": "a", "enabled": False},
            {"id": "symmetric:c", "family": "symmetric", "predicate": "c", "enabled": False},
        ]
        s = ds.rules_summary(rules)
        self.assertEqual(s["total"], 2)
        self.assertEqual(s["rules"][0]["id"], "inverse:a:b")
        self.assertFalse(s["rules"][0]["enabled"])

    def test_empty(self):
        s = ds.rules_summary([])
        self.assertEqual(s["total"], 0)


class TestBuildReport(unittest.TestCase):
    def test_report_structure_and_summary(self):
        collected = {
            "contradiction": _contradiction_worklist(("a", "b")),
            "induce-rules": [{"id": "symmetric:c", "family": "symmetric", "enabled": False}],
            "merge": {"avs": _merge_worklist(1)},
            "pattern": {"copilot-mempalace": _pattern_worklist()},
            "prune": {"icm_automation": _prune_worklist(n=5)},
        }
        report = ds.build_report("/tmp/p", ["avs", "copilot-mempalace", "icm_automation"], collected, n=3)
        self.assertEqual(report["palace"], "/tmp/p")
        self.assertEqual(report["tasks"]["contradiction"]["total"], 1)
        self.assertEqual(report["tasks"]["induce-rules"]["total"], 1)
        self.assertEqual(report["tasks"]["merge"]["total"], 1)
        self.assertEqual(report["tasks"]["prune"]["total"], 5)

        text = ds.summarize_report(report)
        self.assertIn("contradiction", text)
        self.assertIn("merge", text)
        self.assertIn("prune", text)
        # totals surfaced in the human summary
        self.assertRegex(text, r"prune[^\n]*5")


class TestSurveyExecution(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(ds.dream_palace, "bind_palace", side_effect=lambda p: p))
        self.directory = self.enterContext(tempfile.TemporaryDirectory())

    def test_prune_shares_only_within_one_survey(self):
        with mock.patch.object(ds.dream_harvest, "live_protected_drawer_ids", return_value=set()) as ids, \
             mock.patch.object(ds.dream_palace, "kg_protection_degree", return_value={}) as degrees, \
             mock.patch.object(ds.dream_palace, "load_prune_drawers", return_value=[]) as load:
            for expected in (1, 2):
                report = ds.survey(self.directory, ["a", "b"], ["prune"])
                self.assertEqual(report["tasks"]["prune"]["total"], 0)
                self.assertEqual(load.call_count, 2 * expected)
                self.assertEqual((ids.call_count, degrees.call_count), (expected, expected))
            ds.harvest("prune", self.directory, "a")
            self.assertEqual((ids.call_count, degrees.call_count), (3, 3))

    def test_blocked_protection_never_scores_or_retries_per_wing(self):
        with mock.patch.object(ds.dream_harvest, "live_protected_drawer_ids",
                               side_effect=RuntimeError("offline")) as ids, \
             mock.patch.object(ds.dream_palace, "load_prune_drawers") as load:
            report = ds.survey(self.directory, ["a", "b"], ["prune"])
            self.assertEqual([e["wing"] for e in report["unverified"]], ["a", "b"])
            self.assertIn("offline", ds.summarize_report(report))
            ids.assert_called_once()
            load.assert_not_called()

    def test_stale_room_outputs_blocked_when_inventory_changes_or_fails(self):
        def run():
            return ds.survey(self.directory, ["project"], ["merge"], worklists_dir=self.directory)

        with mock.patch.object(ds.dream_harvest, "live_protected_drawer_ids", return_value=set()), \
             mock.patch.object(ds.dream_harvest, "harvest_merge_worklist", return_value=_merge_worklist()), \
             mock.patch.object(ds.dream_palace, "merge_survey_rooms",
                               side_effect=[["a", "b"], [None], RuntimeError("inventory offline")]):
            run()
            run()
            with open(os.path.join(self.directory, "merge.project.a.json")) as fh:
                self.assertEqual(json.load(fh)["status"], "blocked")
            self.assertTrue(run()["unverified"])
            with open(os.path.join(self.directory, "merge.project.json")) as fh:
                self.assertEqual(json.load(fh)["status"], "blocked")

    def test_resume_does_not_overwrite_review_in_progress(self):
        path = os.path.join(self.directory, "pattern.a.json")
        original = _pattern_worklist()
        original["items"][0]["draft"] = {"premises": [{"quote": "observation"}]}
        with open(path, "w") as fh:
            json.dump(original, fh)
        with mock.patch.object(ds, "harvest", return_value=_pattern_worklist()):
            report = ds.survey(self.directory, ["a"], ["pattern"], resume=True,
                               worklists_dir=self.directory)
        self.assertTrue(report["unverified"])
        with open(path) as fh:
            self.assertEqual(json.load(fh), original)

    def test_resume_preserves_reviewed_ontology_rules(self):
        path = os.path.join(self.directory, "induce-rules.json")
        with mock.patch.object(ds, "induce", return_value=[{"id": "r", "enabled": False}]):
            ds.survey(self.directory, [], ["induce-rules"], worklists_dir=self.directory)
            with open(path, "w") as fh:
                json.dump({"rules": [{"id": "r", "enabled": True}]}, fh)
            report = ds.survey(self.directory, [], ["induce-rules"],
                               worklists_dir=self.directory, resume=True)
        self.assertTrue(report["unverified"])
        with open(path) as fh:
            self.assertTrue(json.load(fh)["rules"][0]["enabled"])

    def test_resume_retries_failures_and_invalidates_changed_options(self):
        def run(**options):
            return ds.survey(self.directory, ["a", "b", "c"], ["pattern"],
                             worklists_dir=self.directory, **options)

        with mock.patch.object(ds, "harvest", side_effect=[
                _pattern_worklist(), RuntimeError("offline"), {"items": []}]) as scan:
            report = run()
            self.assertEqual(report["tasks"]["pattern"]["by_wing"], {"a": 1})
            self.assertEqual(report["unverified"][0]["wing"], "b")
            self.assertEqual(len(report["timings"]), 3)
        with mock.patch.object(ds, "harvest", return_value=_pattern_worklist()) as scan:
            report = run(resume=True)
            self.assertEqual(report["tasks"]["pattern"]["by_wing"], {"a": 1, "b": 1})
            scan.assert_called_once()
            self.assertEqual(scan.call_args.kwargs["wing"], "b")
            scan.reset_mock()
            run(resume=True, min_support=5)
            self.assertEqual(scan.call_count, 3)

    def test_reflect_filters_pairs_and_duplicate_member_sets_before_limiting(self):
        import dream_reflect

        def cluster(anchor, neighbors):
            return {"anchor_id": anchor, "neighbor_ids": neighbors, "score": 1.4}

        ranked = [cluster(str(i), ["p"]) for i in range(10)]
        ranked += [cluster("a", ["b", "c"]), cluster("b", ["c", "a"]),
                   cluster("d", ["e", "f"])]
        with mock.patch.object(dream_reflect, "load_logical_drawers",
                               return_value=[{"id": str(i)} for i in range(15)]), \
             mock.patch.object(dream_reflect, "rank_survey_clusters",
                               side_effect=lambda drawers, k, top_n: ranked[:top_n]):
            wl = ds.harvest("reflect", self.directory, "w")
            self.assertEqual([i["seed_id"] for i in wl["items"]], ["a", "d"])
            self.assertEqual(wl["params"]["min_coverage"], 3)

    def test_global_reflect_budget_reranks_resumed_wings_and_files(self):
        def scan(task, palace, *, wing, **kwargs):
            return {"task": "reflect", "items": [
                {"seed_id": str(i), "score": int(wing) * 10 + i, "coverage": 3,
                 "member_ids": [str(i), "a", "b"]} for i in range(4)]}

        wings = [str(i) for i in range(18)]
        with mock.patch.object(ds, "harvest", side_effect=scan):
            report = ds.survey(self.directory, wings, ["reflect"], worklists_dir=self.directory)
        stats = report["tasks"]["reflect"]
        self.assertEqual(stats["total"], 50)
        self.assertNotIn("0", stats["by_wing"])
        self.assertEqual(stats["by_wing"]["1"], 2)
        with open(os.path.join(self.directory, "reflect.1.json")) as fh:
            self.assertEqual([i["score"] for i in json.load(fh)["items"]], [13, 12])
        with mock.patch.object(ds, "harvest", side_effect=AssertionError("rescanned")):
            report = ds.survey(self.directory, ["0"], ["reflect"],
                               worklists_dir=self.directory, resume=True)
        self.assertEqual(report["tasks"]["reflect"]["by_wing"], {"0": 3})


class TestDefaultPalace(unittest.TestCase):
    def test_default_palace_reads_mempalace_config_env(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("DREAMING_TEST_TMPDIR")) as td:
            config_path = os.path.join(td, "config.json")
            with open(config_path, "w", encoding="utf-8") as fh:
                json.dump({"palace_path": "~/palace-from-config"}, fh)

            with mock.patch.dict(os.environ, {"MEMPALACE_CONFIG": config_path}):
                self.assertEqual(ds._default_palace(), os.path.expanduser("~/palace-from-config"))

    def test_default_palace_returns_none_without_palace_path(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("DREAMING_TEST_TMPDIR")) as td:
            config_path = os.path.join(td, "config.json")
            with open(config_path, "w", encoding="utf-8") as fh:
                json.dump({"collection_name": "mempalace_drawers"}, fh)

            with mock.patch.dict(os.environ, {"MEMPALACE_CONFIG": config_path}):
                self.assertIsNone(ds._default_palace())


if __name__ == "__main__":
    unittest.main()
