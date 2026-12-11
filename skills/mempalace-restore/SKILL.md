---
name: mempalace-restore
description: Use when the user wants to restore, recover, import, or rebuild a mempalace palace; when the palace is corrupted or lost; for disaster recovery; to roll back memory to a snapshot; or when the user says their memory or palace is broken.
---

# MemPalace Restore

Recover a local MemPalace palace from a `restic` snapshot when `~/.mempalace/`
is lost, corrupted, accidentally changed, or needs to roll back to an earlier
state. MemPalace has no native backup/restore command; the `mempalace-backup`
skill creates `restic` snapshots of the HOME subtree excluding `locks/`.
Task events, accepted history, epoch controls, complete source notes and native
artifacts live in DATA/logstream.sqlite3 with DATA/replica.json. No matching
external pending/head/clock recovery directory is required.

Published procedural events and evidence instead live in ordinary drawer
storage (the supported strict-read backend is DATA/sqlite_exact.sqlite3).
Raw-turn captures and original-drawer witnesses travel with those drawers;
the host session database is ingestion-only, not a companion recovery store.

**Default: validate private staging without touching the live target.**
Publication is explicit, offline and reversible. Never restore directly over
live files or rename the whole HOME directory: that relocates its cooperative
lock namespace and allows a second lock inode.

## Restore runbook

Use a local `restic` repository only. Keep the shared env conventions aligned
with `mempalace-backup`:

```bash
export RESTIC_REPOSITORY=/mnt/backup/mempalace-restic
export RESTIC_PASSWORD_FILE=~/.config/mempalace-restic.pass
```

