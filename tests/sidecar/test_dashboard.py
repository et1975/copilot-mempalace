import io
import re
from collections import Counter
from types import SimpleNamespace

import pytest

from mempalace_tasks import cli, dashboard
from mempalace_tasks.client import TaskClientError
from mempalace_tasks.discovery import DiscoveryError
from mempalace_tasks.inspection import build_frame, run_inspection

from test_inspection import Client, Clock, row, snapshot


LABELS = ("ATTENTION", "IN PROGRESS", "BLOCKED")
VERIFIED = "2026-09-23 00:01:00 UTC"
LONG_ID = "tsk_1b462098-07b9-5c77-833c-b02ab46993f2"
GOAL_ID = "tsk_0f6c1a52-4b0e-5d6f-9a7b-3c2d1e0f9a8b"
DETAILS = "Details: mempalace-tasks show TASK_ID | Timeline: mempalace-tasks history TASK_ID"
CATEGORY = {
    "attention": {"status": "open", "needs_attention": True},
    "in progress": {},
    "blocked": {"status": "open", "blockers": ["prereq-id"]},
    "ready": {"status": "open", "ready": True},
    "closed": {"status": "closed"},
    "cancelled": {"status": "cancelled"},
}


def frame(rows, statuses, *, ready=0, attention=0, scope=None, cursor=None, **metadata):
    return build_frame("status", snapshot(
        rows=rows, next_cursor=cursor, summary={
            "total": sum(statuses.values()), "statuses": statuses,
            "ready": ready, "needs_attention": attention,
        }, **metadata,
    ), scope=scope)


def view_of(rows, *, extra=None, **options):
    statuses = Counter(task["status"] for task in rows) + Counter(extra or {})
    return frame(rows, dict(statuses), ready=sum(task["ready"] for task in rows),
                 attention=sum(task["needs_attention"] for task in rows), **options)


def child(task_id, goal_id, category, **changes):
    fields = {"title": f"Task {task_id}"} if category == "in progress" else {
        "title": f"Task {task_id}", "assignee": None, "reasons": []}
    return row(id=task_id, goal_id=goal_id, **{**fields, **CATEGORY[category], **changes})


def goal(goal_id, *categories, root=True, **root_changes):
    fields = {"kind": "epic", "status": "open", "title": f"Title {goal_id}",
              "assignee": None, "reasons": [], **root_changes}
    rows = [row(id=goal_id, goal_id=goal_id, **fields)] if root else []
    return rows + [child(f"{goal_id}-{i}", goal_id, category) for i, category in enumerate(categories)]


def interrupted(payload, age):
    return build_frame("status", payload, observation_age_seconds=age,
                       error={"code": "interrupted", "message": "Inspection interrupted."})


def listed(text):
    entries = []
    for line in text.splitlines():
        if line[:2] == "  " and line[2:15].strip() in LABELS:
            entries.append([line[2:15].strip(), None])
        elif line.startswith(" " * 17) and entries:
            entries[-1][1] = line.rsplit(" | ", 1)[-1].strip()
    return [tuple(entry) for entry in entries]


def titled(title, goal_id, width):
    return title + " " * (min(width, 100) - len(title) - len(goal_id)) + goal_id


def summaries(text):
    lines = text.splitlines()
    return [(lines[i - 1], line) for i, line in enumerate(lines)
            if re.match(r"  \d+ child(ren)?\b", line)]


HEADINGS = ("NEEDS ATTENTION", "IN PROGRESS", "READY", "WAITING")


def grouped(text):
    groups, pending = [], None
    for line in text.splitlines() + [""]:
        if line.startswith("    "):
            pending = line.rsplit(" | ", 1)[-1].strip()
            continue
        if pending:
            groups[-1][1].append(pending)
            pending = None
        if line in HEADINGS:
            groups.append((line, []))
    return groups


def projected(project, rows):
    return [{**task, "project": project} for task in rows]


