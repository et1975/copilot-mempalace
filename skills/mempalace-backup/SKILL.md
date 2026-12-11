---
name: mempalace-backup
description: Use when the user wants to back up, snapshot, protect, export, or make a second copy of a local MemPalace palace; mentions restic, backup retention, palace safety, or recovering from future disk loss. Use for the backup side only; use mempalace-restore for recovery.
---

# MemPalace Backup

MemPalace has no first-class backup command: `sync` prunes ignored sources and
`repair` rebuilds indexes after restore. Back up the local palace with `restic`
instead. Scope is **local restic repos only** (external drive or another folder),
on demand, with no cron/systemd installed by this skill.

## What's in the palace

The helper's `--palace` is the **HOME** subtree, default `~/.mempalace`.
DATA defaults to HOME/palace but can be configured elsewhere. `--data-path`
overrides the path environment/configuration. External data roots, links,
hardlinked task storage and data under preserved control directories are
refused rather than silently omitted. The table shows the default layout.
Use the interpreter from the running server's MemPalace installation: runtime
version is inferred from that interpreter's package metadata, not from the
running process.

| Path | Back up? | Notes |
|---|---:|---|
| `config.json`, `tunnels.json` | include | Small JSON config/link state. |
| `hallways.sqlite3` plus `-wal`, `-shm` | include if present | Native 3.12 hallway store beside DATA (HOME in the default layout); inventory/checkpoint and writer guards include it. |
| `hallways.json` and migrated/set-aside copies | include if present | Legacy hallway state; retain alongside the SQLite store, not instead of it. |
| `knowledge_graph.sqlite3` plus `-wal`, `-shm` | include if present | Historical HOME-level SQLite KG. |
| `palace/knowledge_graph.sqlite3` plus `-wal`, `-shm` | include if present | DATA-local SQLite KG. |
| `palace/chroma.sqlite3` plus `-wal`, `-shm` | include | Chroma metadata; checkpoint before snapshot. |
| `palace/sqlite_exact.sqlite3` plus `-wal`, `-shm` | include | SQLite-exact drawers, including procedural events and source captures/witnesses. |
| `palace/logstream.sqlite3` plus `-wal`, `-shm` | include | Events, complete task protocol bodies, artifacts and their links share this database. |
| `palace/replica.json` | include | Stable provenance identity; never rotate it as a restore epoch. |
| `palace/drawer_revisions.jsonl` | include if present | Verbatim prior drawer text/metadata; native deletion can purge this history. Not the redacted WAL. |
| `.palace-backup.json` | include | Captured layout and, for task snapshots, expected authorities and task-content digest; not another task authority store. |
| `palace/<uuid>/*.bin` | include | HNSW vector index binaries. |
| `palace/<uuid>.drift-*/` | include | Drift snapshots; keep for recovery context. |
| `palace/mempalace_embedder.json` | include if present | Chroma embedder identity, keyed by collection. Preserve with its vector store. |
| `palace/.mempalace/origin.json` | include if present | Optional corpus-origin classification, not embedder identity. Absence does not block restore. |
| `wal/` | include | MemPalace write-ahead log. |
| `locks/` | **exclude** | Permanent cooperative lock inodes must remain at their canonical paths; never unlink or restore copies. |

Preserve embedder identity and optional corpus-origin metadata when present;
do not fabricate either file to make an older snapshot look complete.
Restic captures the complete covered tree, not just the SQLite inventory:
revision JSONL, exact stored source representations, hallway migration copies,
timestamps and other metadata travel with it. With custom nested DATA, the
active hallway SQLite file is beside DATA; an existing hallway database outside
the selected HOME is refused rather than silently omitted. No hallway migration,
re-mining, model change or revision rewrite is part of backup.

## Backup safety model

### 1. Establish an offline maintenance boundary

Stop task admission/workers, writable and read-only hubs, CLI/stdio writers,
daemon work and peer sync through their owners. Suppress new launches and
autostarters for the entire capture. Do not kill/adopt discovered PIDs.
`--offline` acknowledges this external condition; it does not prove it.

