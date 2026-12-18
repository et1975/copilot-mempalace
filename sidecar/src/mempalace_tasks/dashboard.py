"""Compact, read-only presentation of validated inspection frames."""

from datetime import datetime, timezone
import math
import os
import re
import textwrap
from typing import Callable

from .inspection import escape_text


_TERMINAL = {"closed", "cancelled"}
_CATEGORIES = ("attention", "in progress", "blocked", "ready", "closed", "cancelled")
_LISTED = {"attention": "ATTENTION", "in progress": "IN PROGRESS", "blocked": "BLOCKED"}
_STATUS_HEADINGS = {"attention": "NEEDS ATTENTION", "in progress": "IN PROGRESS",
                    "ready": "READY", "waiting": "WAITING"}
GROUP_BY = ("goal", "status", "project")
_MAX_GOALS = _MAX_TASKS = 12
_SCOPE_OPTIONS = (("goal_id", "--goal"), ("project", "--project"))
_REASONS = {
    "interrupted": "Watch stopped",
    "disconnected": "Connection lost",
    "watch_budget_exhausted": "Watch ended before the next read",
    "watch_deadline_exceeded": "Read took longer than the watch duration",
    "timeout": "Request timed out",
    "endpoint_unavailable": "Tasks service unavailable",
    "transport_error": "Could not reach the Tasks service",
    "connection_failed": "Could not connect to the Tasks service",
    "not_ready": "Tasks service not ready",
}


def _scope_hint(scope):
    options = []
    for key, option in _SCOPE_OPTIONS:
        if key in scope:
            value = scope[key]
            if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_. -]*", value):
                options.append(f' {option} "{value}"')
            else:
                options.append(f" {option} YOUR_{key.upper()}")
    return "".join(options)


def _category(task):
    if task["needs_attention"]:
        return "attention"
    if task["status"] == "in_progress":
        return "in progress"
    if task["status"] in _TERMINAL:
        return task["status"]
    return "ready" if task["ready"] else "blocked"


def _plural(count, noun, plural):
    return f"{count} {noun if count == 1 else plural}"


def _with_id(text, identifier, width, indent):
    """Lay out ``text | identifier``; the ID moves to its own line rather than wrap or split."""
    if not text:
        return [indent + identifier]
    if len(indent) + len(text) + 3 + len(identifier) <= width:
        return [f"{indent}{text} | {identifier}"]
    return [*_wrap(text, width, indent), indent + identifier]


def _is_root(task):
    return task.get("goal_id") is not None and task["id"] == task["goal_id"]


def _groups(rows, views, group_by):
    """Group rows by goal (roots become the group header) or by project (roots are omitted)."""
    groups = {}
    for task, view in zip(rows, views):
        if group_by == "project":
            if _is_root(task):
                continue
            key = task.get("project") or None
        else:
            key = task.get("goal_id")
        group = groups.setdefault(key, {"id": key, "root": None, "children": []})
        if _is_root(task):
            group["root"] = task
        else:
            group["children"].append((_category(task), task, view))
    return list(groups.values())


def _goal_rank(goal):
    present = {category for category, _, _ in goal["children"]}
    if goal["root"] is not None and goal["root"]["needs_attention"]:
        present.add("attention")
    for rank, category in enumerate(("attention", "in progress", "blocked", "ready")):
        if category in present:
            return rank
    return None


def _goal_lines(goal, width, partial, group_by):
    if group_by == "project":
        title = "No project" if goal["id"] is None else escape_text(goal["id"])
    elif goal["id"] is None:
        title = "No goal"
    elif goal["root"] is not None:
        title = escape_text(goal["root"]["title"])
    else:
        title = f"Goal {escape_text(goal['id'])}"
    goal_id = None if goal["id"] is None or goal["root"] is None else escape_text(goal["id"])
    span = min(width, 100)
    if goal_id is not None and len(title) + 2 + len(goal_id) <= span:
        lines = [title + " " * (span - len(title) - len(goal_id)) + goal_id]
    else:
        lines = textwrap.wrap(title, width=width, subsequent_indent="  ",
                              break_long_words=False, break_on_hyphens=False) or [title]
        if goal_id is not None:
            lines.append(f"  {goal_id}")
    counts = {category: 0 for category in _CATEGORIES}
    for category, _, _ in goal["children"]:
        counts[category] += 1
    summary = _plural(len(goal["children"]), "child", "children")
    parts = [f"{counts[category]} {category}" for category in _CATEGORIES if counts[category]]
    attention = goal["root"] is not None and goal["root"]["needs_attention"]
    if attention:
        parts.insert(0, "goal needs attention")
    if parts:
        summary += ": " + parts[0] + "".join(
            ("; " if index == 1 and attention else ", ") + part for index, part in enumerate(parts[1:], 1))
    if partial:
        summary += " (captured rows)"
    return [*lines, *_wrap(summary, width, "  ")]


