# MemPalace-first reflex

Two hard rules every turn. Full details in copilot-instructions.md "Memory (MemPalace)".

## Read first
Before any of these, call `mempalace_search` once:
- `fetch_webpage`, `open_browser_page`, `read_page`, `github_repo`, `github_text_search`
- `semantic_search`, second-or-later `grep_search`/`file_search` on same topic, `Explore` subagents
- Broad terminal probes (`find`, `grep -r`, `ls -R`, `locate`, package-manager queries)

If palace answers, skip the external call. Skip the palace call only for: pure syntax Q&A, single trivial edits, or user said "don't check memory".

**Query craft:** name the entity (file path, symbol, error string), not the category ("skill", "fact", "pattern"). Always set `wing=` when the project is obvious. Use `max_distance≈0.5` for "is there a drawer about X"; leave default for exploratory. Keep queries ≤ ~8 tokens.

## Save every new fact
Triggers (any one → save before ending turn): verified project fact, debug root cause + fix, decision with rationale (with origin), user preference, workflow that worked after friction, gotcha/edge case, cross-project link, atomic `X relation Y` triple.

Start drawers with `Origin: user|agent|observed · Approval: <ref>|none`; set `added_by`. Unapproved agent designs → `proposals` room.

Flow: `mempalace_check_duplicate` → `mempalace_add_drawer` (+ `mempalace_kg_add` if atomic) → one-line confirmation. Write tools are deferred — tool-search each one's schema before its first call rather than guessing params.

## End-of-turn (non-trivial turns)
One-line `mempalace_diary_write`:
```
session: <topic>
recalled: <query> -> <N hits, useful?>   (or "none — lapse")
saved: <wing/room, one-line summary>   (or "none")
```