def test_render_prioritizes_attention_without_implying_native_liveness():
    rows = [
        row(id="goal-id", goal_id="goal-id", kind="epic", status="open", assignee=None, reasons=[]),
        row(id="waiting-id", goal_id="goal-id", status="open", blockers=["ready-id"]),
        row(id="ready-id", goal_id="goal-id", status="open", ready=True, reasons=[]),
        row(id="managed-id", goal_id="goal-id"),
        row(id="native-id", goal_id="goal-id", coordination_mode="cooperative_native",
            needs_attention=True, assignee="old-owner",
            reasons=[{"code": "native_reconciliation_required"}]),
        row(id="expired-id", goal_id="goal-id", needs_attention=True,
            lease_expires_at="2026-09-23T00:00:00Z"),
        row(id="review-id", goal_id="goal-id", status="recovering", needs_attention=True,
            coordination_mode="cooperative_native", native={"review": {"status": "changes_requested"}}),
    ]
    text = dashboard.render_dashboard(frame(
        rows, {"open": 3, "in_progress": 3, "recovering": 1}, ready=1, attention=3,
    ), width=120)
    assert listed(text) == [
        ("ATTENTION", "native-id"), ("ATTENTION", "expired-id"), ("ATTENTION", "review-id"),
        ("IN PROGRESS", "managed-id"), ("BLOCKED", "waiting-id"),
    ]
    assert "Reconciliation required" in text and "old-owner" not in text
    assert "Review requested" in text and "Deadline reached" in text
    assert "Blocked by ready-id" in text and "checkpoint 20s ago" in text


def test_render_nests_listed_tasks_under_goal_summary():
    rows = [
        row(id="goal-1", goal_id="goal-1", kind="epic", title="Ship release", status="open",
            assignee=None, reasons=[]),
        row(id="waiting-id", goal_id="goal-1", title="Wait for release", status="open",
            blockers=["ready-id"], assignee=None, reasons=[]),
        row(id="ready-id", goal_id="goal-1", title="Ship it", status="open", ready=True,
            assignee=None, reasons=[]),
        row(id="review-id", goal_id="goal-1", title="Address review feedback", status="open",
            needs_attention=True, coordination_mode="cooperative_native",
            native={"review": {"status": "changes_requested"}}, assignee=None, reasons=[]),
        row(id="done-id", goal_id="goal-1", title="Done already", status="closed",
            assignee=None, reasons=[]),
    ]
    assert dashboard.render_dashboard(view_of(rows), width=80).splitlines() == [
        "All tasks" + " " * 64 + "CURRENT",
        "5 total, 0 in progress, 1 ready, 1 needs attention",
        f"Verified {VERIFIED}.",
        "",
        "Ship release" + " " * 62 + "goal-1",
        "  4 children: 1 attention, 1 blocked, 1 ready, 1 closed",
        "  ATTENTION    Address review feedback",
        "                 Review requested | review-id",
        "  BLOCKED      Wait for release",
        "                 Blocked by ready-id | waiting-id",
        "",
        "Showing 2 of 2 attention, in-progress and blocked tasks in the snapshot.",
        "Ready tasks: mempalace-tasks list --status open",
        DETAILS,
    ]


def test_render_orders_goals_by_most_urgent_open_child_then_server_order():
    rows = [
        *goal("ready-goal", "ready", "closed"),
        *goal("blocked-goal", "blocked", "ready"),
        *goal("done-goal", "closed", "cancelled"),
        *goal("busy-goal", "in progress", "blocked"),
        *goal("root-attention-goal", "blocked", needs_attention=True),
        *goal("busy-goal-2", "in progress"),
        *goal("child-attention-goal", "ready", "attention"),
    ]
    text = dashboard.render_dashboard(view_of(rows), width=100)
    assert [title for title, _ in summaries(text)] == [
        titled(f"Title {name}", name, 100) for name in (
            "root-attention-goal", "child-attention-goal", "busy-goal",
            "busy-goal-2", "blocked-goal", "ready-goal")
    ]
    assert "Title done-goal" not in text and "done-goal-0" not in text
    assert "1 goal with no open tasks." in text.splitlines()
    ids = [task_id for _, task_id in listed(text)]
    assert "ready-goal-0" not in ids and "blocked-goal-1" not in ids and "ready-goal-1" not in ids
    assert ids == ["root-attention-goal-0", "child-attention-goal-1", "busy-goal-0", "busy-goal-1",
                   "busy-goal-2-0", "blocked-goal-0"]