Daemon-stop acknowledgement, mine-lock age, registry absence and successful WAL
checkpointing are **not** all-writer quiescence. There is no
`daemon wait` wait-for-stop command: that subcommand requires a job ID.

### 2. Use the guarded helper for logstream/task storage

The selected Python must already import the epoch-aware `mempalace_tasks`
package. In a repository checkout, `PYTHONPATH=<repo>/sidecar/src` selects it.
Require preinstalled tools; do not download/install during recovery.

Memory-only backup/restore does not require that optional package. Deploy the
helper with its stdlib-only `scripts/palace_restore_io.py` and
`scripts/palace_runtime.py` companions. They provide generic private-stage,
writer-exclusion, publication and runtime-path guards. Task history validation
and epoch activation remain task-package operations.

For the command examples, set `MPY` to the absolute path of the selected
preinstalled Python and `BACKUP_SCRIPTS` to the absolute path of this skill's
`scripts/` directory. Invoke helpers through that interpreter instead of relying
on the `#!/usr/bin/env python3` shebang to choose the right environment. Relative
export destinations belong in the external session workspace, not the skill.

The helper refuses active or malformed/unreadable hub/daemon records, acquires
the real current-user HOME-relative MemPalace writer lease, checkpoints existing
HOME and DATA KGs, palace-sibling hallway SQLite and
Chroma/SQLite-exact/logstream databases, then holds
bounded-acquisition SQLite `BEGIN IMMEDIATE` writer exclusions through restic
capture and verification.
This keeps each main DB/WAL pair stable. It validates task history/artifacts and
writes `.palace-backup.json` into the same HOME subtree before snapshotting.
Memory-only captures also record the selected DATA layout in this manifest, so
restores do not silently use a different staged config or old environment.

The lease does not cover raw CLI/peer/file writes. SQLite exclusions cover
ordinary database writes, not file replacement, HNSW mutation by an uncooperative
process, or arbitrary new launches. Those remain prohibited by the offline
maintenance boundary. Online task backup is not supported.

### 3. Capture

Use environment variables for the local repo and password file; never hard-code
the password and do not use `--insecure-no-password`.

```bash
export RESTIC_REPOSITORY=/mnt/backup/mempalace-restic
export RESTIC_PASSWORD_FILE=~/.config/mempalace-restic.pass

"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" --palace ~/.mempalace \
  backup --offline --require-logstream
```

Add `--expected-authority <canonical-uuid>` for each known authority. A captured
manifest also declares known task storage, so later missing data cannot silently
become a legacy empty palace. `--force` and `--no-quiesce` do not bypass any task
safety check. A busy database, corrupt logstream, missing declared storage or
incomplete restore marker is an error.

If the current user's historical state KG can be active but is outside the
inventoried HOME/DATA KG locations, backup refuses rather than capturing an
incomplete graph. If the server is known to use a covered graph, explicitly
assert it with `backup --kg-path <HOME-or-DATA-graph>`. The option cannot select
an uncovered graph; if that graph is active, use a separately validated backup
approach that includes it.

Genuinely legacy palaces without logstream retain the old best-effort
daemon/mine/checkpoint path and emergency `--force` behavior. That path is not
a task-safe capture. Missing optional legacy logstream creates no database.

### Published procedural evidence

Procedural events, full raw-turn captures and original-drawer witnesses travel
with palace storage. The host session database is ingestion-only once evidence
is published; no companion host-store snapshot is required. Original drawers
must remain in the same coherent physical snapshot because witnesses do not
copy their bodies. Preserve the offline boundary: SQLite-exact inventory and
writer guards do not make legacy backup online or task-safe.

