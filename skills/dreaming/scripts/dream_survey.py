#!/usr/bin/env python3
"""One-shot read-only survey across all dreaming tasks and wings.

Instead of shelling out to ``dream_harvest.py`` once per (task, wing) — which
generates dozens of invocations — this driver runs every read-only harvest
in a single process by calling :func:`dream_harvest.main` in-process, then
aggregates the worklists into one report.

READ-ONLY: it never adopts. ``induce-rules`` candidates are written to a
temporary ontology and reported, never to the live ``<palace>/ontology.json``.

Usage::

    "$MPY" "$DREAM_SCRIPTS/dream_survey.py"
    "$MPY" "$DREAM_SCRIPTS/dream_survey.py" --palace ~/.mempalace/palace
    "$MPY" "$DREAM_SCRIPTS/dream_survey.py" --palace <p> --tasks merge,prune
    "$MPY" "$DREAM_SCRIPTS/dream_survey.py" --palace <p> --format json --out survey.json

Set MPY to the absolute path of a provisioned Python that imports mempalace,
and DREAM_SCRIPTS to the absolute dreaming scripts directory. Run from an
external session workspace so relative output paths stay outside the checkout.
"""
import argparse
import contextlib
import hashlib
import json
import os
import sys
import tempfile
import time
from urllib.parse import quote

import dream_harvest
import dream_ontology
import dream_palace

DEFAULT_TASKS = ["contradiction", "induce-rules", "pattern", "reflect", "merge", "prune", "procedural-review"]
PALACE_WIDE = {"contradiction", "induce-rules"}
WING_SCOPED = {"merge", "pattern", "reflect", "prune", "procedural-review"}


def _default_palace() -> str | None:
    config_path = os.environ.get("MEMPALACE_CONFIG") or os.path.expanduser("~/.mempalace/config.json")
    if not os.path.exists(config_path):
        return None
    try:
        with open(config_path, encoding="utf-8") as fh:
            palace_path = json.load(fh).get("palace_path")
    except (OSError, json.JSONDecodeError):
        return None
    return os.path.expanduser(palace_path) if palace_path else None


# --------------------------------------------------------------------------
# Pure aggregation (no palace access) — unit-tested in test_dream_survey.py
# --------------------------------------------------------------------------
def count(worklist: dict) -> int:
    return len((worklist or {}).get("items") or [])


def _snippet(text: str, width: int = 80) -> str:
    text = " ".join((text or "").split())
    return text[:width] + ("…" if len(text) > width else "")


def _example_for(kind: str, item: dict) -> dict:
    if kind == "procedural-review":
        return {"rule_id": item["rule_id"], "reasons": item["reasons"]}
    if kind == "merge":
        ev = item.get("evidence") or {}
        sims = ev.get("pair_sims") or []
        max_sim = max((p.get("sim", 0.0) for p in sims), default=None)
        members = item.get("members") or [{}]
        first = members[0] if members else {}
        return {
            "cluster_id": item.get("cluster_id"),
            "wing": first.get("wing"),
            "room": first.get("room"),
            "size": ev.get("size"),
            "max_sim": max_sim,
        }
    if kind == "contradiction":
        ev = item.get("evidence") or {}
        return {
            "subject": item.get("subject"),
            "predicate": item.get("predicate"),
            "objects": [c.get("object") for c in (item.get("candidates") or [])],
            "newest": ev.get("newest_object"),
        }
    if kind == "pattern":
        ev = item.get("evidence") or {}
        members = item.get("members") or [{}]
        return {
            "support": ev.get("support"),
            "support_ids": ev.get("support_ids"),
            "sample": _snippet((members[0] if members else {}).get("text", "")),
        }
    if kind == "reflect":
        members = item.get("members") or [{}]
        return {
            "reflect_kind": item.get("reflect_kind"),
            "coverage": item.get("coverage"),
            "score": item.get("score"),
            "sample": _snippet((members[0] if members else {}).get("text", "")),
        }
    if kind == "prune":
        sal = item.get("salience") or {}
        return {
            "id": item.get("id"),
            "wing": item.get("wing"),
            "room": item.get("room"),
            "topic": item.get("topic"),
            "v": sal.get("v"),
            "age_days": sal.get("age_days"),
            "kg_degree": sal.get("kg_degree"),
            "redundancy": sal.get("redundancy"),
        }
    return {"kind": item.get("kind")}


