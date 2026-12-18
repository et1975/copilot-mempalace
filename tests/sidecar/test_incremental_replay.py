"""Verified-prefix refresh: incremental folding, rollback fencing and growth budget."""

from copy import deepcopy
from dataclasses import fields
import time
import unittest
from unittest.mock import patch

from mempalace_tasks import authority as authority_module
from mempalace_tasks.authority import AuthorityError
from mempalace_tasks.codec import canonical_json
from mempalace_tasks.model import state_to_dict
from mempalace_tasks.palace import PalaceError
from mempalace_tasks.protocol import LogState, fold_record, make_proposal
from authority_fixture import AUTHORITY, NOW, activate, command, create, genesis, state_directory
from test_epochs import epoch_raw
from test_journal_authority import JournalClient, runtime_clock


def log_view(log):
    """Canonical encoding of every LogState field."""
    view = {}
    for item in fields(log):
        value = getattr(log, item.name)
        if item.name == "state":
            value = state_to_dict(value)
        elif item.name == "raw_ids":
            value = sorted(value)
        elif item.name == "scoped_outcomes":
            value = sorted([list(key), outcome] for key, outcome in value.items())
        view[item.name] = value
    return canonical_json(view)


def full_rebuild(events):
    log = LogState(AUTHORITY)
    for raw in deepcopy(events):
        fold_record(log, raw)
    return log


class FlakyClient(JournalClient):
    """Fails a replay after yielding a bounded number of physical records."""

    def __init__(self):
        super().__init__()
        self.fail_after = None

    def replay_events(self, cursor=None):
        for index, event in enumerate(super().replay_events(cursor)):
            if self.fail_after is not None and index >= self.fail_after:
                raise PalaceError("upstream_unavailable", "Unavailable")
            yield event


class IncrementalReplayTests(unittest.TestCase):
    def setUp(self):
        self.directory = state_directory()
        self.addCleanup(self.directory.cleanup)
        self.client = FlakyClient()
        self.seed = LogState(AUTHORITY)
        self.client.events.append(epoch_raw(activate(self.seed), 0))
        self.seed_command(genesis())

    def seed_command(self, value, at=NOW):
        proposal = make_proposal(self.seed, value, at)
        event = epoch_raw(proposal, len(self.client.events) + 1)
        self.client.events.append(event)
        fold_record(self.seed, event)
        return proposal["event"]

    def authority(self):
        owner = authority_module.TaskAuthority(AUTHORITY, self.client, self.directory.name,
                                               clock=runtime_clock(), backoff=lambda _: None)
        self.addCleanup(owner.close)
        return owner.start()

    def send(self, owner, value):
        return owner.execute(value, expected_epoch=owner.epoch_id)

    def external(self, *values, log=None):
        """Append valid current-epoch proposals as another writer would."""
        log = deepcopy(self.client_log() if log is None else log)
        for value in values:
            self.client.append_event(make_proposal(log, value, NOW))
            fold_record(log, deepcopy(self.client.events[-1]))

    def client_log(self):
        return full_rebuild(self.client.events)

    def assert_error(self, code, action):
        with self.assertRaises(AuthorityError) as caught:
            action()
        self.assertEqual(caught.exception.code, code)

    def counted_folds(self):
        calls = []
        original = authority_module.fold_record

        def counting(log, raw):
            calls.append(raw["id"])
            return original(log, raw)

        patcher = patch.object(authority_module, "fold_record", counting)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_incremental_refresh_matches_full_rebuild_across_appends(self):
        owner = self.authority()
        folds = self.counted_folds()
        first = self.send(owner, create(10))["response"]["tasks"][0]
        second = self.send(owner, create(11))["response"]["tasks"][0]
        self.assertEqual(log_view(owner.log), log_view(full_rebuild(self.client.events)))
        self.send(owner, command(12, "add_dependency", source=first["id"], target=second["id"],
                                 edge_type="blocks", expected_source_version=1,
                                 expected_target_version=1))
        self.send(owner, command(13, "note", task_id=first["id"], expected_version=2,
                                 tag="progress", text="noted"))
        owner.refresh()
        self.assertEqual(log_view(owner.log), log_view(full_rebuild(self.client.events)))
        del folds[:]
        owner.refresh()
        owner.reconcile()
        self.assertEqual(folds, [])
        self.external(create(14))
        owner.refresh(verify_prefix=True)
        self.assertEqual(folds, [self.client.events[-1]["id"]])
        rebuilt = full_rebuild(self.client.events)
        self.assertEqual(log_view(owner.log), log_view(rebuilt))
        self.assertEqual(len(rebuilt.state.edges), 1)
        self.assertTrue(owner.health()["protocol"]["raw_hash"] == rebuilt.raw_hash)

    def test_changed_or_removed_verified_prefix_is_fenced_rollback(self):
        for change in ("edit_middle", "replace_last", "truncate"):
            with self.subTest(change=change):
                self.client.events = self.client.events[:2]
                owner = self.authority()
                for number in (20, 21, 22):
                    self.send(owner, create(number))
                saved = deepcopy(self.client.events)
                if change == "edit_middle":
                    self.client.events[2]["created_at"] = "2026-09-23T00:00:01Z"
                elif change == "replace_last":
                    self.client.events.pop()
                    self.external(create(23))
                else:
                    del self.client.events[-2:]
                sent = len(self.client.sent)
                self.assert_error("log_rollback", owner.refresh)
                self.client.events = saved
                self.assert_error("log_rollback", owner.refresh)
                self.assert_error("log_rollback", lambda: self.send(owner, create(24)))
                self.assertFalse(owner.snapshot()["fresh"])
                self.assertEqual(len(self.client.sent), sent)
                owner.close()

    def test_failed_suffix_fold_leaves_verified_state_untouched(self):
        owner = self.authority()
        self.send(owner, create(30))
        verified = log_view(owner.log)
        count = len(self.client.events)
        self.external(create(31), create(32))
        self.client.fail_after = count + 1
        self.assert_error("upstream_unavailable", owner.refresh)
        self.assertEqual(log_view(owner.log), verified)
        health = owner.health()
        self.assertFalse(health["fresh"])
        self.assertEqual(health["error"], {"code": "upstream_unavailable"})
        self.client.fail_after = None
        owner.refresh()
        self.assertEqual(log_view(owner.log), log_view(full_rebuild(self.client.events)))

        corrupt = deepcopy(self.client.events[-1])
        corrupt["id"], corrupt["from_agent"] = "evt-corrupt", "intruder"
        verified = log_view(owner.log)
        self.external(create(33))
        self.client.events.append(corrupt)
        self.assert_error("invariant_violation", owner.refresh)
        self.assertEqual(log_view(owner.log), verified)
        self.assertFalse(owner.snapshot()["fresh"])
        self.client.events.pop()
        self.assert_error("invariant_violation", owner.refresh)