@pytest.mark.parametrize(("rows", "options", "summary"), [
    (goal("g", "closed", "ready", "blocked", "cancelled", "in progress", "attention", "in progress"), {},
     "  7 children: 1 attention, 2 in progress, 1 blocked, 1 ready, 1 closed, 1 cancelled"),
    (goal("g", "ready"), {}, "  1 child: 1 ready"),
    (goal("g", "blocked", "blocked", needs_attention=True), {},
     "  2 children: goal needs attention; 2 blocked"),
    (goal("g", "blocked", "blocked"), {"cursor": "next", "extra": {"closed": 5}},
     "  2 children: 2 blocked (captured rows)"),
    ([child("loose", None, "in progress")], {}, "  1 child: 1 in progress"),
])
def test_render_summarizes_children_by_status(rows, options, summary):
    text = dashboard.render_dashboard(view_of(rows, **options), width=120)
    assert [line for _, line in summaries(text)] == [summary]


@pytest.mark.parametrize(("rows", "title"), [
    (goal("g", "blocked", title="Ship \x1b[2J it"), titled("Ship \\x1b[2J it", "g", 80)),
    (goal("g", "blocked", root=False), "Goal g"),
    ([child("loose", None, "blocked")], "No goal"),
])
def test_render_titles_goals_from_root_id_or_no_goal(rows, title):
    text = dashboard.render_dashboard(view_of(rows), width=80)
    assert [heading for heading, _ in summaries(text)] == [title]
    assert "\x1b" not in text


def test_render_counts_goals_without_open_tasks_and_beyond_the_goal_cap():
    closed = [task for name in ("c1", "c2", "c3") for task in goal(name, "closed", status="closed")]
    rows = closed + [task for i in range(15) for task in goal(f"g{i:02}", "blocked")]
    text = dashboard.render_dashboard(view_of(rows), width=100)
    assert len(summaries(text)) == 12 and "Title g11" in text and "Title g12" not in text
    assert text.splitlines()[-5:] == [
        "",
        "Showing 12 of 15 attention, in-progress and blocked tasks in the snapshot.",
        "3 goals with no open tasks.",
        "3 more goals not shown.",
        DETAILS,
    ]

    lines = dashboard.render_dashboard(view_of(
        goal("c1", "cancelled") + [task for i in range(13) for task in goal(f"g{i:02}", "blocked")]
    ), width=100).splitlines()
    assert "1 goal with no open tasks." in lines and "1 more goal not shown." in lines


def test_render_caps_listed_tasks_across_goals_but_keeps_later_summaries():
    rows = (goal("a", *["blocked"] * 8) + goal("b", *["blocked"] * 4) + goal("c", "blocked", "blocked"))
    text = dashboard.render_dashboard(view_of(rows), width=100)
    ids = [task_id for _, task_id in listed(text)]
    assert len(ids) == 12 and ids[-1] == "b-3" and not any(i.startswith("c-") for i in ids)
    assert summaries(text)[-1] == (titled("Title c", "c", 100), "  2 children: 2 blocked")
    assert "Showing 12 of 14 attention, in-progress and blocked tasks in the snapshot." in text


@pytest.mark.parametrize(("ready", "hint"), [
    (True, 'Ready tasks: mempalace-tasks list --status open --goal "ship"'),
    (False, None),
])
def test_render_points_to_ready_tasks_only_when_captured(ready, hint):
    rows = goal("ship", "blocked", *(["ready"] if ready else []))
    lines = dashboard.render_dashboard(view_of(rows, scope={"goal_id": "ship"}), width=100).splitlines()
    assert [line for line in lines if line.startswith("Ready tasks:")] == ([hint] if hint else [])