Before restore publication, the helper checks all retained source bodies,
including orphan captures, and evidence/origin references in adverse and retired
history. Missing/corrupt captures or original-drawer drift cannot be repaired by
host fallback. Keep the complete sibling `dreaming/scripts` tree and an already
installed MemPalace interpreter for procedural inspection. A stage without
procedural records retains the generic memory-only path; task history still
separately requires the task package.

### 4. Verify

```bash
restic snapshots --tag palace
restic check
```

Periodically run a deeper sampled check:

```bash
restic check --read-data-subset=5%
```

### 5. Retain

Retention is manual/on-demand only. Do not install a scheduler from this skill.

```bash
restic forget --keep-last N --keep-daily D --keep-weekly W --prune
```

## First-time setup

Create a local restic repository, usually on an external drive or another local
folder. Store the password in a file with mode `600`; never paste it into docs,
logs, commands, or committed files.

```bash
export RESTIC_REPOSITORY=/mnt/backup/mempalace-restic
export RESTIC_PASSWORD_FILE=~/.config/mempalace-restic.pass
chmod 600 "$RESTIC_PASSWORD_FILE"

restic init
```

## Wing-scoped logical export

Procedural events and source records are archival only in logical exports.
JSONL/markdown/legacy import rejects them across the complete bundle before
writes, including clone/force modes: new drawer IDs cannot preserve immutable
references and digests. Use a coherent whole-palace physical snapshot instead.
The logical exporter currently reads Chroma SQLite, not SQLite-exact.
It refuses native escaped stored-text rows before writing a bundle rather
than exporting their encoded representation as ordinary source text.

`restic` backup is **physical and whole-palace only** — wings share the same
ChromaDB collections, HNSW index, and SQLite databases, so a file snapshot cannot
isolate one wing. When you need *one wing* (to archive, move, or clone it), use
the **logical** exporter [`scripts/palace_wing.py`](scripts/palace_wing.py), which
reads a wing's contents straight from the palace SQLite and writes either a
portable JSONL bundle or a human-readable markdown directory.

Wing exports do not export the task journal. Durable tasks require the
whole-palace logstream/artifact recovery unit above.

```bash
# Export needs NO restic and NO mempalace import — it reads the palace SQLite directly.
# --palace is the mempalace HOME dir (~/.mempalace), NOT the nested palace/ dir.
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" export <wing> --out wing-<wing>.jsonl
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" export copilot-mempalace --palace ~/.mempalace

# Human-readable markdown directory (preserves supported bundle text/newlines):
"$MPY" "$BACKUP_SCRIPTS/palace_wing.py" export <wing> --format md --out backups/mempalace-wings
```

For wing export and import, `--data-path <DATA>` overrides the path environment
and HOME config. MemPalace 3.12 recognizes `MEMPALACE_PALACE_PATH`, then
`MEMPALACE_PALACE`, then `MEMPAL_PALACE_PATH`; 3.8 ignores the middle alias.
With an unrecognized or missing runtime and that middle alias set, supply
`--data-path` rather than guessing which alias the server understands.

For MemPalace 3.12, a DATA-local KG with triples or entities wins. An empty or
absent DATA graph can fall back to a populated historical state KG for the
default palace; if both contain data, DATA wins. With custom DATA, server launch
mode can change the fallback. MemPalace 3.8 can also select different graphs
depending on launch mode even when DATA has rows. In these ambiguous cases,
and for an unrecognized runtime with an existing KG file or KG writes, the helper
requires `--kg-path` selecting the server's DATA-local, HOME-level, or
current-user state KG. An unreadable selected graph is an error, not a reason
to silently select another. Explicit selection does not merge or delete graphs.
Wing export still works without importing MemPalace when the graph is selected
explicitly.

A bundle contains: **drawers** (multi-chunk drawers reassembled), **best-effort
KG triples** (only those whose `source_drawer_id` resolves to the wing — others
are counted and skipped in the manifest `kg_note`), and **tunnels** that touch the
wing. Closets are **not** exported — they regenerate from drawers on import.