`RESTIC_PASSWORD_FILE` should be `chmod 600`. Never hard-code the password and
avoid `--insecure-no-password`. See
[`mempalace-backup`'s restic cheatsheet](../mempalace-backup/references/restic-cheatsheet.md)
for repo setup and the full command menu.

### 1. Prepare the offline boundary before publication

Staging alone does not require stopping the live target. Before `--in-place`,
stop task admission/workers, hubs (including read-only hubs), daemon/CLI/stdio
writers and peer sync, and suppress all new launches/autostarters. Use their
owners; never kill/adopt a discovered PID. Keep this boundary through later
fresh sidecar activation and recovery.

The helper requires `--offline`, rejects active/indeterminate registered writers,
and acquires real cooperative leases. The flag and missing registry records are
not proofs of quiescence. Daemon-stop acknowledgement is not drain completion,
and `daemon wait` requires a job ID, not a wait-for-stop invocation.

### 2. Pick a snapshot

```bash
restic snapshots --tag palace
restic ls <snapshot-id>
restic find mempalace_embedder.json
restic find chroma.sqlite3
restic find sqlite_exact.sqlite3
```

Use `latest` only when you are confident the newest snapshot is the desired
state. For rollback, choose the specific snapshot before the bad write.

### 3. Materialize and validate private staging

Memory-only restore uses Python's standard library and the backup skill's
companion `palace_restore_io.py`; no task-sidecar package is required. Keep both
helper files together when deploying the backup skill.

For a snapshot containing task storage, use a preinstalled Python that can import
the epoch-aware `mempalace_tasks` package (`PYTHONPATH=<repo>/sidecar/src` in a
checkout). Task activation also requires the installed MemPalace CLI; restic is
needed for materialization, not `--from-stage`. Never install tools implicitly.

Set `MPY` to that Python's absolute path and `BACKUP_SCRIPTS` to the absolute
path of the companion `mempalace-backup/scripts/` directory (checkout or installed
skill, including `palace_restore_io.py` and `palace_runtime.py`). This restore
skill has no local `scripts/` directory. Use the interpreter from the running
server's MemPalace installation, rather than the helper's `python3` shebang.
MemPalace 3.12 requires Python 3.10+; preserve the snapshot's backend and
embedder configuration rather than selecting a model merely because it is
the new runtime's default.

```bash
"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" --palace ~/.mempalace \
  restore <snapshot-id> --target ~/.mempalace-restore-stage --require-logstream
```

The default target is a unique sibling of HOME; explicit targets must be disjoint
and empty. Custom DATA layout comes from the snapshot's manifest/staged config,
not old live config or ambient path variables. Global `--data-path` can select
an in-HOME layout for old snapshots. Task history is replayed with the shared
current epoch-bound protocol, and replica, artifact hashes/sizes and links are verified.
Use repeatable `--expected-authority <uuid>` when no captured manifest declares
the expected authorities. Missing required task data is never a legacy fallback.
Required membership comes from the selected snapshot and explicit requirements,
not newer live state. Authorities created after that snapshot may legitimately
be absent; explicitly requiring one still rejects the older snapshot.

In-place restore refuses when an active historical state KG may be outside the
covered HOME/DATA KG locations. If the server is known to use a covered graph,
`restore --kg-path <HOME-or-DATA-graph>` makes that explicit assertion; the
option does not restore an external graph.

Inspect the restored tree shape. `restic` stores full absolute source paths, so
a plain `restic restore <snapshot-id> --target ~/.mempalace` recreates the whole
path under the target, for example
`~/.mempalace/home/<user>/.mempalace/config.json`. Use the
`<snapshot-id>:"$HOME/.mempalace"` subpath syntax to strip that prefix so
`config.json`, `palace/`, `wal/`, and `tunnels.json` land directly under the
restore target. The DATA-local KG stays under `palace/` in the default layout;
an optional historical HOME-level KG stays alongside `config.json`.
Also retain `DATA/drawer_revisions.jsonl` and the hallway SQLite store beside
DATA, including any committed WAL and legacy/migrated `hallways.json` copies.
The helper validates/checkpoints existing hallway SQLite with other covered
databases; it does not migrate JSON, replay revisions or rewrite source text.
Native deletion can purge drawer revisions, so a post-deletion snapshot is not
a substitute for one captured before deletion.

**Procedural closure is checked before publication or reconnection.** The helper
discovers procedural wings and runs the read-only
`inspect_published_sources(stage_DATA, wing)` against each. All source bodies,
including orphans, and retained evidence/origin references, including adverse
and retired history, must resolve. Missing captures, corrupt records or
missing/drifted originals block publication; coverage is not current rule
eligibility.

Procedural inspection requires preinstalled MemPalace and the complete
`skills/dreaming/scripts` tree beside `skills/mempalace-backup/scripts`. The
helper resolves its own symlink to locate siblings, not the caller's working
directory. It opens existing SQLite-exact storage without initialization,
host-source acquisition, writer construction or repair. Incompatible backends
and custom drawer collections fail explicitly instead of appearing empty.
Ambient live HOME configuration is not a staging input. Read handles close
before publication; existing SQLite SHM coordination bytes may change, not
application data/schema. Stages without procedural state do not acquire this
MemPalace dependency, and task activation retains its separate package gate.

### 4. Activate in private staging, then publish offline

```bash
"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" --palace ~/.mempalace \
  restore <snapshot-id> --target ~/.mempalace-restore-stage \
  --from-stage --in-place --offline --require-logstream
```

`--from-stage` skips restic and uses the existing private tree. While holding
cooperative leases, the helper appends a fresh v2 epoch for every initialized
authority using the installed direct `mempalace --palace <stage-DATA> logstream
append` API, then replays to prove each epoch accepted/current. Task IDs,
accepted domain history, holds, full notes, artifact hashes/metadata/links and
replica identity must remain unchanged. The timestamp is no earlier than
replayed effective-time high water. No task claims/workers are created.

Only then are contents published using reversible same-filesystem moves.
HOME itself, canonical lock inodes and existing `locks/`/`server/` directories
stay in place. Old contents remain in a unique sibling `.bak-*` directory.
SQLite writer probes are bounded; database handles close before native Windows
renames while cooperative leases remain held. Uncooperative raw file writers or
new launches invalidate the required offline boundary.

The selected staged task history must validate completely. Logical corruption in
the discarded live task history does not prevent replacing it with that valid
snapshot; live-path identification and writer exclusion must still succeed.
Existing logstream/WAL/SHM or declared task storage cannot be silently replaced
with a task-free stage. Prior contents remain in the rollback directory.

Any partial append or publication is an error, not success. Keep staging and
rollback contents for inspection. See the administrative marker recovery steps
in [disaster recovery](references/disaster-recovery.md). Nothing is started
automatically, including repair, a hub, daemon, worker or service.

### 5. Deliberately reopen and recover

After publication, the sidecar starts with another fresh successor
and fences/reconciles inherited attempts before execution admission. Unsupported
experimental journal formats are rejected rather than migrated. Disposable
runtime files are not recovery inputs; never replay cached commands into the
restored palace. Reconnect is not a restore barrier or permission to leave an old
hub running through publication.

External effects still need reconciliation. Mesh origin-sequence rollback,
transparent replicated failover and independent rollback detection are not
provided; fresh task epochs do not repair replication provenance collisions.
Do not resume peer reinjection for a restored single-hub authority.

### 6. Smoke test

```bash
mempalace status
mempalace search "<known term>"
```

Drawer counts should be sane, and a known term should return expected hits. A
healthy `status` with empty or broken search usually points to an embedder
identity problem.

## Critical: embedder identity

For Chroma, `DATA/mempalace_embedder.json` records embedder identity by
collection. Preserve it when present and use the matching embedding model.
Other backends can store identity in their own database metadata. A model
mismatch can break semantic search even when the drawer database is intact.

`DATA/.mempalace/origin.json` is unrelated: it is optional corpus-origin
classification used by entity extraction. Preserve it if captured, but its
absence is not a restore failure and does not require re-embedding. Do not
fabricate it or require older snapshots to contain it.

Before declaring recovery complete, verify search under the intended embedder:

```bash
mempalace search "<known term>"
```

If the runtime reports unknown or mismatched embedder identity, establish the
original model from the snapshot/runtime configuration before recording its
identity or deliberately rebuilding under a different model. Do not mix an
index and embedder metadata from different configurations.
Changing models, re-embedding, migration and re-mining are separate explicit
maintenance decisions, not automatic restore steps.

## Verify recovery

Use both structural and behavioral checks:

```bash
mempalace repair-status
mempalace status
mempalace search "<known term>"
restic check
```

- `repair-status`: SQLite rows and HNSW elements match.
- `status`: wings/rooms/drawers are plausible for the expected snapshot.
- `search`: known terms return hits, verifying the embedder/vector-store pairing.
- `restic check`: the local backup repository is readable for future restores.

The helper uses stdlib SQLite; no sqlite3 executable is required. A checkpoint
is not an exclusion proof. `locks/` is excluded from snapshots but its canonical
live inodes are permanent coordination objects: never unlink/replace them.
If index repair is needed afterward, use the actual DATA path with
`mempalace --palace <DATA> repair` / `repair-status` during a separate controlled
maintenance window.

## Import a wing bundle

Procedural event/source bundles are **not replayable**: new drawer IDs invalidate
immutable references and digests. JSONL, markdown and legacy import reject them
before writes, even with `--into-wing`/`--force-add`. Use a coherent whole-palace
physical snapshot instead. The logical exporter currently reads Chroma, not
SQLite-exact drawers.

The same boundary applies to dreaming's prune archive: `dream_restore.py`
rejects the complete selected batch before any replay if archive scope, row
metadata or trailers identify procedural events/sources. Dry-run also refuses;
it cannot certify an unsafe replay as a valid preview. Ordinary selected
archive records remain restorable.

Logical bundles do not include native revision JSONL, hallway state,
embeddings, all timestamps/salience metadata or original source-byte stamps.
Native escaped stored-text rows are refused by this exporter's Chroma reader;
ordinary display text is not an authoritative replacement for exact bytes.
Use coherent physical restore for those preservation requirements.

Whole-palace restic restore has a logical counterpart: importing a **single
wing** produced by the `mempalace-backup` skill's
[`palace_wing.py`](../mempalace-backup/scripts/palace_wing.py) exporter. Use it to
restore, migrate, or clone one wing without touching the rest of the palace. Two
input formats are auto-detected:

- a **JSONL bundle** (`export`, or `export --format jsonl`), and
- a **markdown directory** (`export --format md`) — pass the wing dir or its
  `manifest.json`. The legacy one-file-per-room OneDrive export is also read
  (best-effort: drawers split at `## ` headers, prose KG parsed).

```bash
# Import needs mempalace importable — run under the interpreter where mempalace
# is installed (e.g. the uv-tool venv), not necessarily system python3.
# --palace is the mempalace HOME dir (~/.mempalace), NOT the nested palace/ dir.
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" import wing-<wing>.jsonl --palace ~/.mempalace

# Markdown directory (or its manifest.json), incl. legacy OneDrive exports:
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" import backups/mempalace-wings/<wing> --palace ~/.mempalace

# Preview without writing anything:
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" import wing-<wing>.jsonl --dry-run

# Clone into a different wing name (implies no dedup):
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" import wing-<wing>.jsonl --into-wing <new-wing>
```

> **`--palace` = HOME, and the stray-palace guard.** `--palace` must be the
> mempalace HOME (`~/.mempalace`), never the nested `~/.mempalace/palace` DB dir.
> Chroma and the current KG normally resolve under DATA, with a possible legacy
> HOME-level KG fallback. Pointing `--palace` at DATA can create a second,
> invisible palace. Import **aborts** if the target has no existing Chroma DB (pass
> `--create-new-palace` to intentionally initialize a fresh one) or if an
> existing DB cannot be read as Chroma. It prints the
> resolved Chroma/KG paths + drawer counts before writing. Use `--data-path` to
> override DATA. When the runtime or launch mode makes the active graph
> ambiguous, determine the server's target and pass `--kg-path` for the
> DATA-local, HOME-level, or current-user state graph. See the
> [layout reference](../mempalace-backup/references/palace-layout.md).

Behavior and caveats:

- **Replay, not byte restore.** Drawers are re-added (new IDs, re-embedded).
  Metadata `add_drawer` cannot set (topic/hall/type/date) is preserved via a
  content trailer. Other native metadata is not restored by that trailer.
- **Names and time are not identity-preserving replay.** Export selects a literal
  stored wing; native 3.12 reads may expand ordinary aliases, while new writes
  canonicalize wing names. Confirm the destination instead of assuming alias
  matches are a complete exported wing. Native timestamp parsing accepts older
  naive local-time values alongside newer UTC-offset values; do not rewrite old
  timestamps or compare mixed forms lexicographically. Replay creates fresh
  native write timestamps, not the originals. Procedural exact-repository,
  SQLite-exact and local MiniLM boundaries are unchanged.
- **Idempotent merge.** Re-importing into the same wing skips near-duplicates via
  `check_duplicate` (`--dup-threshold`). `--into-wing`/`--force-add` bypass dedup
  (palace-wide dedup would otherwise skip a clone).
- **KG is best-effort.** Only triples whose `source_drawer_id` resolved to the
  wing were exported; on import `source_drawer_id` is dropped (old IDs are
  invalid). KG triples are written directly to the palace KG.
- **Tunnels import last** and only if both endpoint rooms exist; the handler
  validates rooms and skipped tunnels are reported (dangling tunnels are
  impossible).
- **Stop the daemon / reopen after.** Import writes through a live ChromaDB
  client. Stop `mempalace daemon`, then reopen with MCP `mempalace_reconnect`
  (or restart the MCP server). Freshly added drawers materialize on flush, so
  don't expect them in `embedding_metadata` the instant import returns.

## See also

- [`../mempalace-backup/scripts/palace_wing.py`](../mempalace-backup/scripts/palace_wing.py)
  — wing bundle export/import (this skill covers `import`).
- [`../mempalace-backup/scripts/palace_backup.py`](../mempalace-backup/scripts/palace_backup.py)
  — the same helper also restores: `palace_backup.py restore <snapshot> --in-place`.
- [Disaster recovery](references/disaster-recovery.md) — scenario-based restore,
  repair, repo recovery, and rollback runbooks.
- [`mempalace-backup`](../mempalace-backup/SKILL.md) — creates the `restic`
  snapshots this skill restores.
- [`mempalace-backup` restic cheatsheet](../mempalace-backup/references/restic-cheatsheet.md)
  — repo/env setup and full restic command menu.
- [`mempalace` HNSW recovery](../mempalace/references/hnsw-recovery.md) —
  focused vector-index drift and rebuild guidance.