@pytest.mark.parametrize(("width", "block"), [
    (100, ["  BLOCKED      Wait for release", f"                 Blocked by prereq-id | {LONG_ID}"]),
    (60, ["  BLOCKED      Wait for release", "                 Blocked by prereq-id",
          f"                 {LONG_ID}"]),
    (30, ["      Blocked by prereq-id", f"      {LONG_ID}"]),
])
def test_render_wraps_details_but_never_the_task_id(width, block):
    view = view_of([child(LONG_ID, None, "blocked", title="Wait for release")])
    assert "\n".join(block) in dashboard.render_dashboard(view, width=width)


def test_render_never_splits_goal_or_task_id_at_narrow_width():
    rows = goal(GOAL_ID, title="Ship") + [child(LONG_ID, GOAL_ID, "blocked", title="Publish")]
    lines = dashboard.render_dashboard(view_of(rows), width=30).splitlines()
    assert "  1 child: 1 blocked" in lines
    assert f"  {GOAL_ID}" in lines and f"      {LONG_ID}" in lines
    assert sum(GOAL_ID in line for line in lines) == sum(LONG_ID in line for line in lines) == 1


def test_render_places_goal_id_on_title_line_or_alone_under_long_title():
    for width in (100, 120):
        lines = dashboard.render_dashboard(view_of(goal(GOAL_ID, "blocked", title="Ship")),
                                           width=width).splitlines()
        assert "Ship" + " " * 56 + GOAL_ID in lines

    title = "Coordinate the quarterly release across teams"
    lines = dashboard.render_dashboard(view_of(goal("goal-7", "blocked", title=title)), width=40).splitlines()
    start = lines.index("Coordinate the quarterly release across")
    assert lines[start:start + 4] == ["Coordinate the quarterly release across", "  teams", "  goal-7",
                                      "  1 child: 1 blocked"]

    lines = dashboard.render_dashboard(view_of(goal("goal-7", "blocked", root=False)), width=100).splitlines()
    start = lines.index("Goal goal-7")
    assert lines[start + 1] == "  1 child: 1 blocked"
    assert sum("goal-7" in line.replace("goal-7-0", "") for line in lines) == 1


@pytest.mark.parametrize(("scope", "width", "header"), [
    (None, 120, "All tasks" + " " * 84 + "CURRENT"),
    ({"goal_id": "ship"}, 40, "Goal: ship" + " " * 23 + "CURRENT"),
    ({"project": "demo\n"}, 40, "Project: demo\\x0a" + " " * 16 + "CURRENT"),
    ({"goal_id": "ship", "project": "demo"}, 20, "Goal: ship, project: demo  CURRENT"),
])
def test_render_header_right_aligns_state_within_100_columns(scope, width, header):
    assert dashboard.render_dashboard(frame([], {}, scope=scope), width=width).splitlines()[0] == header


@pytest.mark.parametrize(("view", "freshness"), [
    (frame([], {}), f"Verified {VERIFIED}."),
    (frame([], {}, last_verified_at="2026-09-23T00:00:59.900+00:00"), "Verified 2026-09-23 00:00:59 UTC."),
    (interrupted(snapshot(), 2.46693),
     f"Watch stopped. Counts are from the last verified snapshot at {VERIFIED} (2.5s ago)."),
    (frame([], {}, fresh=False, reason="disconnected"),
     f"Connection lost. Counts are from the last verified snapshot at {VERIFIED}."),
    (frame([], {}, fresh=False, reason=None), f"Not current. Counts are from the last verified snapshot at {VERIFIED}."),
    (frame([], {}, fresh=False, reason="watch_budget_exhausted", last_verified_at=None),
     "Watch ended before the next read. Counts are from the last verified snapshot."),
    (frame([], {}, fresh=False, reason="custom_reason_code", last_verified_at=None),
     "Custom reason code. Counts are from the last verified snapshot."),
    (frame([], {}, fresh=False, reason="pinned_snapshot"),
     f"Historical snapshot; counts are not current. Verified {VERIFIED}."),
    (frame([], {}, fresh=False, reason="pinned_snapshot", last_verified_at=None),
     "Historical snapshot; counts are not current."),
])
def test_render_states_freshness_in_plain_language(view, freshness):
    assert dashboard.render_dashboard(view, width=120).splitlines()[2] == freshness