def examples(task: str, worklist: dict, n: int = 3) -> list:
    items = (worklist or {}).get("items") or []
    return [_example_for(task, item) for item in items[:n]]


def palace_task_summary(task: str, worklist: dict, n: int = 3) -> dict:
    return {"total": count(worklist), "examples": examples(task, worklist, n)}


def wing_task_summary(task: str, by_wing: dict, n: int = 3) -> dict:
    total = 0
    per_wing = {}
    collected = []
    for wing in sorted(by_wing):
        worklist = by_wing[wing]
        c = count(worklist)
        total += c
        if c:
            per_wing[wing] = c
            for ex in examples(task, worklist, n):
                ex = dict(ex)
                ex.setdefault("wing", wing)
                if not ex.get("wing"):
                    ex["wing"] = wing
                collected.append(ex)
    return {"total": total, "by_wing": per_wing, "examples": collected[:n]}


def rules_summary(rules: list) -> dict:
    rules = rules or []
    return {
        "total": len(rules),
        "rules": [
            {"id": r.get("id"), "family": r.get("family"), "enabled": r.get("enabled", False)}
            for r in rules
        ],
    }


def build_report(palace: str, wings: list, collected: dict, n: int = 3) -> dict:
    tasks = {}
    for task, data in collected.items():
        if task == "induce-rules":
            tasks[task] = rules_summary(data)
        elif task in PALACE_WIDE:
            tasks[task] = palace_task_summary(task, data, n)
        else:
            tasks[task] = wing_task_summary(task, data, n)
    return {"palace": palace, "wings": wings, "tasks": tasks}


def summarize_report(report: dict) -> str:
    lines = []
    lines.append(f"palace: {report.get('palace')}")
    lines.append(f"wings ({len(report.get('wings') or [])}): {', '.join(report.get('wings') or [])}")
    lines.append("")
    for failure in report.get("unverified", []):
        lines.append(f"UNVERIFIED {failure['scope']}: {failure['error']}")
    for task, summ in (report.get("tasks") or {}).items():
        total = summ.get("total", 0)
        header = f"[{task}] total={total}"
        if "by_wing" in summ and summ["by_wing"]:
            header += "  wings=" + ", ".join(f"{w}:{c}" for w, c in summ["by_wing"].items())
        lines.append(header)
        if task == "induce-rules":
            for r in summ.get("rules", []):
                lines.append(f"    - {r['family']:10} {r['id']}  enabled={r['enabled']}")
        else:
            for ex in summ.get("examples", []):
                lines.append("    - " + _format_example(task, ex))
    return "\n".join(lines)


def _format_example(task: str, ex: dict) -> str:
    if task == "merge":
        return f"{ex.get('wing')}/{ex.get('room')} size={ex.get('size')} max_sim={ex.get('max_sim')}"
    if task == "contradiction":
        return f"{ex.get('subject')} -{ex.get('predicate')}-> {ex.get('objects')} (newest={ex.get('newest')})"
    if task == "pattern":
        return f"support={ex.get('support')} :: {ex.get('sample')}"
    if task == "reflect":
        kind = ex.get("reflect_kind") or "cluster-seed"
        return (f"kind={kind} coverage={ex.get('coverage')} "
                f"score={ex.get('score')} :: {ex.get('sample')}")
    if task == "prune":
        return f"{ex.get('wing')}/{ex.get('room')} v={ex.get('v')} age={ex.get('age_days')}d :: {ex.get('id')}"
    return json.dumps(ex, ensure_ascii=False)


# --------------------------------------------------------------------------
# Orchestration (palace-facing) — validated by live smoke test
# --------------------------------------------------------------------------
def _run_main(argv: list, **inputs) -> None:
    """Keep progress on stderr; stdout is reserved for the survey report."""
    stream = sys.stderr

    class Progress:
        tail = ""

        def write(self, text):
            self.tail = (self.tail + text)[-2048:]
            return stream.write(text)

        def flush(self):
            stream.flush()

    with contextlib.redirect_stderr(Progress()) as progress:
        rc = dream_harvest.main(argv, **inputs)
    if rc != 0:
        raise RuntimeError(f"harvest returned {rc}: {progress.tail.strip()}")


