# Dreaming pipeline — contract & reference

Design basis for the dreaming scripts. Filed in the palace under wing
`copilot-mempalace`, room `dreaming` / `api`; summarised here for offline use.

For command examples, set `MPY` to the absolute path of the existing MemPalace
Python interpreter and `DREAM_SCRIPTS` to the absolute path of the dreaming
skill's `scripts/` directory. Use the provisioned interpreter, not a parsed
launcher shebang. Run from the external session workspace so relative artifacts
remain outside the checkout and installed skill.

## Native MemPalace requirements

Dreaming depends on **two unmerged upstream PRs**. Run the scripts and hub
from the same combined build, not the official 3.13.0 package.

| Required change | Consumer |
|---|---|
| [MemPalace/mempalace#1950](https://github.com/MemPalace/mempalace/pull/1950) | Prune uses `mempalace.dynamics.drawer_salience` on each physical drawer's metadata. |
| [MemPalace/mempalace#1951](https://github.com/MemPalace/mempalace/pull/1951) | Merge harvest and verification call `mempalace_find_duplicates` for logical groups and pair distances. |

Check that the hub advertises `mempalace_drawer_salience` and
`mempalace_find_duplicates`. A version string alone cannot establish this.
Use the running hub for harvest and standalone verification. For destructive
adoption follow the [exclusive maintenance procedure](procedural.md#storage-and-support-boundary):
the leased writer verifies against the updated palace, not the earlier
protection snapshot.

If a native scan fails, harvest writes a **blocked** worklist (exit 2).
Unavailable procedural protection blocks harvest with exit 3. Neither is an
empty successful scan. Resolve the cause and re-harvest; do not adopt a
blocked worklist.

The survey reports failed scopes in `unverified`, times each harvest, and
continues with independent scopes. `--worklists-dir DIR` keeps private raw
checkpoints in `DIR/.survey/`; `--resume` reuses matching successful scans
for the same palace, scope and parameters. Use a new directory for a fresh
survey. Protection IDs and prune KG degrees are read once as needed per
survey, not cached across runs. A saved result is not deletion authority.

For each reviewed worklist save a separate decisions file. Record a reason
for every skip; check `dream_decide.py --worklist decisions.json --check`.
An unfinished item remains pending. Unattended merge/prune runs queue approved
decisions with `dream_adopt.py --palace "$PALACE" --decisions decisions.json
--queue pending.json` rather than deleting. Under exclusive attended maintenance,
review the queued file, then use it as `--decisions` with the original palace.
Adoption repeats live checks. Re-review drift; do not force a stale decision.

## Layered responsibilities

- **Substrate — mempalace** (passive): stores drawers + embeddings + KG; serves
  read (`get_collection`) and write (MCP tool handlers). No cognition.
- **Mechanics — Python scripts**: `dream_lib.py` (pure core), `dream_palace.py`
  (mempalace adapter), `dream_harvest.py`, `dream_adopt.py`.
- **Cognition — the dreaming skill**: the agent, in its own fresh context.

Ordinary drawers, diary entries and KG facts may cite tracked tasks as supporting
evidence, but the reserved task logstream and its sidecar reducer own task state.
Consolidation must not claim/release/complete work or infer current ownership or
readiness from those memories. Preserve source task/event IDs when retaining
evidence and use the sidecar for current state. The task projection pipeline and
its rebuild command were removed; dreaming does not recreate task projections.

## The dream as a function

`Δ : (M_in, S, θ) ↦ M_out`, with `M_in` immutable. The store `M` includes
logical drawers in a wing/room and the palace-local temporal KG.
This is a reasoning model, not a transactional snapshot guarantee. Legacy
collection opening/KG premise loading may initialize or reconcile storage;
ontology proposal commands explicitly write candidates. "No adoption" is not
equivalent to "no filesystem writes."

### Task: dedup / merge (v1)

- The finder queries each logical drawer's longest nonempty chunk against
  physical neighbors. Similarity is `1 - distance` using the smallest reported
  cosine distance for a logical pair, not cosine of averaged embeddings.
  `--tau` is inclusive (0 to 1, default 0.9); filtering precedes rounding.
- Never call `mempalace_find_duplicates` without a wing. The combined build
  limits a scan to **512 physical rows** in the selected scope, before
  exclusions. `dream_survey.py` splits larger wings by room, preserving each
  room's scope and cluster IDs in a separate worklist. Do not concatenate
  them for adoption. An oversized room stays unverified. A
  truncated, vector-disabled or incomplete scan cannot establish convergence.
- Remove protected drawers and edges across wings or rooms, then rebuild
  connected components. A protected drawer cannot link two otherwise
  unrelated candidates. Keep physical IDs for drift checks and archival.
- Fold `μ(C)` = one synthesised drawer per cluster (the agent's job, Phase 2).
- Soundness constraint: `μ(C)` must preserve every atomic fact in `C`.
  This is an agent review obligation, not proved by cosine similarity.
- Both merge and prune archive full original records to fsynced JSONL before
  sanctioned deletion. A successful add or an archive alone does not establish
  semantic preservation. Re-harvest is a residual-work measurement; skipped
  groups and concurrent changes mean zero clusters is not guaranteed.

For a report without adoption, reuse the harvest scope and threshold:

```bash
"$MPY" "$DREAM_SCRIPTS/dream_verify.py" --palace "$PALACE" --wing "$WING" --room "$ROOM" --tau 0.9 --strict
```

The JSON report gives `complete`, `converged` and `residual`. A complete scan
exits 0 unless `--strict` finds residual clusters (1). Failures exit 2 or 3
as above and report `residual: null`, not zero.

### Task: contradiction / staleness

- Detection is mechanical: harvest reads currently-active KG triples and groups
  every `(subject, predicate)` pair with **2+ distinct objects**.
- These groups are only **candidates**. Some predicates are legitimately
  multi-valued (`knows`); others are functional (`lives_in`, `status_is`) where
  multiple current objects are stale or contradictory.
- Harvest provides a recency hint (`newest_object`) by sorting candidates on
  `(valid_from || "", extracted_at || "")` descending, but it never auto-resolves.
- Adjudication is cognitive: the agent decides whether the predicate should be
  functional, which object is authoritative, and which objects to retire.
- Adoption is non-destructive belief revision: `KnowledgeGraph.invalidate(...)`
  sets `valid_to` on retired facts. It does **not** delete rows.
- Fixpoint: re-harvest after adoption should remove the resolved functional
  contradiction. Legitimately multi-valued skipped groups may still surface.

> **KG path safety:** do not write contradictions through the
> `mempalace_kg_invalidate` MCP handler from these scripts. In mempalace 3.5.0,
> the handler resolves the palace-local KG only when the MCP server process was
> started with a CLI `--palace` flag (`_palace_flag_given`). Library imports have
> no such flag, so the handler can target the user's default
> `~/.mempalace/knowledge_graph.sqlite3` regardless of
> `MEMPALACE_PALACE_PATH`. `dream_palace.KgWriter` therefore constructs
> `KnowledgeGraph(db_path=os.path.join(palace_path, "knowledge_graph.sqlite3"))`
> directly and calls `.invalidate(...)`.

### Task: reflect / pattern

- Harvest emits undrafted seeds (`decision: null`, empty `draft.premises`).
  Inspect the members and draft a conclusion before checking quotes. Never
  count missing quotes on a seed as a grounding rejection. For non-converge
  drafts, put exact quotes and drawer IDs in `decision.premises`.
  Survey clusters require three distinct drawers, deduplicate identical sets
  and retain the top three per wing, then the best 50 overall by score.
  Standalone harvest limits and recurrence support are independent.
- Constructive `reflect` is the **net-new-insight** task: `distill`, `generalize`,
  `name_gap`, `connect`, `converge`, `tension`, `shared_constraint`.
  Current `--task pattern` aliases `reflect/converge` for recurrence-gated
  generalization; it is not the only constructive operation.
- Adoption is **ADD-ONLY**: approved decisions add a surfaced lesson drawer and
  never delete drawers or invalidate KG facts.
- Detection is mechanical: a theme is a connected component of the `≥ τ`
  similarity graph over observations (`τ` defaults to `0.75` for pattern).
- Observation extraction and rule synthesis are cognitive: the agent reads the
  theme members, extracts atomic observations, judges whether a generalizable
  rule exists, and writes the final lesson.
- Groundedness invariant: converge must cite the worklist's declared
  `min_support` **distinct original sessions** (at least two; the pattern
  examples use three). Adoption re-reads original text/hashes and rejects
  missing/drifted sources or forged session IDs. A diary/raw mirror is one
  session, not two. `lesson`, `reflect`, procedural and marked generated
  summaries are not independent recurrence support. Legacy pattern adoption
  still rejects empty `supported_by`; newly harvested worklists use reflect.
- Other ordinary reflect kinds retain at least two quote-grounded member
  drawers. Exact quotes establish provenance, not entailment. Separate optional
  procedural enrollment always needs three original sessions, never just two
  reflections or a derived summary.
- `session_id` is the join key. Session identity is host-owned and orthogonal to
  mempalace; it is stamped onto diary entries at write time because a diary entry
  is a memory **about** a host session. `extract_session_id` parses a
  `SESSION_ID:<guid>` token; legacy entries without that token contribute no
  support.
- Two substrates / two modes:
  - **Diary-mode** (portable, mempalace-native, v1): `load_observation_entries`
    reads diary drawers, groups chunks by `parent_entry_id` / `parent_drawer_id`,
    and extracts stamped `session_id`s from text.
  - **Session-mode** (host amplifier): `dream_sessions.py` is a read-only adapter
    over `~/.copilot/session-store.db` (or `COPILOT_SESSION_STORE`) that loads
    sessions, turns, and session-attributed observations. It imports only the
    stdlib, not mempalace, isolating HOST coupling from mempalace coupling.
- Two-tier substrate: because diary carries `session_id`, a diary theme can drill
  down to raw host sessions; induced rules cite exact session ids.
- Weaker fixpoint than merge/contradiction: pattern is add-only, so there is no
  destructive convergence. Convergence comes from excluding already-adopted
  lessons from mining plus a dedup gate during adjudication so high-support
  themes become "covered."

Harvest:

```bash
"$MPY" "$DREAM_SCRIPTS/dream_harvest.py" --palace <palace> --task pattern --wing <wing> \
  --rooms diary --min-support 3 --out worklist.json
```

### Task: prune / forget

- This is the **FORGETTING** task. Its safety model
  is therefore inverted: **remove carefully, reversibly**. `merge` preserves
  source facts by add-then-delete, `contradiction` soft-invalidates KG facts,
  and `pattern` is add-only; `prune` may delete drawers after approval.
- The score combines age from `filed_at`, KG source degree, redundancy and
  ephemeral markers with a **retention-only** usage boost. The native helper
  decays copies of chunk metadata at one instant, without a search. Positive
  access adds up to 0.2 based on the maximum access count and effective
  strength across chunks. Missing or zero access adds nothing. Retrieval
  does not establish usefulness or change procedural confidence.
- Candidate selection is the guardrail heart: **multi-gate AND**, never OR. A
  drawer is proposed only when `v < v_min` AND `age_days >= age_floor_days` AND
  `kg_degree == 0` AND it is not pinned. The `kg_degree == 0` gate also means the
  pruned drawer sourced no KG triples, so deletion cannot orphan the graph.
- Adoption is archive-**before**-delete: each pruned drawer is appended as a full record
  (including `salience` and `archived_at`) to an append-only JSONL cold store,
  flushed and `fsync`ed, and only then deleted through the sanctioned
  `mempalace_delete_drawer` handler, which purges the closet/AAAK index. A
  failed archive deletes nothing; the archive is lossless and reversible.
- Dry-run and apply recompute eligibility, including pins, KG degree, physical
  membership and topic retention. A batch cannot remove the last drawer on
  a topic. Missing or inconsistent embeddings block scoring. New access,
  stronger usage signals or lost telemetry require re-harvest; passive decay
  alone does not invalidate a decision.
- All retained procedural events and their original source/lineage drawers
  are excluded at harvest and checked live under the shared mutation lock at
  apply, including logical/physical chunk IDs. Terminal/out-of-scope history
  does not release protection; old worklists cannot bypass it.
- Steering-sensitive: this is where steering `θ` bites hardest. "Focus on X"
  reweights salience; "preserve X" pins a fixed point that should not be pruned.
- Fixpoint is a maintenance loop, not one-shot convergence: re-harvest should
  remove approved candidates from the current pass, but cold/redundant drawers
  will appear over time as the palace evolves.

Harvest:

```bash
"$MPY" "$DREAM_SCRIPTS/dream_harvest.py" --palace <palace> --task prune --wing <wing> \
  --room <room> --v-min 0.35 --age-floor-days 30 --out worklist.json
```

Preview with the hub running. For the second command, first arrange
[exclusive maintenance](procedural.md#storage-and-support-boundary).

```bash
"$MPY" "$DREAM_SCRIPTS/dream_adopt.py" --palace <palace> --decisions decisions.json \
  --archive-file archive.jsonl --dry-run
"$MPY" "$DREAM_SCRIPTS/dream_adopt.py" --offline --palace <palace> --decisions decisions.json \
  --archive-file archive.jsonl --verify
```

### Future task shape

Additional worklist `kind`s should keep the same harvest/adjudicate/adopt shape.

### Optional procedural lifecycle (separate CLI)

`dream_procedure.py` owns `propose`, `validate`, `review`, `outcome`, `guidance`,
`explain`, explicit `capture-sources`, read-only `status`, and nonpublishing
`draft`. It does not add a harvest task, migrate old reflections implicitly, enable
ontology rules, update KG schemas or infer task outcomes. The existing dreaming
skill reviews normative statements; mechanics project immutable drawer events.

The [procedural contract](procedural.md) specifies exact JSON schemas, digest
preparation/retries, three-session grounding, support/contrast dispositions,
explicit rule-specific attribution, review-head joins and source retention.
Usefulness decay/maturity never grants logical authority. Anti-patterns require
independently reviewed wording, not automatic inversion.

Default guidance delivers only eligible established/proven rules in the exact
repository. Approved candidates require deliberately requested labeled trials.
Guidance has a combined five-item / 6,000-character serialized ceiling; explain
retains full score terms, review dispositions and lineage. No retrieval creates
feedback and no read writes scores. Unsupported read-only backends, incomplete
WAL/SHM states, missing models/evidence and incomplete histories fail explicitly.

`status` uses the published source/event projection without host reads or
embeddings; wing-wide capture coverage is separate from repository eligibility.
`guidance --max-bytes 8192` adds a UTF-8 wire cap to the existing combined item
and serialized Unicode-character caps. Core ranking/formatting removes whole
items; adapters do not truncate or rerank statements, applicability or exceptions.

`draft --repository --input RECEIPT --out NEW_FILE` exclusively creates a
bounded review packet outside the palace. An explicit optional original
session store or captured raw fields supply exact original references; missing
current turns remain pending. Generated guidance/transcript/reflection echoes
are lineage, never new support. No Stop, successful task, repeated filing or
delivery receipt chooses polarity, creates a source capture, publishes an event,
repairs state or awards credit. The receipt and draft schemas, omission limits
and remaining semantic review obligations are in the procedural contract.
Verified support is WAL-aware SQLite-exact storage and an installed local MiniLM
cache; legacy destructive safety lookups keep their existing backend semantics.

## Artifacts (session workspace — never commit)

Phase-2 adjudication should use the human-readable renderer instead of opening
large raw JSON:

```bash
"$MPY" "$DREAM_SCRIPTS/dream_show.py" --worklist <worklist.json>
"$MPY" "$DREAM_SCRIPTS/dream_show.py" --worklist <worklist.json> --task derive --full
```

The renderer prints one compact block/line per candidate and avoids the 20KB file
view limit. Use it for merge, contradiction, pattern, prune, and derive worklists
before filling `item["decision"]`.

### `worklist.json` (harvest → agent)

```jsonc
{
  "version": 1,
  "task": "merge",
  "scope": {"palace": "<path>", "wing": "<w>", "room": "<r|null>"},
  "params": {"tau": 0.9},
  "instructions": "<optional steering|null>",
  "items": [
    {
      "kind": "merge",
      "cluster_id": 0,
      "members": [
        {"id": "<logical id>", "member_ids": ["<physical id>", ...],
         "text": "<drawer text>", "wing": "<w>", "room": "<r>"}
      ],
      "supersedes": ["<physical id>", ...],   // union of all member_ids
      "evidence": {"pair_sims": [{"a": "id", "b": "id", "sim": 0.97}], "size": 2},
      "decision": null                        // agent fills this
    }
  ]
}
```

Contradiction worklist:

```jsonc
{
  "version": 1,
  "task": "contradiction",
  "scope": {"palace": "<path>", "task": "contradiction"},
  "params": {},
  "instructions": "<optional steering|null>",
  "items": [
    {
      "kind": "contradiction",
      "cluster_id": 0,
      "subject": "Alice",
      "predicate": "lives_in",
      "candidates": [
        {"object": "Seattle", "valid_from": "2025-01-01", "extracted_at": "2025-01-02"},
        {"object": "Portland", "valid_from": "2024-01-01", "extracted_at": "2024-01-02"}
      ],
      "evidence": {"size": 2, "newest_object": "Seattle"},
      "decision": null
    }
  ]
}
```

Legacy pattern worklist (retained for older artifacts; current `--task pattern`
produces `reflect/converge`, as described in the skill):

```jsonc
{
  "version": 1,
  "task": "pattern",
  "scope": {"palace": "<path>", "wing": "<w>", "rooms": ["diary"], "task": "pattern"},
  "params": {"tau": 0.75, "min_support": 3},
  "instructions": "<optional steering|null>",
  "items": [
    {
      "kind": "pattern",
      "cluster_id": 0,
      "members": [
        {"id": "<entry id>", "text": "<diary text>", "session_id": "<session id>",
         "agent": "<agent|null>", "date": "<date|null>", "topic": "<topic|null>"}
      ],
      "evidence": {
        "size": 3,
        "support": 3,
        "support_ids": ["<session id>", "..."],
        "pair_sims": [{"a": "id", "b": "id", "sim": 0.82}]
      },
      "decision": null
    }
  ]
}
```

Prune worklist:

```jsonc
{
  "version": 1,
  "task": "prune",
  "scope": {"palace": "<path>", "wing": "<w>", "room": "<r|null>", "task": "prune"},
  "params": {"v_min": 0.35, "age_floor_days": 30},
  "instructions": "<optional steering|null>",
  "items": [
    {
      "kind": "prune",
      "id": "<logical id>",
      "member_ids": ["<physical id>", "..."],
      "text": "<drawer text>",
      "wing": "<w>",
      "room": "<r>",
      "salience": {
        "age_days": 45,
        "kg_degree": 0,
        "redundancy": 0.94,
        "negatives": true,
        "usage": {},
        "usage_boost": 0.0,
        "v": 0.0
      },
      "decision": null
    }
  ]
}
```

Derive / contemplate worklist:

```jsonc
{
  "version": 1,
  "task": "contemplate",
  "scope": {"palace": "<path>"},
  "params": {"max_depth": 3, "max_iterations": 10, "max_candidates": 500},
  "ontology_version": "onto:<hash>",
  "rules": ["<ontology rules...>"],
  "instructions": "<optional steering|null>",
  "items": [
    {
      "kind": "derive",
      "candidate_id": "derive:<stable hash>",
      "conclusion": {
        "subject_id": "<entity id>",
        "subject": "<display name|null>",
        "predicate": "<derived predicate>",
        "object_id": "<entity id>",
        "object": "<display name|null>"
      },
      "rule": {"id": "<rule id>", "family": "transitive", "predicate": "<base predicate>"},
      "proof": {
        "depth": 2,
        "premise_ids": ["<kg triple id>", "..."],
        "premise_drawer_ids": ["<source drawer id|null>", "..."]
      },
      "evidence": {
        "already_active": false,
        "confidence": 1.0,
        "valid_from": "<premise interval start|null>",
        "valid_to": "<premise interval end|null>"
      },
      "decision": null,
      "ontology_version": "onto:<hash>"
    }
  ]
}
```

The derive conclusion is nested at `item["conclusion"]`; there are no top-level
`subject`, `predicate`, or `object` fields on derive items. See
[`derive.md`](derive.md) for the full derive schema and decision contract.

### `decisions.json` (agent → adopt)

Same document with each `item.decision` set to one of:

Merge:

```jsonc
{"action": "merge", "wing": "<w>", "room": "<r>",
 "text": "<synthesised drawer>", "supersedes": ["<physical id>", ...]}
```

Contradiction:

```jsonc
{"action": "invalidate", "keep": "<object>", "invalidate": ["<stale object>", ...]}
```
If `invalidate` is omitted, adoption invalidates every candidate object except
`keep`. Use this only after judging that the predicate is functional and the kept
object is authoritative.

Legacy pattern:

```jsonc
{"action": "surface", "wing": "<w>", "room": "<r>",
 "text": "<induced rule/lesson>",
 "supported_by": ["<session id>", "..."]}
```

If `wing`/`room` are omitted, adoption falls back to the first member when that
metadata is present, then to the worklist scope. If `supported_by` is omitted,
adoption falls back to `evidence.support_ids`; empty support is rejected.

Prune:

```jsonc
{"action": "prune"}
```

```jsonc
{"action": "keep"}
```

If a prune decision is omitted, adoption defaults to `keep`. Leave the
harvested `salience` intact. A decision cannot override the usage snapshot;
the archive records the fresh score.

```jsonc
{"action": "skip"}
```

`wing`/`room`/`supersedes` default to the item's values if omitted.
For contradiction items, `skip` means the group is legitimately multi-valued or
not safe to adjudicate.
For pattern items, `skip` means the rule is unsupported, not generalizable, or
already covered by an existing filed lesson.
For prune items, use `keep` rather than `skip`; missing or non-`prune` decisions
are treated as keep.

Derive:

```jsonc
{"action": "materialize"}
```

```jsonc
{"action": "skip", "reason": "<why this candidate should not materialize>"}
```

```jsonc
{"action": "reject_rule", "reason": "<why this ontology rule is unsound>"}
```

For derive items, write the decision into `item["decision"]`. The subject,
predicate, and object remain nested under `item["conclusion"]`; adoption relies
on that shape when materializing approved facts.

## Historical mempalace API facts (mempalace 3.5.0)

These are version-specific legacy notes, not the new procedural backend
contract. The installed SQLite-exact adapter also supports comparison filters
such as `$ne`; the procedural integration tests exercise its real handlers,
exact chunk reads and strict nonmutation boundary.

- **Read**: `from mempalace.palace import get_collection;
  col = get_collection(palace_path)`. `col.get(include=["documents",
  "metadatas", "embeddings"], where=<filter>)` returns 384-dim (minilm)
  embeddings. `where` is equality-only (`$and` of `{wing:..},{room:..}`); there
  is **no** `$ne`/`$nin`, so an unscoped search surfaces every wing — the reason
  any shadow/candidate content must live in a separate `palace_path`, not a
  `<wing>__dream` wing of the live palace.
- **Chunking**: large drawers split into physical rows sharing
  `metadata["parent_drawer_id"]` with `chunk_index`. `group_logical_drawers`
  rebuilds logical drawers; `tool_delete_drawer(id)` works on **physical** ids,
  not the logical group handle.
- **Write** (the sanctioned path): `from mempalace.mcp_server import TOOLS;
  TOOLS["mempalace_add_drawer"]["handler"](wing, room, content, added_by=...)`
  and `TOOLS["mempalace_delete_drawer"]["handler"](drawer_id=...)`. The durable
  alternative `mempalace.service.run_mcp_tool` accepts write-classified tools
  only.
- **Palace targeting**: handlers resolve the palace via
  `MEMPALACE_PALACE_PATH`; set it before importing mempalace
  (`dream_palace.bind_palace(path)`).
- **KG read/write**: the palace-local KG is
  `<palace_path>/knowledge_graph.sqlite3`; active triples are rows where
  `valid_to IS NULL`. For contradiction adoption, use
  `KnowledgeGraph(db_path=<palace-local KG>)` directly instead of the MCP
  `mempalace_kg_invalidate` handler because of the `_palace_flag_given` gate
  described above.

## Invariants

| Invariant | Enforced by |
|-----------|-------------|
| Approved mutations / reversibility | no implicit adoption; legacy initialization/reconciliation and explicit ontology candidates are read-only exceptions; failed add skips delete; merge/prune archive full records before delete; failed archive deletes nothing |
| Provenance | `supersedes` on every merge |
| Groundedness | converge revalidates declared `min_support`, original session IDs and hashes; mirrors/generated records cannot inflate support; quotes do not prove semantic entailment |
| Salience-gated protected classes | prune requires `v < v_min` AND age floor AND `kg_degree == 0` AND not pinned; apply refuses KG-connected or pinned drawers |
| Auditability | merge/prune archives retain drawer text, physical members and `archived_at`; procedural events retain all original evidence even after retirement |
| Operational verification | Phase 5 measures remaining candidates, not a universal zero-cluster guarantee; reflection/pattern/prune are maintenance loops |
| Bounded cost | scope by wing/room; `tau` gates the pairwise graph |
| Procedural authority | optional reviewed advice only; explicit attributed outcomes, no feedback from retrieval and no automatic KG/ontology authority |

## Why the Python package is required

Merge uses the native finder, but prune still needs physical embeddings to
compute redundancy. It reads those rows through the Python collection API
and checks membership against the hub inventory. A capped salience listing
cannot replace that scan. The original [duplicate finder](upstream-find-duplicates-proposal.md)
and [salience](upstream-drawer-salience-proposal.md) proposals are historical;
use the [current requirements](#native-mempalace-requirements) above.