@pytest.mark.parametrize(("seconds", "age"), [(2.0, "2s"), (42.4, "42s"), (185, "3m 5s"), (3720, "1h 2m")])
def test_render_formats_observation_age_compactly(seconds, age):
    view = interrupted(snapshot(fresh=False, last_verified_at=None), seconds)
    assert dashboard.render_dashboard(view, width=120).splitlines()[2] == (
        f"Watch stopped. Counts are from the last verified snapshot ({age} ago).")


@pytest.mark.parametrize(("view", "lines"), [
    (build_frame("status", None, error={"code": "watch_budget_exhausted", "message": "No read started."}),
     ["Watch ended before the next read."]),
    (frame([row()], {"open": 2}), []),
])
def test_render_unverified_state_without_counts_or_rows(view, lines):
    assert dashboard.render_dashboard(view, width=76).splitlines() == [
        "All tasks" + " " * 52 + "OUTCOME UNKNOWN", *lines,
        "No verified task state. Check the configured Tasks service.",
    ]


@pytest.mark.parametrize("view", [
    frame([row(id="managed-id"), row(id="ready-id", status="open", ready=True, reasons=[])],
          {"in_progress": 1, "open": 1}, ready=1, scope={"goal_id": "ship"}),
    frame([row(id=f"task-{i:02}", status="open") for i in range(13)], {"open": 13}),
    frame([row(status="closed")], {"closed": 1, "in_progress": 1}, attention=1, cursor="next"),
    interrupted(snapshot(), 2.46693),
    frame([], {}, fresh=False, reason="pinned_snapshot"),
    build_frame("status", None, error={"code": "disconnected", "message": "gone"}),
])
def test_render_uses_ascii_only_chrome(view):
    assert dashboard.render_dashboard(view, width=40).isascii()


def test_render_distinguishes_partial_capture_from_empty_and_caps_rows():
    view = frame(
        [row(id=f"done-{i}", status="closed") for i in range(500)],
        {"closed": 500, "in_progress": 1, "recovering": 1}, attention=1,
        scope={"goal_id": "goal with spaces"}, cursor="continuation",
    )
    text = dashboard.render_dashboard(view, width=100)
    assert "502 total" in text and "1 needs attention" in text
    assert "Partial capture: 500 of 502" in text
    assert 'list --needs-attention --goal "goal with spaces"' in text
    assert 'list --status in_progress --goal "goal with spaces"' in text
    assert "No open tasks in verified scope" not in text

    text = dashboard.render_dashboard(frame(
        [row(id=f"task-{i:02}", status="open") for i in range(13)], {"open": 13},
    ), width=100)
    assert "Showing 12 of 13" in text
    assert "task-11" in text and "task-12" not in text


@pytest.mark.parametrize(("view", "expected"), [
    (frame([], {}), "No tasks in verified scope"),
    (frame([row(status="closed")], {"closed": 1}), "No open tasks in verified scope"),
    (build_frame("status", None), "No verified task state"),
    (frame([row()], {"open": 2}), "No verified task state"),
    (frame([], {}, fresh=False, reason="pinned_snapshot"), "HISTORICAL SNAPSHOT"),
])
def test_render_distinguishes_empty_terminal_and_unavailable(view, expected):
    assert expected in dashboard.render_dashboard(view, width=80)


def test_render_keeps_lookup_id_and_escapes_titles_without_inventing_timestamps():
    task_id = "task-abcdef0123456789-abcdef"
    view = frame([row(id=task_id, title="\x1b[2J\nunsafe\u202e", checkpoint=None)],
                 {"in_progress": 1}, fresh=False, reason="disconnected")
    text = dashboard.render_dashboard(view, width=30)
    assert "STALE" in text and task_id in text
    assert "\\x1b" in text and "\x1b" not in text and "\u202e" not in text
    assert "checkpoint " not in text


def test_render_defaults_to_goal_grouping():
    view = view_of(goal("g", "attention", "in progress", "blocked", "ready", "closed"))
    assert dashboard.render_dashboard(view, width=100) == dashboard.render_dashboard(
        view, width=100, group_by="goal")