def harvest(task: str, palace: str, wing: str | None = None, *, tau: float = 0.9,
            min_support: int = 2, v_min: float = 0.35, age_floor_days: int = 30,
            **inputs) -> dict:
    """Run a single read-only harvest and return its worklist dict."""
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "wl.json")
        argv = ["--palace", palace, "--task", task, "--out", out]
        if task == "procedural-review" and wing:
            argv += ["--wing", wing]
        elif task == "merge":
            argv += ["--tau", str(tau)]
            if wing:
                argv += ["--wing", wing]
        elif task == "pattern":
            argv += ["--min-support", str(min_support)]
            if wing:
                argv += ["--wing", wing]
        elif task == "reflect":
            # Constructive cluster path (no --source); recurrence/converge is
            # already covered by the pattern task. Bound clusters for a survey.
            argv += ["--max-candidates", "3"]
            inputs["survey_reflect"] = True
            if wing:
                argv += ["--wing", wing]
        elif task == "prune":
            argv += ["--v-min", str(v_min), "--age-floor-days", str(age_floor_days)]
            if wing:
                argv += ["--wing", wing]
        _run_main(argv, **inputs)
        with open(out, encoding="utf-8") as fh:
            return json.load(fh)


def induce(palace: str, min_support: int = 2) -> list:
    """Run induce-rules to a throwaway ontology and return the candidate rules."""
    with tempfile.TemporaryDirectory() as td:
        onto = os.path.join(td, "ontology.json")
        _run_main(["--palace", palace, "--task", "induce-rules",
                   "--min-support", str(min_support), "--ontology-out", onto])
        return dream_ontology.read_ontology_doc(onto).get("rules", [])


def _checkpoint(directory, name, key, resume, run):
    """Keep raw survey results separate from review files and decisions."""
    if not directory:
        return run(), False
    cache = os.path.join(directory, ".survey")
    os.makedirs(cache, exist_ok=True)
    path = os.path.join(cache, name)
    if resume:
        try:
            with open(path, encoding="utf-8") as fh:
                entry = json.load(fh)
            result = entry["result"]
            if entry["key"] == key and entry["digest"] == _digest([key, result]):
                return result, True
        except (OSError, ValueError, KeyError, TypeError):
            pass
    if os.path.exists(path):
        os.unlink(path)
    result = run()
    _dump(cache, name, {"key": key, "result": result, "digest": _digest([key, result])})
    return result, False


def _digest(result):
    return hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()


def _budget_reflections(by_wing):
    ranked = []
    for wing, wl in by_wing.items():
        for item in wl["items"]:
            ranked.append((wing, item))
        wl["items"] = []
    ranked.sort(key=lambda pair: (-pair[1]["score"], pair[0], pair[1]["seed_id"]))
    remaining = 50
    for wing, item in ranked:
        if not remaining:
            break
        if len(by_wing[wing]["items"]) < 3:
            by_wing[wing]["items"].append(item)
            remaining -= 1


def _scope_name(task, wing, room=None):
    parts = [quote(value, safe="").replace(".", "%2E") for value in (wing, room) if value is not None]
    return ".".join([task, *parts])


def _block_previous(directory, name, task):
    """Do not leave an old worklist actionable after a failed refresh."""
    path = os.path.join(directory, name)
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        previous = json.load(fh)
    if previous.get("status") == "blocked":
        return
    if task == "induce-rules":
        with open(os.path.join(directory, ".survey", name), encoding="utf-8") as fh:
            checkpoint = json.load(fh)
        if _digest([checkpoint["key"], previous]) != checkpoint["digest"]:
            raise ValueError("ontology candidates were edited; use a fresh worklists directory")
    if any(i.get("decision") is not None or i.get("draft") not in (None, {"premises": []})
           for i in previous.get("items", [])):
        raise ValueError("output contains review work; use a fresh worklists directory")
    _dump(directory, name, {"task": task, "status": "blocked",
                            "reason": "survey_incomplete", "items": []})