def _task_lines(category, task, view, width, current):
    narrow = width < 50
    label = f"  {_LISTED[category]:<13}"
    title = escape_text(task["title"])
    lines = textwrap.wrap(title, width=width, initial_indent=label,
                          subsequent_indent=" " * (4 if narrow else 15),
                          break_long_words=False, break_on_hyphens=False) or [label.rstrip()]
    indent = " " * (6 if narrow else 17)
    return [*lines, *_with_id(_details(task, view, current), escape_text(task["id"]), width, indent)]


def _status_bucket(task):
    if task["needs_attention"]:
        return "attention"
    if task["status"] == "in_progress":
        return "in progress"
    return "ready" if task["ready"] else "waiting"


def _status_task_lines(task, view, width, current):
    title = textwrap.wrap(escape_text(task["title"]), width=width, initial_indent="  ",
                          subsequent_indent="  ", break_long_words=False,
                          break_on_hyphens=False) or ["  "]
    return [*title, *_with_id(_details(task, view, current), escape_text(task["id"]), width, "    ")]


def _wrap(text, width, indent):
    return textwrap.wrap(text, width=width, initial_indent=indent, subsequent_indent=indent,
                         break_long_words=False, break_on_hyphens=False)


def _reason(reason):
    if isinstance(reason, str) and reason in _REASONS:
        return _REASONS[reason]
    text = escape_text(reason).replace("_", " ")
    return text[:1].upper() + text[1:]


def _time(value):
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            raise ValueError(value)
        instant = instant.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        return escape_text(value)
    return instant.isoformat(" ", "seconds") + " UTC"


def _age(seconds):
    if seconds < 10:
        return f"{seconds:.1f}".removesuffix(".0") + "s"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60}m"


def _freshness(display):
    verified, age = display["last_verified_at"], display["observation_age_seconds"]
    if display["current"]:
        return f"Verified {_time(verified)}."
    if display["state"] == "HISTORICAL SNAPSHOT":
        return "Historical snapshot; counts are not current." + (
            f" Verified {_time(verified)}." if verified else "")
    reason = display["reason"]
    text = ("Not current" if reason in (None, "") else _reason(reason)) + (
        ". Counts are from the last verified snapshot")
    if verified:
        text += f" at {_time(verified)}"
    if isinstance(age, (int, float)) and math.isfinite(age):
        text += f" ({_age(age)} ago)"
    return text + "."


def _details(task, view, current):
    reasons = [reason["code"] for reason in task["reasons"]]
    native = task.get("native")
    review = native.get("review") if isinstance(native, dict) else None
    details = []
    if "native_reconciliation_required" in reasons:
        details.append("Reconciliation required")
    if isinstance(review, dict) and review.get("status") == "changes_requested":
        details.append("Review requested")
    if task.get("coordination_mode") != "cooperative_native" and view["pending_expiry"]:
        details.append("Deadline reached" if current else "Deadline reached at capture")
    if task["blockers"]:
        details.append("Blocked by " + ", ".join(escape_text(blocker) for blocker in task["blockers"]))
    if not details and task["status"] in {"recovering", "quarantined"}:
        details.append(task["status"].capitalize())
    if not details and not task["ready"]:
        details.extend(escape_text(reason).replace("_", " ").capitalize()
                       for reason in reasons if reason not in {"assigned", "in_progress"})
    if isinstance(task.get("assignee"), str) and "native_reconciliation_required" not in reasons:
        details.append("recorded owner " + escape_text(task["assignee"]))
    if task["status"] == "in_progress" and view["progress_age_seconds"] is not None:
        age = view["progress_age_seconds"]
        details.append(f"checkpoint {age:g}s ago" if current else f"checkpoint age at capture {age:g}s")
    return "; ".join(details)