@pytest.mark.parametrize(("rows", "groups", "shown"), [
    (goal("g", "attention", "in progress", "ready", "blocked", "closed")
     + goal("done", "closed", status="closed"),
     [("NEEDS ATTENTION", ["g-0"]), ("IN PROGRESS", ["g-1"]), ("READY", ["g-2"]),
      ("WAITING", ["g", "g-3"])],
     "Showing 5 of 5 open tasks in the snapshot."),
    (goal("g", "ready", "closed"), [("READY", ["g-0"]), ("WAITING", ["g"])],
     "Showing 2 of 2 open tasks in the snapshot."),
])
def test_render_status_view_groups_open_tasks_by_status(rows, groups, shown):
    text = dashboard.render_dashboard(view_of(rows), width=100, group_by="status")
    lines = text.splitlines()
    assert grouped(text) == groups
    assert all(lines[lines.index(heading) - 1] == "" for heading, _ in groups)
    assert lines[-3:] == ["", shown, DETAILS]
    assert "with no open tasks" not in text and "not shown" not in text
    assert "Ready tasks:" not in text


def test_render_status_view_caps_listed_tasks():
    rows = [child(f"t{i:02}", None, "blocked") for i in range(13)]
    text = dashboard.render_dashboard(view_of(rows), width=100, group_by="status")
    assert grouped(text) == [("WAITING", [f"t{i:02}" for i in range(12)])]
    assert "Showing 12 of 13 open tasks in the snapshot." in text.splitlines()


@pytest.mark.parametrize(("width", "block"), [
    (100, ["  Wait for release", f"    Blocked by prereq-id | {LONG_ID}"]),
    (30, ["  Wait for release", "    Blocked by prereq-id", f"    {LONG_ID}"]),
])
def test_render_status_view_never_wraps_the_task_id(width, block):
    view = view_of([child(LONG_ID, None, "blocked", title="Wait for release")])
    text = dashboard.render_dashboard(view, width=width, group_by="status")
    assert "\n".join(["WAITING", *block]) in text
    assert sum(LONG_ID in line for line in text.splitlines()) == 1


def test_render_project_view_groups_by_project_without_goal_roots():
    rows = (projected("alpha", goal("a", "blocked", "ready", needs_attention=True))
            + projected("beta", goal("b", "attention"))
            + [child("loose", None, "in progress", project=None)])
    text = dashboard.render_dashboard(view_of(rows), width=100, group_by="project")
    lines = text.splitlines()
    assert summaries(text) == [
        ("beta", "  1 child: 1 attention"),
        ("No project", "  1 child: 1 in progress"),
        ("alpha", "  2 children: 1 blocked, 1 ready"),
    ]
    assert [task_id for _, task_id in listed(text)] == ["b-0", "loose", "a-0"]
    assert "Showing 3 of 3 attention, in-progress and blocked tasks in the snapshot." in lines
    assert "Ready tasks: mempalace-tasks list --status open" in lines
    assert "with no open tasks" not in text


@pytest.mark.parametrize(("project", "title"), [
    ("demo\n", "demo\\x0a"), (None, "No project"), ("", "No project"),
])
def test_render_project_view_titles_projects(project, title):
    view = view_of([child("t", None, "blocked", project=project)])
    text = dashboard.render_dashboard(view, width=80, group_by="project")
    assert [heading for heading, _ in summaries(text)] == [title]


@pytest.mark.parametrize(("closed", "open_projects", "footer"), [
    (1, 14, ["1 project with no open tasks.", "2 more projects not shown."]),
    (2, 13, ["2 projects with no open tasks.", "1 more project not shown."]),
])
def test_render_project_view_counts_projects_in_footer(closed, open_projects, footer):
    rows = ([child(f"c{i}", None, "closed", project=f"closed-{i}") for i in range(closed)]
            + [child(f"p{i:02}", None, "blocked", project=f"p{i:02}") for i in range(open_projects)])
    lines = dashboard.render_dashboard(view_of(rows), width=100, group_by="project").splitlines()
    assert [heading for heading, _ in summaries("\n".join(lines))] == [f"p{i:02}" for i in range(12)]
    assert [line for line in lines if line in footer] == footer
    assert not any("goal" in line for line in lines)