def survey(palace: str, wings: list | None = None, tasks: list | None = None, *,
           tau: float = 0.9, min_support: int = 2, v_min: float = 0.35,
           age_floor_days: int = 30, n: int = 3, worklists_dir: str | None = None,
           resume: bool = False) -> dict:
    palace = os.path.abspath(os.path.expanduser(palace))
    dream_palace.bind_palace(palace)
    tasks = tasks or list(DEFAULT_TASKS)
    if resume and not worklists_dir:
        raise ValueError("--resume requires --worklists-dir")
    if set(tasks) - set(DEFAULT_TASKS):
        raise ValueError("unknown survey task")
    collected, timings, unverified = {}, [], []
    review_wings = wings
    if wings is None:
        if "procedural-review" in tasks:
            from dream_procedural_review import list_wings
            from dream_procedural_store import store_for
            try:
                review_wings = list_wings(store_for(palace))
            except Exception as exc:
                review_wings = []
                unverified.append(dict(scope="procedural-review discovery", task="procedural-review",
                                       wing=None, error=str(exc)))
        if set(tasks) - {"procedural-review"}:
            try:
                wings = dream_palace.list_wings(palace)
            except Exception as exc:
                wings = []
                unverified.append(dict(scope="wing discovery", task=None, wing=None, error=str(exc)))
        else:
            wings = review_wings

    if worklists_dir:
        os.makedirs(worklists_dir, exist_ok=True)
    merge_outputs = {}
    if worklists_dir and "merge" in tasks:
        # A wing can cross the room-split threshold in either direction.
        cache = os.path.join(worklists_dir, ".survey")
        if os.path.isdir(cache):
            for name in os.listdir(cache):
                if name.startswith("merge.") and name.endswith(".json"):
                    wing_scope = ".".join(name.split(".", 2)[:2])
                    merge_outputs.setdefault(wing_scope, []).append(name)

    options = dict(tau=tau, min_support=min_support, v_min=v_min, age_floor_days=age_floor_days)
    snapshot = {}

    def once(name, read):
        # A failed full scan blocks dependent scopes, never authorizes an empty set.
        if name not in snapshot:
            try:
                snapshot[name] = read(palace)
            except Exception as exc:
                snapshot[name] = RuntimeError(f"{name} unavailable: {exc}")
        if isinstance(snapshot[name], Exception):
            raise RuntimeError(str(snapshot[name]))
        return snapshot[name]

    def scan(task, wing, room):
        if task == "induce-rules":
            return {"rules": induce(palace, min_support=min_support)}
        inputs = {}
        if task in {"merge", "prune"}:
            inputs["protected"] = once("protection", dream_harvest.live_protected_drawer_ids)
        if task == "merge":
            return dream_harvest.harvest_merge_worklist(palace, wing=wing, room=room, tau=tau, **inputs)
        if task == "prune":
            inputs["degrees"] = once("KG", dream_palace.kg_protection_degree)
        return harvest(task, palace, wing=wing, **options, **inputs)

    def unit(task, wing, room=None):
        scope = _scope_name(task, wing, room)
        name = scope + ".json"
        key = [1, os.path.realpath(palace), task, wing, room, options]
        start = time.monotonic()
        status = "unverified"
        try:
            output = os.path.join(worklists_dir, name) if worklists_dir else None
            if output:
                _block_previous(worklists_dir, name, task)
            wl, reused = _checkpoint(worklists_dir, name, key, resume, lambda: scan(task, wing, room))
            if worklists_dir and task != "reflect" and (wing is None or count(wl) or os.path.isfile(output)):
                _dump(worklists_dir, name, wl)
            status = "resumed" if reused else "ok"
            return wl
        except Exception as exc:
            unverified.append(dict(scope=scope, task=task, wing=wing, room=room, error=str(exc)))
            return None
        finally:
            elapsed = round(time.monotonic() - start, 3)
            timings.append(dict(scope=scope, seconds=elapsed, status=status))
            print(f"{scope}: {status} ({elapsed:.3f}s)", file=sys.stderr, flush=True)

    for task in tasks:
        if task == "induce-rules":
            collected[task] = (unit(task, None) or {}).get("rules", [])
        elif task in PALACE_WIDE:
            collected[task] = unit(task, None) or {}
        else:
            by_wing = {}
            for wing in review_wings if task == "procedural-review" else wings:
                if task == "merge":
                    try:
                        for name in merge_outputs.get(_scope_name(task, wing), []):
                            _block_previous(worklists_dir, name, task)
                        rooms = dream_palace.merge_survey_rooms(palace, wing)
                    except Exception as exc:
                        unverified.append(dict(scope=_scope_name(task, wing), task=task,
                                               wing=wing, room=None, error=str(exc)))
                        continue
                    # Only combine counts/examples. Adoption must re-harvest the original room.
                    by_wing[wing] = {"items": []}
                    for room in rooms:
                        wl = unit(task, wing, room)
                        if wl is not None:
                            by_wing[wing]["items"].extend(wl["items"])
                    continue
                wl = unit(task, wing)
                if wl is not None:
                    by_wing[wing] = wl
            if task == "reflect":
                _budget_reflections(by_wing)
                if worklists_dir:
                    for wing, wl in by_wing.items():
                        name = _scope_name(task, wing) + ".json"
                        if count(wl) or os.path.isfile(os.path.join(worklists_dir, name)):
                            _dump(worklists_dir, name, wl)
            collected[task] = by_wing

    return dict(build_report(palace, wings, collected, n=n), timings=timings, unverified=unverified)