The wing argument selects a **literal stored name** in this exporter, not the
native reader's expanded ordinary wing aliases. Inspect taxonomy and export
each intended stored spelling; a native alias search returning drawers does
not prove one logical bundle includes them all. Native canonicalization of new
wing writes does not rename historical drawers.

`--format md` writes `<out>/<wing>/` with **one markdown file per drawer**
(verbatim content under an HTML metadata header), structured `kg.jsonl` /
`tunnels.jsonl`, and a `manifest.json` index. One-file-per-drawer keeps drawer
boundaries unambiguous — unlike the legacy one-file-per-room OneDrive export,
which merged drawers and forced heuristic re-splitting on import. Both formats
import via the same `palace_wing.py import` (auto-detected); see
`mempalace-restore`.

**This is a logical bundle, not a byte snapshot.** Chunk reconstruction and
replay do not preserve embeddings, IDs, revision JSONL, hallway state, salience,
all timestamps or source-encoding/byte stamps. Only the supported bundle fields
and topic/hall/type/date extras travel through replay; a markdown body retaining
CR/LF does not turn it into an original-source-byte backup. Native
`mempalace_get_drawer(include_source_bytes=True)` can return base64 for encoded
drawer text when its source-encoding stamp permits; missing bytes or a
`source_bytes_note` are limitations, not permission to guess the original.
For full physical fidelity, retain the whole palace.
It is complementary to restic:
use restic for whole-palace disaster recovery, and the wing bundle for
per-wing archival, migration, or cloning. Import is documented in the
`mempalace-restore` skill.

## Helper script

The helper uses stdlib SQLite, preserves HOME versus DATA semantics, and passes
the actual DATA directory to MemPalace CLI operations. Restore defaults to
validation in private staging, without stopping/touching the live target.
Publication preserves HOME's `locks/` and `server/` control directories.

```bash
export RESTIC_REPOSITORY=/mnt/backup/mempalace-restic
export RESTIC_PASSWORD_FILE=~/.config/mempalace-restic.pass

"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" backup --offline --require-logstream
"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" checkpoint --require-logstream # not quiescence proof
"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" verify # restic check + repair-status
"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" --dry-run backup --offline
```

Restore lives in the same script (see the `mempalace-restore` skill):
`"$MPY" "$BACKUP_SCRIPTS/palace_backup.py" restore <snapshot> --in-place --offline`.
Developer tests are repository-only under `tests/mempalace-backup`, not shipped
with the installed skill. From the repository root, use a preprovisioned
Python 3.11+ `TEST_PY` with pytest 8.4.2 and sidecar production dependencies:

```bash
export PYTHONDONTWRITEBYTECODE=1
MPTASK_TEST_TMPDIR="$SESSION_FILES" TMPDIR="$SESSION_FILES" \
  "$TEST_PY" -W error -m pytest --basetemp "$SESSION_FILES/pytest-backup" \
  tests/mempalace-backup -q
```

`SESSION_FILES` must already exist outside the repository; pytest clears only
the dedicated disposable basetemp child, never the session directory itself.
Root pytest configuration supplies imports without `PYTHONPATH`. The backup
subtree's fixtures isolate HOME/USERPROFILE and palace overrides for each test.
See `tests/README.md` in the checkout for full-suite prerequisites and existing
integration gates; a partial environment is not full-suite validation.

## See also

- [`scripts/palace_backup.py`](scripts/palace_backup.py) — tested Python backup/restore helper.
- [`scripts/palace_wing.py`](scripts/palace_wing.py) — wing-scoped logical export/import.
- [`references/palace-layout.md`](references/palace-layout.md) — HOME vs `palace/` layout and the Chroma-vs-KG path footgun (read before touching `--palace`).
- [`references/restic-cheatsheet.md`](references/restic-cheatsheet.md) — compact restic command reference.
- `mempalace-restore` — recovery workflow, including restore-side `mempalace repair` / `repair-status`.
- `skills/mempalace/references/hnsw-recovery.md` — HNSW drift/index recovery background.