def test_render_project_view_marks_partial_capture():
    view = view_of(projected("alpha", goal("g", "blocked", "blocked")), cursor="next", extra={"closed": 5})
    text = dashboard.render_dashboard(view, width=120, group_by="project")
    assert summaries(text) == [("alpha", "  2 children: 2 blocked (captured rows)")]


def test_dashboard_reads_only_one_scoped_snapshot(monkeypatch, capsys):
    task_client = Client(snapshot())
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "connect", lambda config, *, timeout: SimpleNamespace(url="local", token=None))
    monkeypatch.setattr(cli, "TaskServiceClient", lambda *args, **kwargs: task_client)
    assert cli.main(["dashboard", "--goal", "ship", "--project", "demo"]) == 0
    assert task_client.calls == [
        ("mptask_snapshot", {"limit": 500, "filters": {"project": "demo", "goal_id": "ship"}}, None)
    ]
    header = capsys.readouterr().out.splitlines()[0]
    assert header.startswith("Goal: ship, project: demo ") and header.endswith(" CURRENT")


def test_dashboard_reports_cold_unavailability_without_starting_owner(monkeypatch, capsys):
    def unavailable(config, *, timeout):
        raise DiscoveryError("owner_absent", "private endpoint details")

    def forbid(*args, **kwargs):
        pytest.fail("read-only dashboard attempted to start a writer")

    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "connect", unavailable)
    monkeypatch.setattr(cli, "start", forbid)
    assert cli.main(["dashboard"]) == 1
    result = capsys.readouterr()
    assert result.out.splitlines()[0].endswith(" OUTCOME UNKNOWN")
    assert "No verified task state" in result.out and " total, " not in result.out
    assert "private endpoint details" not in result.out + result.err


def test_dashboard_rejects_watch_only_options_before_connecting(monkeypatch, capsys):
    def forbid(*args, **kwargs):
        pytest.fail("invalid options should not connect")

    monkeypatch.setattr(cli, "load_config", forbid)
    assert cli.main(["dashboard", "--refresh", "2s"]) == 2
    assert "require --watch" in capsys.readouterr().err


def test_dashboard_watch_shares_bounded_reads_and_stale_recovery(monkeypatch, capsys):
    clock = Clock()
    task_client = Client(snapshot(), TaskClientError("disconnected", "gone"), snapshot(),
                         KeyboardInterrupt(), clock=clock, timeout=1)

    def timed_inspection(*args, **kwargs):
        return run_inspection(*args, **kwargs, monotonic=clock.monotonic, sleep=clock.sleep)

    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "connect", lambda config, *, timeout: SimpleNamespace(url="local", token=None))
    monkeypatch.setattr(cli, "TaskServiceClient", lambda *args, **kwargs: task_client)
    monkeypatch.setattr(cli, "run_inspection", timed_inspection)
    assert cli.main(["dashboard", "--watch", "--plain", "--goal", "ship", "--refresh", "2s",
                     "--duration", "9s", "--timeout", "1s"]) == 130
    result = capsys.readouterr().out
    headers = [line for line in result.splitlines() if line.startswith("Goal: ship ")]
    assert [header.split()[-1] for header in headers] == ["CURRENT", "STALE", "CURRENT", "STALE"]
    flat = " ".join(result.split())
    for reason in ("Connection lost", "Watch stopped"):
        assert f"{reason}. Counts are from the last verified snapshot at {VERIFIED} (2s ago)." in flat
    assert "\x1b" not in result
    assert task_client.calls == [
        ("mptask_snapshot", {"limit": 500, "filters": {"goal_id": "ship"}}, stamp)
        for stamp in (5000, 5002, 5004, 5006)
    ]


def connected(monkeypatch, task_client):
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: object())
    monkeypatch.setattr(cli, "connect", lambda config, *, timeout: SimpleNamespace(url="local", token=None))
    monkeypatch.setattr(cli, "TaskServiceClient", lambda *args, **kwargs: task_client)


