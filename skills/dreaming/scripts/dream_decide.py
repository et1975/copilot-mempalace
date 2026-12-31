#!/usr/bin/env python3
"""dream_decide — stamp simple dreaming decisions or check review completeness."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from dream_metadata import strict_json


_ALLOWED_ACTIONS: dict[str, set[str]] = {
    "derive": {"materialize", "skip"},
    "prune": {"prune", "keep"},
    "merge": {"skip"},
    "contradiction": {"skip"},
    "pattern": {"skip"},
    "reflect": {"skip"},
    "procedural-review": {"skip"},
}

_MANUAL_ACTIONS = {
    "derive": {"reject_rule"},
    "merge": {"merge"},
    "contradiction": {"invalidate"},
    "pattern": {"surface"},
    "reflect": {"surface"},
    "procedural-review": {"holds", "weakened", "needs_review", "replace", "retire", "maturity"},
}

_MANUAL_ACTION_HINTS: dict[tuple[str, str], str] = {
    ("merge", "merge"): "merge requires manual text",
    ("merge", "materialize"): "merge requires manual text",
    ("pattern", "surface"): "pattern surface requires manual text",
    ("contradiction", "invalidate"): "contradiction invalidation requires a keep/invalidate selection",
}


def _csv_ids(value: str | None) -> set[str]:
    if not value:
        return set()
    return {part.strip() for part in value.split(",") if part.strip()}


def _task_from_worklist(worklist: dict[str, Any]) -> str:
    task = worklist.get("task")
    if task in _ALLOWED_ACTIONS:
        return task

    items = worklist.get("items") or []
    if items:
        kind = items[0].get("kind")
        if kind in _ALLOWED_ACTIONS:
            return kind

    if task == "contemplate":
        return "derive"
    return task or "merge"


def _item_id(task: str, item: dict[str, Any]) -> str:
    if task == "derive":
        return str(item["candidate_id"])
    if task == "prune":
        return str(item["id"])
    if task == "procedural-review":
        return str(item["rule_id"])
    for key in ("id", "candidate_id", "cluster_id", "seed_id"):
        if key in item:
            return str(item[key])
    raise KeyError(f"cannot determine id for {task} item")


def _validate_action(task: str, action: str) -> str | None:
    allowed = _ALLOWED_ACTIONS.get(task)
    if allowed is None:
        return f"unsupported dreaming task: {task}"
    if action in allowed:
        return None

    hint = _MANUAL_ACTION_HINTS.get((task, action))
    allowed_text = ", ".join(sorted(allowed))
    if hint:
        return f"{task} blanket decisions only support: {allowed_text}; requested: {action}. {hint}"
    return f"{task} blanket decisions only support: {allowed_text}; requested: {action}"


def _selected(item_id: str, only: set[str], except_ids: set[str]) -> bool:
    if only and item_id not in only:
        return False
    return item_id not in except_ids


def _nonblank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _decision(task: str, item: dict[str, Any]) -> Any:
    # Adoption also recognizes legacy derive actions on the item itself.
    if task == "derive" and item.get("decision") is None and "action" in item:
        return item
    return item.get("decision")


def _check_review(task: str, worklist: dict[str, Any]) -> int:
    """Account for decisions, leaving payload and evidence checks to adoption."""
    allowed = _ALLOWED_ACTIONS[task] | _MANUAL_ACTIONS.get(task, set())
    pending = skipped = decided = invalid = missing_reason = 0
    for item in worklist["items"]:
        decision = _decision(task, item)
        action = decision.get("action") if isinstance(decision, dict) else None
        if decision is None:
            pending += 1
        elif not isinstance(action, str) or action not in allowed:
            invalid += 1
        elif task == "procedural-review" and action == "skip" and decision != {"action": "skip"}:
            invalid += 1
        elif action == "skip":
            skipped += 1
            if task == "procedural-review":
                reason = worklist.get("skip_reasons", {}).get(item.get("rule_id"))
            else:
                reason = decision.get("reason")
            if not _nonblank(reason):
                missing_reason += 1
        else:
            decided += 1
    print(f"decide: task={task} total={len(worklist['items'])} decided={decided} "
          f"skipped={skipped} pending={pending} invalid={invalid} missing_reason={missing_reason}",
          file=sys.stderr)
    return 1 if pending or invalid or missing_reason else 0


def _stamp(worklist: dict[str, Any], task: str, item: dict[str, Any], item_id: str,
           action: str, reason: str | None) -> bool:
    decision = _decision(task, item)
    new = decision is None
    if new:
        decision = item["decision"] = {"action": action}
    elif not (reason and action == "skip" and isinstance(decision, dict) and decision.get("action") == action):
        return False
    if reason:
        # Procedural adoption requires the exact {"action": "skip"} object.
        if task == "procedural-review":
            target, key = worklist.setdefault("skip_reasons", {}), item_id
        else:
            target, key = decision, "reason"
        if _nonblank(target.get(key)):
            return new
        target[key] = reason
    return True


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--worklist", required=True, help="Input worklist JSON path")
    ap.add_argument("--out", help="Output decisions JSON path (required unless checking)")
    ap.add_argument("--check", action="store_true", help="Check all actions and skip reasons without writing")
    ap.add_argument("--all", dest="all_action", metavar="ACTION", help="Apply ACTION to every undecided item")
    ap.add_argument("--only", help="Comma-separated item ids; missing ids or conflicting decisions abort the edit")
    ap.add_argument("--except", dest="except_ids", help="Comma-separated item ids to exclude")
    ap.add_argument("--action", help="Action to apply to the --only subset")
    ap.add_argument("--reason", help="Decision rationale (required for skips to pass --check)")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)

    if args.all_action and args.action:
        print("decide: use either --all ACTION or --action ACTION, not both", file=sys.stderr)
        return 2
    if args.action and not args.only:
        print("decide: --action requires --only", file=sys.stderr)
        return 2
    action = args.all_action or args.action
    if args.check and (action or args.only or args.except_ids or args.out or args.reason is not None):
        print("decide: use --check with --worklist alone", file=sys.stderr)
        return 2
    if args.reason is not None and not _nonblank(args.reason):
        print("decide: --reason must not be blank", file=sys.stderr)
        return 2
    if not args.check and not (action and args.out):
        print("decide: specify --check or --out with --all ACTION or --only IDS --action ACTION", file=sys.stderr)
        return 2

    try:
        with open(args.worklist, encoding="utf-8") as fh:
            worklist = strict_json(fh.read())
    except (OSError, ValueError) as exc:
        print(f"decide: {exc}", file=sys.stderr)
        return 2
    if (not isinstance(worklist, dict) or worklist.get("status") == "blocked"
            or not isinstance(worklist.get("items"), list)
            or not isinstance(worklist.get("task", ""), str)
            or not all(isinstance(i, dict) and isinstance(i.get("kind", ""), str)
                       for i in worklist["items"])):
        print("decide: blocked or malformed worklist", file=sys.stderr)
        return 2

    task = _task_from_worklist(worklist)
    kinds = {"pattern", "reflect"} if task in ("pattern", "reflect") else {task}
    if any(i.get("kind", task) not in kinds for i in worklist["items"]):
        print("decide: item kind does not match the worklist task", file=sys.stderr)
        return 2
    if task == "procedural-review" and (
            not isinstance(worklist.get("skip_reasons", {}), dict)
            or not all(_nonblank(i.get("rule_id")) for i in worklist["items"])):
        print("decide: procedural review requires rule IDs and a skip_reasons map if present", file=sys.stderr)
        return 2
    if args.check:
        if task not in _ALLOWED_ACTIONS:
            print(f"decide: unsupported dreaming task: {task}", file=sys.stderr)
            return 2
        return _check_review(task, worklist)
    error = _validate_action(task, action)
    if error:
        print(f"decide: {error}", file=sys.stderr)
        return 2

    only = _csv_ids(args.only)
    except_ids = _csv_ids(args.except_ids)
    if (args.only is not None and not only) or (args.except_ids is not None and not except_ids):
        print("decide: --only and --except require nonblank ids", file=sys.stderr)
        return 2
    if only & except_ids:
        print("decide: --only and --except must not overlap", file=sys.stderr)
        return 2
    unmatched = only | except_ids
    items = worklist["items"]
    applied = 0
    for item in items:
        try:
            item_id = _item_id(task, item)
        except KeyError as exc:
            print(f"decide: missing item identifier: {exc}", file=sys.stderr)
            return 2
        unmatched.discard(item_id)
        if not _selected(item_id, only, except_ids):
            continue
        prior = _decision(task, item)
        if only and prior is not None and (not isinstance(prior, dict) or prior.get("action") != action):
            print(f"decide: {item_id} has a decision conflicting with {action}", file=sys.stderr)
            return 2
        if _stamp(worklist, task, item, item_id, action, args.reason):
            applied += 1
    if unmatched:
        print(f"decide: unknown item ids: {', '.join(sorted(unmatched))}", file=sys.stderr)
        return 2

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(worklist, fh, indent=2, ensure_ascii=False)
        fh.write("\n")

    print(f"decide: task={task} action={action} applied={applied}/{len(items)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