def _dump(directory: str, name: str, obj) -> None:
    with tempfile.NamedTemporaryFile("w", dir=directory, encoding="utf-8", delete=False) as fh:
        try:
            json.dump(obj, fh, indent=2, ensure_ascii=False)
            fh.close()
            os.replace(fh.name, os.path.join(directory, name))
        finally:
            if os.path.exists(fh.name):
                os.unlink(fh.name)


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--palace", help="Path to the mempalace palace directory (default: mempalace config)")
    ap.add_argument("--tasks", default=",".join(DEFAULT_TASKS),
                    help=f"Comma-separated tasks (default: {','.join(DEFAULT_TASKS)})")
    ap.add_argument("--wings", default=None,
                    help="Comma-separated wings for wing-scoped tasks (default: all wings)")
    ap.add_argument("--tau", type=float, default=0.9, help="Merge cosine threshold (default 0.9)")
    ap.add_argument("--min-support", type=int, default=2,
                    help="Support for pattern themes / induced rules (default 2)")
    ap.add_argument("--v-min", type=float, default=0.35, help="Prune salience ceiling (default 0.35)")
    ap.add_argument("--age-floor-days", type=int, default=30, help="Prune age floor (default 30)")
    ap.add_argument("--examples", type=int, default=3, help="Max examples per task (default 3)")
    ap.add_argument("--worklists-dir", default=None,
                    help="Optional dir to dump non-empty worklists for later adjudication")
    ap.add_argument("--resume", action="store_true", help="Reuse successful matching survey checkpoints")
    ap.add_argument("--out", default=None, help="Write the full report JSON to this path")
    ap.add_argument("--format", choices=["summary", "json", "both"], default="summary",
                    help="Output format (default summary)")
    args = ap.parse_args(argv)
    if args.resume and not args.worklists_dir:
        ap.error("--resume requires --worklists-dir")

    tasks = [t.strip() for t in args.tasks.split(",") if t.strip()]
    wings = [w.strip() for w in args.wings.split(",") if w.strip()] if args.wings else None
    effective_palace = args.palace or _default_palace()
    if effective_palace is None:
        config_path = os.environ.get("MEMPALACE_CONFIG") or "~/.mempalace/config.json"
        print(f"error: no --palace given and {config_path} has no palace_path", file=sys.stderr)
        return 2

    report = survey(
        effective_palace, wings=wings, tasks=tasks, tau=args.tau,
        min_support=args.min_support, v_min=args.v_min,
        age_floor_days=args.age_floor_days, n=args.examples,
        worklists_dir=args.worklists_dir, resume=args.resume,
    )

    if args.out:
        _dump(os.path.dirname(os.path.abspath(args.out)) or ".", os.path.basename(args.out), report)

    if args.format in ("summary", "both"):
        print(summarize_report(report))
    if args.format in ("json", "both"):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if report["unverified"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