@pytest.mark.parametrize(("options", "group_by"), [
    ([], "goal"), (["--group-by", "goal"], "goal"),
    (["--group-by", "status"], "status"), (["--group-by", "project"], "project"),
])
def test_dashboard_passes_group_by_with_one_scoped_snapshot(monkeypatch, capsys, options, group_by):
    task_client = Client(snapshot())
    seen = []

    def presenter(*args, **kwargs):
        seen.append(kwargs.get("group_by", "goal"))
        return dashboard.make_presenter(*args, **kwargs)

    connected(monkeypatch, task_client)
    monkeypatch.setattr(cli, "make_presenter", presenter)
    assert cli.main(["dashboard", "--goal", "ship", *options]) == 0
    assert seen == [group_by]
    assert task_client.calls == [("mptask_snapshot", {"limit": 500, "filters": {"goal_id": "ship"}}, None)]
    lines = capsys.readouterr().out.splitlines()
    assert ("IN PROGRESS" in lines) == (group_by == "status")
    assert ("demo" in lines) == (group_by == "project")


def test_dashboard_default_matches_explicit_goal_grouping(monkeypatch, capsys):
    outputs = []
    for options in ([], ["--group-by", "goal"]):
        connected(monkeypatch, Client(snapshot()))
        assert cli.main(["dashboard", *options]) == 0
        outputs.append(capsys.readouterr().out)
    assert outputs[0] == outputs[1]


def test_dashboard_rejects_unknown_group_by_before_connecting(monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("invalid options should not connect")

    monkeypatch.setattr(cli, "load_config", forbid)
    assert cli.main(["dashboard", "--group-by", "tree"]) == 2


def test_dashboard_watch_groups_by_status_as_plain_frames(monkeypatch, capsys):
    clock = Clock()
    task_client = Client(snapshot(), KeyboardInterrupt(), clock=clock, timeout=1)

    def timed_inspection(*args, **kwargs):
        return run_inspection(*args, **kwargs, monotonic=clock.monotonic, sleep=clock.sleep)

    connected(monkeypatch, task_client)
    monkeypatch.setattr(cli, "run_inspection", timed_inspection)
    assert cli.main(["dashboard", "--watch", "--plain", "--group-by", "status", "--refresh", "2s",
                     "--duration", "9s", "--timeout", "1s"]) == 130
    result = capsys.readouterr().out
    lines = result.splitlines()
    assert [line.split()[-1] for line in lines if line.startswith("All tasks ")] == ["CURRENT", "STALE"]
    assert lines.count("IN PROGRESS") == 2
    assert "\x1b" not in result
    assert len(task_client.calls) == 2


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.mark.parametrize(("live", "plain", "tty", "term", "redraw"), [
    (True, False, True, "xterm", True),
    (True, True, True, "xterm", False),
    (True, False, False, "xterm", False),
    (False, False, True, "xterm", False),
    (True, False, True, "dumb", False),
])
def test_presenter_only_redraws_on_supported_live_terminal(monkeypatch, live, plain, tty, term, redraw):
    monkeypatch.setattr(dashboard, "_windows_vt_enabled", lambda stdout: term != "dumb")
    monkeypatch.setenv("TERM", term)
    out = Terminal() if tty else io.StringIO()
    present = dashboard.make_presenter(out, live=live, plain=plain)
    view = frame([], {})
    present(view)
    present(view)
    text = out.getvalue()
    assert text.count("No tasks in verified scope") == 2
    assert ("\x1b" in text) == redraw
    assert text.endswith("\n")


@pytest.mark.parametrize("vt_enabled", [False, True])
def test_windows_presenter_respects_current_console_mode(monkeypatch, vt_enabled):
    monkeypatch.setattr(dashboard, "os", SimpleNamespace(
        name="nt", get_terminal_size=dashboard.os.get_terminal_size, environ={"TERM": "xterm"},
    ))
    monkeypatch.setattr(dashboard, "_windows_vt_enabled", lambda stdout: vt_enabled)
    out = Terminal()
    dashboard.make_presenter(out, live=True, plain=False)(frame([], {}))
    assert ("\x1b" in out.getvalue()) == vt_enabled