class GrowingJournalBudgetTests(unittest.TestCase):
    """Refresh and one task operation stay bounded as the journal grows."""

    TASKS = 160
    NOTES = 140
    REFRESH_BUDGET = 0.5
    OPERATION_BUDGET = 1.0

    def test_noop_and_single_event_refresh_stay_within_budget(self):
        directory = state_directory()
        self.addCleanup(directory.cleanup)
        client = JournalClient()
        seed = LogState(AUTHORITY)
        client.events.append(epoch_raw(activate(seed), 0))

        def seed_command(value):
            proposal = make_proposal(seed, value, NOW)
            event = epoch_raw(proposal, len(client.events) + 1)
            client.events.append(event)
            fold_record(seed, event)
            return proposal["event"]

        seed_command(genesis())
        ids = [seed_command(create(100 + n))["tasks"][0]["id"] for n in range(self.TASKS)]
        for n in range(self.NOTES):
            seed_command(command(1000 + n, "note", task_id=ids[n], expected_version=1,
                                 tag="progress", text=f"note {n}"))
        owner = authority_module.TaskAuthority(AUTHORITY, client, directory.name,
                                               clock=runtime_clock(), backoff=lambda _: None)
        self.addCleanup(owner.close)
        started = time.perf_counter()
        owner.start()
        startup = time.perf_counter() - started

        started = time.perf_counter()
        owner.refresh()
        noop = time.perf_counter() - started
        client.append_event(make_proposal(owner.log, create(5000), NOW))
        started = time.perf_counter()
        owner.refresh()
        single = time.perf_counter() - started
        started = time.perf_counter()
        owner.execute(create(5001), expected_epoch=owner.epoch_id)
        operation = time.perf_counter() - started
        print(f"\ngrowing journal: {len(client.events)} events, {len(owner.state.tasks)} tasks; "
              f"startup {startup:.3f}s, no-op refresh {noop:.3f}s, "
              f"one-event refresh {single:.3f}s, create {operation:.3f}s")
        self.assertGreaterEqual(len(client.events), 300)
        self.assertEqual(log_view(owner.log), log_view(full_rebuild(client.events)))
        self.assertLess(noop, self.REFRESH_BUDGET)
        self.assertLess(single, self.REFRESH_BUDGET)
        self.assertLess(operation, self.OPERATION_BUDGET)


if __name__ == "__main__":
    unittest.main()