def render_dashboard(frame: dict, *, width: int, group_by: str = "goal") -> str:
    display = frame["display"]
    width = max(16, width)
    scope, state = display["scope"], display["state"]
    label = ", ".join(f"{key.removesuffix('_id')}: {escape_text(scope[key])}"
                      for key, _ in _SCOPE_OPTIONS if key in scope)
    label = label[:1].upper() + label[1:] if label else "All tasks"
    lines = [label + " " * max(2, min(width, 100) - len(label) - len(state)) + state]
    if not display["data_valid"]:
        if display["reason"] not in (None, ""):
            lines.extend(_wrap(f"{_reason(display['reason'])}.", width, ""))
        return "\n".join([*lines, "No verified task state. Check the configured Tasks service."])

    data = frame["data"]
    summary, rows = data["summary"], data["rows"]
    active = summary["statuses"].get("in_progress", 0)
    lines.append(f"{summary['total']} total, {active} in progress, "
                 f"{summary['ready']} ready, {summary['needs_attention']} needs attention")
    lines.extend(_wrap(_freshness(display), width, ""))
    partial = data["next_cursor"] is not None
    footer = []
    if partial:
        footer.append(f"Partial capture: {len(rows)} of {summary['total']} tasks in scope.")
    if group_by == "status":
        open_tasks = [(task, view) for task, view in zip(rows, display["tasks"])
                      if task["status"] not in _TERMINAL]
        ordered = sorted(open_tasks, key=lambda item: list(_STATUS_HEADINGS).index(_status_bucket(item[0])))
        listed = [task for task, _ in ordered[:_MAX_TASKS]]
        heading = None
        for task, view in ordered[:_MAX_TASKS]:
            if _status_bucket(task) != heading:
                heading = _status_bucket(task)
                lines.extend(("", _STATUS_HEADINGS[heading]))
            lines.extend(_status_task_lines(task, view, width, display["current"]))
        if open_tasks:
            footer.append(f"Showing {len(listed)} of {len(open_tasks)} open tasks in the snapshot.")
        has_open, has_ready = bool(open_tasks), False
    else:
        noun = ("project", "projects") if group_by == "project" else ("goal", "goals")
        goals = _groups(rows, display["tasks"], group_by)
        ranked = sorted(((rank, index, goal) for index, goal in enumerate(goals)
                         if (rank := _goal_rank(goal)) is not None), key=lambda item: item[:2])
        shown = [goal for _, _, goal in ranked[:_MAX_GOALS]]
        listable = sum(category in _LISTED for goal in goals for category, _, _ in goal["children"])
        listed = []
        for goal in shown:
            lines.extend(("", *_goal_lines(goal, width, partial, group_by)))
            tasks = sorted((item for item in goal["children"] if item[0] in _LISTED),
                           key=lambda item: list(_LISTED).index(item[0]))
            for category, task, view in tasks[:_MAX_TASKS - len(listed)]:
                lines.extend(_task_lines(category, task, view, width, display["current"]))
                listed.append(task)
        if listable:
            footer.append(f"Showing {len(listed)} of {listable} attention, in-progress and blocked "
                          "tasks in the snapshot.")
        closed_goals = len(goals) - len(ranked)
        if closed_goals:
            footer.append(_plural(closed_goals, *noun) + " with no open tasks.")
        if len(ranked) > len(shown):
            footer.append(_plural(len(ranked) - len(shown), f"more {noun[0]}", f"more {noun[1]}")
                          + " not shown.")
        has_open = any(category not in _TERMINAL for goal in goals for category, _, _ in goal["children"])
        has_ready = any(category == "ready" for goal in goals for category, _, _ in goal["children"])
    if not partial and display["current"] and not has_open:
        footer.append("No open tasks in verified scope." if summary["total"] else "No tasks in verified scope.")
    options = _scope_hint(scope)
    if sum(task["needs_attention"] for task in listed) < summary["needs_attention"]:
        footer.append(f"More attention items: mempalace-tasks list --needs-attention{options}")
    if sum(task["status"] == "in_progress" for task in listed) < active:
        footer.append(f"More in progress: mempalace-tasks list --status in_progress{options}")
    if has_ready:
        footer.append(f"Ready tasks: mempalace-tasks list --status open{options}")
    if listed:
        footer.append("Details: mempalace-tasks show TASK_ID | Timeline: mempalace-tasks history TASK_ID")
    if footer:
        lines.extend(("", *footer))
    return "\n".join(lines)


def _windows_vt_enabled(stdout):
    import ctypes
    from ctypes import wintypes
    import msvcrt

    try:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(stdout.fileno()))
        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode))
                    and mode.value & 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
    except (AttributeError, OSError, ValueError):
        return False


def make_presenter(stdout, *, live: bool, plain: bool, group_by: str = "goal") -> Callable[[dict], None]:
    redraw = live and not plain and stdout.isatty() and (
        _windows_vt_enabled(stdout) if os.name == "nt"
        else os.environ.get("TERM", "") not in {"", "dumb"}
    )
    shown = False

    def present(frame):
        nonlocal shown
        try:
            width = os.get_terminal_size(stdout.fileno()).columns
        except (AttributeError, OSError, ValueError):
            width = 100
        prefix = "\x1b[H\x1b[2J" if redraw else ("\n" if shown else "")
        stdout.write(prefix + render_dashboard(frame, width=width, group_by=group_by) + "\n")
        stdout.flush()
        shown = True

    return present
