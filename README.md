# AI-assisted memory (MemPalace)

[![CI](https://github.com/et1975/copilot-mempalace/actions/workflows/ci.yml/badge.svg)](https://github.com/et1975/copilot-mempalace/actions/workflows/ci.yml)

Copilot customization pack that turns [MemPalace](https://github.com/mempalace/mempalace) into the agent's default memory.
Three hard rules — recall before external fact-finding, save every new fact, end-of-turn diary — plus a `PreToolUse`
audit hook that nags when an external tool is about to run without a prior `mempalace_search`.

> [!IMPORTANT]
> **Dreaming requires a custom MemPalace build with two unmerged upstream PRs.**
> [MemPalace/mempalace#1950](https://github.com/MemPalace/mempalace/pull/1950)
> supplies drawer salience for pruning.
> [MemPalace/mempalace#1951](https://github.com/MemPalace/mempalace/pull/1951)
> supplies duplicate detection for merge and verification. Official 3.13.0
> is not equivalent. Use the [verified combined wheel](tests/README.md#mempalace-wheel)
> for both the Python scripts and the hub. Maintainers can
> [refresh and publish the wheel](tests/README.md#refresh-the-combined-build)
> as upstream changes, without waiting for either PR to merge.

## What's Included

- **[copilot-instructions.md](copilot-instructions.md)** — Rule 1 (read-first), Rule 2 (save-every-fact),
  Rule 3 (end-of-turn diary), routing between MemPalace and Copilot's built-in `/memories/`, and a "memory
  checkup" workflow. Drop into your home or repo `copilot-instructions.md` (concatenate or replace).
- **[skills/mempalace/SKILL.md](skills/mempalace/SKILL.md)** — full skill: 30 MCP tools (read/write/tunnels/KG/diary),
  proactive vs reactive use, mining hygiene, HNSW drift recovery, auto-save hook notes.
- **[MemPalace Tasks sidecar](sidecar/README.md)** — optional, separately installed
  Python Streamable HTTP MCP service with a harness-launched stdio frontend for
  durable tasks, dependencies, atomic claims/discoveries, cooperative native
  session ownership and managed-host renewable fenced leases. Schema 2 replays the MemPalace logstream as its sole durable task/recovery
  store, with a fresh fenced epoch
  per owner startup and disposable local runtime/discovery files. Foreground
  hosting requires no service manager. `mempalace-tasks mcp --config CONFIG`
  uses the schema-2 lifecycle policy: launcher mode opts into autostart/reuse of
  one shared HTTP owner; external mode only connects. Closing a frontend leaves
  that owner running.
  Includes authenticated `connect`, read-only `status` / `list` / `show` /
  `history` / bounded `watch`, a
  [task-safety skill](skills/mempalace-tasks/SKILL.md), and an opt-in
  [workflow agent](agents/palace-task-workflow.agent.md). The
  [per-goal native fleet workflow](sidecar/README.md#per-goal-native-fleet-workflow)
  keeps native `/fleet` as orchestrator and requires explicit tracking for each
  goal; `/fleet execute and track this as a goal` is sufficient opt-in, while
  ordinary fleet prompts remain untracked. An approved native plan is retained as
  an exact artifact plus a searchable memory index, then materialized through
  atomic task/dependency publications rather than one giant prose goal.
  Task and MemPalace storage interaction uses the separate, server-qualified MCP
  tools.
  Cooperative native mode uses `mptask_native`: the issuing session UUID is
  enrolled atomically with a goal, the native parent reserves attempts before
  dispatch and binds actual returned agent IDs. No separate coordinator, actor
  provisioning or supervisor is required. The UUID is an identifier, not a secret;
  existing authenticated MCP remains the trust boundary. Explicit reconciliation
  and session transfer handle interruption without heartbeat timers or retry on
  silence. Acceptance evidence and sealed durable closure finish the goal.
  Rejected open proposals can be cancelled in place without admitting or
  dispatching them; active/uncertain attempts still require reconciliation.
  Content-only native updates clear resolved holds/defer on wanted open work.
  Session takeover is a bounded root-only ownership change; inherited active
  attempts need individual release/reconciliation, never silent adoption.
  Missing native API/version is a blocker, not a reason to use another store.
  This is cooperative workflow support, not physical containment/effect-settlement
  proof or automatic queue subscription. Existing managed goals keep their own
  actor/host/lease/fencing requirements and are never silently converted.
  Ordinary untracked `/fleet` remains unchanged. Linux process supervision is
  optional and separate; macOS/Windows hosting code exists but native
  certification remains unrun. Only the current journal-backed authority is
  supported; there is no original-runtime or old-format compatibility mode.
  Ordinary memory filing does not require this service. See its [recovery
  contract](sidecar/README.md#recovery-and-coherent-palace-backuprestore) before
  changing an existing deployment.
  For installation, use the [task setup quick-start](sidecar/setup.md): one
  Python-native `mempalace-tasks setup configure` / `enable` / `check` workflow
  covers configuration, explicit initialization, Copilot registration and
  actual MCP readiness. No additional .NET runtime is needed.
- **[skills/dreaming/SKILL.md](skills/dreaming/SKILL.md)** — offline consolidation ("dreaming"): a 5-phase
  pipeline (harvest → adjudicate → review → adopt → verify) that merges near-duplicate drawers and resolves
  adjudicated KG contradiction/staleness candidates between sessions, plus constructive `reflect`
  (distillations, connections, tensions and generalizations); `pattern` aliases its recurrence-gated
  `converge` kind over original diary/session observations. `prune` / `forget` provides reversible
  archive-before-delete cleanup of low-salience drawers.
  Cognition stays in the agent, mechanics in Python scripts
  ([`skills/dreaming/scripts/`](skills/dreaming/scripts/)), storage in mempalace. The optional read-only
  `dream_sessions.py` adapter uses Copilot's host session store as a richer pattern substrate.
  Both merge and prune archive full originals before sanctioned deletion; semantic preservation still
  requires review. Re-harvest measures residual work, not a guaranteed global fixpoint. Existing KG
  premise loading can reconcile legacy provenance and ontology candidate commands explicitly write,
  so the whole pipeline is not strictly read-only. Recorded use can protect
  a drawer from pruning; no recorded use is not a reason to delete it.
  See [`skills/dreaming/references/pipeline.md`](skills/dreaming/references/pipeline.md) for the contract.
- **[Repository procedural guidance](skills/dreaming/references/procedural.md)** —
  `guidance_drafts` is on by default for eligible Git sessions. After ordinary
  recall, the dispatcher can offer confidence-graded advice and file review
  pointers, not enroll rules or infer feedback. [Opt out before launching](#step-1--copy-or-symlink-the-customization-pack).
  Procedural storage uses the MemPalace hub only, including on Chroma.
  `procedural-review` is part of the default dreaming survey.
- **[skills/contemplate/SKILL.md](skills/contemplate/SKILL.md)** — on-demand deductive reasoning over the
  MemPalace KG: run `derive` inline when the user asks what follows, then adjudicate
  `materialize` / `skip` / `reject_rule` candidates. It shares the same Python mechanics in
  [`skills/dreaming/scripts/`](skills/dreaming/scripts/) and documents the derive contract in
  [`skills/contemplate/references/derive.md`](skills/contemplate/references/derive.md).
- **[skills/mempalace-backup/SKILL.md](skills/mempalace-backup/SKILL.md)** — safely back up the local palace with
  [`restic`](https://restic.net/): quiesce writers, capture a coherent physical
  palace cut including the resolved data directory and committed SQLite/WAL state,
  preserve palace provenance (including `palace/.mempalace/origin.json`), verify,
  and prune. The current helper refuses data roots outside the selected HOME
  backup root rather than omitting them. Local repos
  only, on demand. Ships a tested Python helper
  ([`scripts/palace_backup.py`](skills/mempalace-backup/scripts/palace_backup.py)) that
  needs no `sqlite3` CLI, plus a [restic cheatsheet](skills/mempalace-backup/references/restic-cheatsheet.md).
  Its [backup tests](tests/mempalace-backup/test_palace_backup.py) are repository-only,
  not shipped with the installed skill.
  For **per-wing** archival/migration/cloning (which restic cannot do, since wings share physical storage), it also
  ships [`scripts/palace_wing.py`](skills/mempalace-backup/scripts/palace_wing.py) — a logical wing export/import that
  reads the palace SQLite directly into a portable JSONL bundle and replays it back.
- **[skills/mempalace-restore/SKILL.md](skills/mempalace-restore/SKILL.md)** — restore / disaster-recovery
  counterpart: offline, reversible private-staging restore with explicit
  validation before publication/reconnection.
  For journal-mode tasks, offline exclusion and a staged epoch barrier precede
  publication and fresh owner activation. Preserve `logstream.sqlite3`, required
  artifacts and `replica.json`; no matching sidecar pending/head/clock backup set
  is required. Restore does not undo external effects. The runbook owns the
  exact helper flags and current platform/refusal limits.
  Scenario runbook in [references/disaster-recovery.md](skills/mempalace-restore/references/disaster-recovery.md).
- **[hooks/mempalace-hooks.json](hooks/mempalace-hooks.json)** — the single
  registration for [dispatch.py](hooks/dispatch.py). It routes events to
  reflex, steering (disabled by default), procedural and save handlers.
- **[hooks/palace-reflex.py](hooks/palace-reflex.py)** —
  `PreToolUse` audit hook. Maintains a per-session ring buffer of recent tool calls under `$TMPDIR`. Fires when
  a trigger tool runs without a recent `mempalace_search`, injecting a one-line reminder via
  `hookSpecificOutput.additionalContext`. Non-blocking — audit, not gate. Triggers: `fetch_webpage`,
  `open_browser_page`, `read_page`, `github_repo`, `github_text_search`, `semantic_search`, `runSubagent` with
  `agentName == "Explore"`, second-or-later `grep_search`/`file_search` in the same window, and
  `run_in_terminal` commands matching broad-probe patterns (`find ./…`, `grep -r/-R`, `ls -*R`, `locate`,
  `(apt-cache|brew|npm|pip|cargo|gem) search`).
- **[hooks/copilot_transcript.py](hooks/copilot_transcript.py) +
  [hooks/copilot_capture.py](hooks/copilot_capture.py)** —
  `Stop` + `PreCompact` + `SessionEnd` **save** hooks (the automated counterpart to the read-first nudge).
  The stdlib adapter validates Copilot's `events.jsonl` and invokes its companion helper with an
  explicitly configured, already-provisioned `MEMPALACE_PYTHON` interpreter. The helper files
  deterministic `copilot-observation-v2` envelopes through MemPalace's installed stdio MCP dispatcher,
  not raw tool handlers. Bounded, lossless parts retain original user/assistant text,
  session/message IDs, roles, timestamps and content hashes.
  It uses `data.content`, not injected `transformedContent`; tool events are not captured.
  This is not the sweep CLI, the upstream hook's bounded diary snippet, or detached mining.
  `Stop` means the main agent finished a **turn**, not that the CLI exited; capture runs after
  15 new user messages since the last confirmed capture. `PreCompact` and `SessionEnd` flush
  pending messages regardless of that interval, including an assistant-only tail.
  Observations go into the source session's derived project wing and `diary` room.
  The installed **hooks** policy must permit the supported MCP route, whose normal writer
  admission still applies. A daemon-selected route is explicitly unsupported; there is no
  silent fallback or daemon auto-start.
  The dispatcher adapts `agentStop`, `preCompact` and `sessionEnd` for capture.
  POSIX-only (`python3` `command`); Windows is untested. See
  [save-hook verification](#verifying-the-save-hook) for lifecycle and notification limits.
- **[hooks/task_steering.py](hooks/task_steering.py) +
  [hooks/hooks.config.example.json](hooks/hooks.config.example.json)** — optional
  parent-side steering for [tracked native goals](sidecar/README.md#native-lifecycle). Off without a
  config. Subagent tool events (carrying an agent ID) only update per-agent call/failure counters.
  Parent prompt/tool events read a throttled `mempalace-tasks list --needs-attention --json` view and
  inject one reassessment prompt per over-estimate task, attempt and level for this session.
  Advisory only: never blocks, never mutates tasks, and fails open with no output.
- **[memories/mempalace-first.md](memories/mempalace-first.md)** — terse auto-loaded reflex stub designed for
  Copilot's user memory (`/memories/`). First 200 lines of user memory are auto-loaded into every conversation,
  so the rule is in context even when the full instructions get pushed out.

## Requirements

- The [custom MemPalace build](tests/README.md#mempalace-wheel) with both
  unmerged PRs above. Check `mempalace status` for the selected palace and
  verify that the running hub lists `mempalace_drawer_salience` and
  `mempalace_find_duplicates`. Hook installation does not install or start the hub.
- MemPalace exposed as an MCP server in your harness — see [Step 0](#step-0--register-mempalace-as-an-mcp-server) below.
- Python 3 on `PATH` (for the hook). If Python is missing, the adapter cannot run or report capture status.
- For save hooks, `MEMPALACE_PYTHON` must name the absolute path of an executable Python
  interpreter with the compatible MemPalace APIs and model prerequisites already provisioned.
  Configure it in the CLI environment or each installed dispatcher command as shown below. Neither the
  adapter nor helper downloads/installs dependencies or guesses an interpreter from a CLI launcher.
- For the backup/restore skills only: [`restic`](https://restic.net/) on `PATH`
  (`zypper in restic`, `apt install restic`, `brew install restic`, …).
- For the optional Tasks sidecar: Python **3.11+**, MCP SDK **1.30.0**, and
  Windows-only **`pywin32==311`** in its hash-pinned universal requirements lock.
  Actual validation ran on Linux/Python 3.12, not native macOS/Windows.
  [Offline preparation](sidecar/README.md#requirements-and-offline-setup) uses
  preprovisioned artifacts; service startup never builds/downloads packages.

## Tests

All tests and test-only helpers live under the repository-root [`tests/`](tests/README.md),
separate from deployed hooks, skills and sidecar packages. Pytest is the canonical
runner; root configuration supplies import paths without `PYTHONPATH` or changing
into production directories. See the [test guide](tests/README.md) for setup,
suite selectors, existing integration gates and package-content checks.

[GitHub Actions CI](.github/workflows/ci.yml) runs the full suite serially on
Ubuntu 24.04 / Python 3.12, including the offline wheel/sdist roundtrip.
See [CI coverage and provisioning](tests/README.md#github-actions-ci) for triggers,
isolated storage and the separate prerequisite-preparation step.

Commands below run from the repository root. `TEST_PY` must select a preprovisioned
Python 3.11+ interpreter with pytest 8.4.2 (`requirements-test.txt`); the full suite
also requires sidecar production dependencies and the existing MemPalace/local
model prerequisites. Its offline package regression requires preinstalled `uv`
and sidecar build-system prerequisites in `TEST_PY` (`setuptools>=68`, plus
`wheel` if required by the chosen backend), separate from runtime dependencies.
A partial environment is not full-suite validation; tests do not install or
download missing prerequisites.
`SESSION_FILES` must be an existing external session artifact directory. Each
pytest `--basetemp` names a disposable child, never that directory itself.

## Procedural guidance and review

With the [dispatcher installed](#step-1--copy-or-symlink-the-customization-pack),
`sessionStart` checks an unambiguous GitHub `origin`, palace and project wing
once per private session. Healthy `has_rules:false` means no deliverable rules:
no automatic guidance or draft. Shared sessions and unsafe or unavailable
discovery abstain. To disable just this handler, launch with
`COPILOT_MEMPALACE_HOOKS_DISABLE=procedural`. Deleting its dispatcher config
restores defaults, **not** an opt-out.

An explicit wing wins. Otherwise reuse the unique canonical match across
remote, main worktree and observed `has_remote` aliases; propose the normalized
directory name if none matches. Ambiguity stops delivery. Reads include legacy
spellings without moving drawers. Within the wing, `procedural` holds events,
`procedural-sources` original witnesses, `procedural-receipts` separately
consented history and `procedural-drafts` review pointers without prompt text.
Non-procedural dreaming keeps its existing storage access; merge/prune fail
closed without [server-side protection checks](skills/dreaming/references/procedural.md#storage-and-support-boundary).
Destructive adoption needs exclusive maintenance. Hub search
may potentiate salience; neither salience nor access counts are evidence.

Ordinary recall remains the baseline for current work, including **untracked
activities and procedural-off sessions**. Before the relevant decision, the
[context view](skills/mempalace/SKILL.md#before-decision-context-view) presents
source, type, scope, relevance, full conditions/exceptions and validation limits.
Live instructions keep their actual rank; retrieved instructions are history.
Facts/decisions and accepted, fallible lessons need current provenance and fit,
not procedural enrollment or maturity. Same-repository reuse is not automatic
fit, and foreign procedural success is not target consent or proof.

The [manual delivery protocol](skills/dreaming/references/procedural.md#manual-delivery-in-ordinary-work)
uses ordinary recall, explicit task-bound guidance, full reading and fresh
use-checks before action. Context/permission/source changes and compaction
require independent refresh. Offered, read, intended, performed and helpful
are distinct; optional separately consented receipts record only agent-reported
history. Advice/receipt refusal never suppresses independent ordinary context.
The automatic offer grants no permission to act, run trials or persist receipts.

Use `dream_procedure.py impact --palace PATH --wing PROJECT --repository owner/repository`
to inspect recorded evidence without enabling advice. The report separates stored
receipt/application history and explicit outcomes from scoring and unmeasured
activity; missing records do not establish that advice was never used.
Neither inventory counts nor recorded successful outcomes establish causal benefit
or time saved. See the [reporting contract](skills/dreaming/references/procedural.md).

First run the deterministic procedural
tests on throwaway storage, using `TEST_PY` with the existing MemPalace/model
prerequisites:

```bash
export PYTHONDONTWRITEBYTECODE=1
DREAMING_TEST_TMPDIR="$SESSION_FILES" TMPDIR="$SESSION_FILES" \
  "$TEST_PY" -m pytest --basetemp "$SESSION_FILES/pytest-procedural" \
  tests/dreaming/test_dream_procedure.py \
  tests/dreaming/test_procedural_replay.py -q
```

After separate user approval, enroll a small set of repository-specific rules
with three distinct original supporting sessions. Retrieve a bounded support/
contrast packet, explicitly review each item, then try approved candidates only
with `guidance --include-candidates` on safely bounded work. Record specific
attributed outcomes, not task-success or retrieval counts. Default guidance
waits for eligible established/proven maturity; use `explain` for abstention.
The [reference](skills/dreaming/references/procedural.md) includes executable
commands, exact artifact schemas and `--prepare` digest handling.

Confidence is separate from maturity. With reliable dates and no adverse
signals, eligible established/proven advice is `high` through seven days
since human approval or dream `holds`, `medium` through day 30, then `low`.
Treat **low as a hypothesis to verify**, not an action guide. Age does not
expire advice. The [procedural-review task](skills/dreaming/references/procedural.md#procedural-review)
can refresh or lower confidence without human approval. Replacement,
retirement and maturity changes proposed by dreaming require human approval.

Chronological synthetic replay checks no lookahead, unsafe delivery, feedback
inflation or output-budget violations. It reports coverage/abstention against
an unscored evidence-only baseline, **not production superiority or CASS parity**.
Declared-fixture delivery traces retain inputs, source references and observable
before-decision ordering; they establish protocol conformance in those fixtures,
not universal host/agent compliance, empirical usefulness or causal credit.
Disable the handler and stop procedural commands to roll back behavior; retain events and protected
source drawers, including retired rules and counterexamples. External deletion
is not prevented and no cross-drawer transaction/global snapshot is claimed.

## Install

### Choose the installation scope

**Memory-only:** follow the MCP and customization-pack steps below.
**Task tracking:** also follow the [task setup quick-start](sidecar/setup.md).
Installing an executable or copying a skill does not configure a task authority,
register its tools, or prove that a native worker supervisor exists. A task
installation is ready only after the setup check confirms the configured
authority and its advertised MCP tools; an already-open session must load the
new registration separately.

### Step 0 — Register MemPalace as an MCP server

The skill, hook, and instructions all assume the agent can see `mempalace_*` tools. They aren't wired by default —
register the server once per harness. The canonical command (`mempalace mcp` prints the latest form) is:

```
mempalace-mcp
```

Use the custom build's binary on `PATH` or its absolute path.

**GitHub Copilot CLI:**

```bash
copilot mcp add mempalace -- mempalace-mcp
# verify
copilot mcp list | grep mempalace
```

**VS Code / Copilot Chat** — edit `~/Library/Application Support/Code/User/mcp.json` (macOS) /
`%APPDATA%\Code\User\mcp.json` (Windows) / `~/.config/Code/User/mcp.json` (Linux):

```jsonc
{
  "servers": {
    "mempalace": {
      "type": "stdio",
      "command": "mempalace-mcp"
    }
  }
}
```

Restart the harness, then confirm `mempalace_*` tools appear in the agent's toolset (in VS Code: open the Copilot
Chat tool picker; in the CLI: `copilot mcp get mempalace`). Other harnesses (Claude Code, Cursor) use the same
`mempalace-mcp` command in their respective config files — see [`skills/mempalace/references/harness-config.md`](skills/mempalace/references/harness-config.md).

Optional: pin a non-default palace location with `mempalace-mcp --palace /path/to/palace`.

#### Optional Tasks registration

The task service is a separate, opt-in registration named `mempalace-tasks`.
First provision its [installed package/environment](sidecar/README.md#requirements-and-offline-setup),
schema-2 configuration, accepted genesis and private credentials. Register
`mempalace-tasks mcp --config /absolute/path/tasks.json` as the long-lived stdio
command; see the [generic configuration and verified Copilot CLI registration
example](sidecar/README.md#registration-examples). Copying this pack does not
install it, initialize task state or register a server.

The config's `launcher` lifecycle permits autostart/reuse; default `external`
requires an already running owner. [Direct HTTP registration](sidecar/README.md#direct-streamable-http-alternative)
remains available. Neither transport automatically wires native `/fleet`
execution, and no service manager is required.

### Step 1 — Copy or symlink the customization pack

The CLI uses `${COPILOT_HOME:-$HOME/.copilot}`. Before updating, stop active
sessions and back up local settings, including interpreter paths, opt-outs and
legacy registrations. Replace any existing symlinks to this pack's hook helpers
or dreaming skill with real copies; never copy through links into a checkout.
Keep other packs' hooks and merged instructions intact.

```bash
# 1.1 First install only: merge the instructions
root="${COPILOT_HOME:-$HOME/.copilot}"
mkdir -p "$root/skills"
cat copilot-instructions.md >> "$root/copilot-instructions.md"

# 1.2 Skill
ln -s "$(pwd)/skills/mempalace" "$root/skills/mempalace"

# 1.3 Install or update the runtime and its single registration together
root="${COPILOT_HOME:-$HOME/.copilot}"
dest="$root/hooks"
mkdir -p "$dest" "$root/skills"
cp -R skills/dreaming "$root/skills/"
cp -R hooks/_hooklib hooks/handlers "$dest/"
# Older installs linked this helper into a checkout. Do not write through it.
if [ -L "$dest/palace-reflex.py" ]; then rm "$dest/palace-reflex.py"; fi
cp hooks/dispatch.py hooks/procedural_context.py hooks/task_steering.py \
   hooks/palace-reflex.py hooks/copilot_transcript.py hooks/copilot_capture.py "$dest/"
# Remove only this pack's old registrations, not configuration files.
rm -f "$dest/palace-reflex.json" "$dest/mempalace-save.json" \
      "$dest/task-steering.json" "$dest/procedural-context.json"
cp hooks/mempalace-hooks.json "$dest/"
```

The CLI sets `COPILOT_HOOK_DIR` for each command. Keep just one copy of
`mempalace-hooks.json` across loaded hook directories. If a legacy registration
remains beside it, the dispatcher warns once per session and skips that handler.
Hooks use `python3` and the standard library; procedural commands use the
matching installed `skills/dreaming/scripts` runtime, not an older checkout.

Set `MEMPALACE_PYTHON` to the absolute executable path of a pre-provisioned
MemPalace interpreter in the CLI's launch environment. Alternatively add an
`env` field to **each command object** in the installed registration, not to
the JSON root. Reapply local settings after updates:

```json
"env": {
  "MEMPALACE_PYTHON": "/absolute/path/to/preprovisioned/bin/python"
}
```

Save requires that explicit setting; procedural discovery can also use
`~/.local/share/uv/tools/mempalace/bin/python`. Neither installs dependencies
nor starts the hub. The save path does not use `MEMPALACE_BIN`.

**Before restarting**, migrate opt-outs. Without configuration, reflex and
save run, steering is off, and eligible Git sessions use `guidance_drafts`.
Use a private (0600), non-linked `$root/hooks/mempalace-hooks.config.json`,
or set `COPILOT_MEMPALACE_HOOKS_CONFIG` to a private config path. To turn
procedural advice off:

```json
{"version":1,"handlers":{"procedural":{"enabled":false}}}
```

Alternatively set `handlers.procedural.config` to `{"mode":"off"}` or
`{"path":"/absolute/private/legacy-config.json"}`. This is the old **config**,
not the registration. Its explicit `off` mode or exact worktree mappings still
apply. A missing dispatcher config uses the defaults, even when selected by
`--config` or `COPILOT_MEMPALACE_HOOKS_CONFIG`. An unreadable or invalid
dispatcher config disables procedural and steering. A missing legacy config
referenced by `handlers.procedural.config.path` keeps procedural off.
For a temporary opt-out, set
`COPILOT_MEMPALACE_HOOKS_DISABLE=procedural` before launching the CLI.

For the optional [per-goal task workflow](sidecar/README.md#per-goal-native-fleet-workflow),
copy or link `skills/mempalace-tasks/` into `~/.copilot/skills/` and
`agents/palace-task-workflow.agent.md` into `~/.copilot/agents/` using the same
customization pattern. These are prompt guidance, not a supervisor or task-service
installation; [Tasks registration](#optional-tasks-registration) and each goal's
tracking opt-in are separate.

Keep this checkout's skill, reference files and agent as the canonical sources.
When using copies, update the installed skill directory and agent together and
compare them with the checkout before declaring deployment complete; editing only
`~/.copilot/` does not deliver a repository change. Preserve local customizations
before replacing copies. Refresh the MemPalace section of merged instructions
without overwriting instructions contributed by other packs.

For optional parent-side task steering, use the `steering` section of
[hooks.config.example.json](hooks/hooks.config.example.json). Set
`handlers.steering.enabled` to `true` and supply the CLI argv prefix and
private state directory in `handlers.steering.config`. Do not register a
separate hook. This does not enroll a task or change the tracking opt-in.

### Seeding Copilot user memory

The auto-loaded reflex stub in `memories/mempalace-first.md` is meant for Copilot's `/memories/` store,
which is managed by the agent (not the filesystem). Ask Copilot once: *"create `/memories/mempalace-first.md`
with the content of `memories/mempalace-first.md` from this repo."*

## Verifying the hook

```bash
# Trigger condition: fetch_webpage without a prior mempalace_search → should print the reminder JSON
echo '{"session_id":"test","tool_name":"fetch_webpage","tool_input":{},"hook_event_name":"PreToolUse"}' \
  | python3 hooks/palace-reflex.py

# Satisfied: after a mempalace_search, the same call is silent
echo '{"session_id":"test","tool_name":"mempalace_search","tool_input":{},"hook_event_name":"PreToolUse"}' \
  | python3 hooks/palace-reflex.py
echo '{"session_id":"test","tool_name":"fetch_webpage","tool_input":{},"hook_event_name":"PreToolUse"}' \
  | python3 hooks/palace-reflex.py

# Broad terminal probe inside run_in_terminal → reminder fires (use a fresh session id)
echo '{"session_id":"probe","tool_name":"run_in_terminal","tool_input":{"command":"grep -r foo ."},"hook_event_name":"PreToolUse"}' \
  | python3 hooks/palace-reflex.py
```

The first call prints the reminder; the second pair is silent; the broad-probe call prints the reminder.

## Verifying the save hook

Use the prepared `TEST_PY` and external `SESSION_FILES` described in
[Tests](#tests), from the repository root. Optional MemPalace parser integration
checks retain their existing prerequisite-based skips; report these separately
from passing tests.

```bash
export PYTHONDONTWRITEBYTECODE=1
export TMPDIR="$SESSION_FILES"
export DREAMING_TEST_TMPDIR="$SESSION_FILES"
"$TEST_PY" -m pytest --basetemp "$SESSION_FILES/pytest-hooks" tests/hooks -q

# After installation, verify both Python files match this checkout.
COPILOT_HOOKS_DIR="${COPILOT_HOME:-$HOME/.copilot}/hooks"
cmp hooks/copilot_transcript.py "$COPILOT_HOOKS_DIR/copilot_transcript.py"
cmp hooks/copilot_capture.py "$COPILOT_HOOKS_DIR/copilot_capture.py"
# Expected local JSON differences: the per-hook MEMPALACE_PYTHON env fields only.
diff -u hooks/mempalace-hooks.json "$COPILOT_HOOKS_DIR/mempalace-hooks.json"
```

The JSON comparison normally exits 1 for those intentional interpreter additions;
review any other difference rather than overwriting local settings blindly.
The config regression covers version 1, all three capture events, and command
resolution against an isolated fixture adapter under default, empty and custom
`COPILOT_HOME` values. It does not invoke live memory writes or prove that an
already-running CLI has loaded the registration. Start a fresh disposable CLI
session after installation when checking actual lifecycle dispatch.
Isolated SQLiteExact integration exercises the actual fresh-process installed
MCP dispatcher and writer admission, substituting only deterministic embeddings.
This validates that runtime boundary, not production-model behavior or observation
of a live host's exit callback.

The [official hook contract](https://docs.github.com/en/copilot/reference/hooks-reference)
distinguishes these events:

| Registration | Capture opportunity | What it does not prove |
| --- | --- | --- |
| `agentStop` → `Stop` | Main-agent turn completion; capture after 15 unsaved user messages | CLI exit or capture of a short session's final tail |
| `preCompact` → `PreCompact` | Flush pending messages before context compaction, including assistant-only tails | A session-end callback |
| `sessionEnd` → `SessionEnd` | Flush pending messages at session termination, including graceful CLI exit | Delivery after an abrupt kill, crash or power loss |

`SessionEnd` supplies `hook_event_name`, `session_id`, ISO `timestamp`, `cwd`
and `reason`; the documented payload does **not** include `transcript_path`.
Use the single dispatcher registration; the save handler normalizes payloads.
The adapter resolves the transcript as
`$COPILOT_HOME/session-state/<session_id>/events.jsonl` (default home: `~/.copilot`).
Legacy payloads with an explicit `transcript_path` remain supported. Session identity,
message IDs, timezone-aware timestamps and safe paths are validated before capture; an explicit
path does not bypass those checks.
The authoritative project comes from `session.start.data.context.cwd`, not the
helper's working directory. A supplied callback `cwd` must agree after path
normalization; conflicting context fails instead of redirecting capture.
Only legacy sessions that entirely omit the `context` member may use an explicit
absolute callback `cwd`. Malformed modern context does not take that fallback.
The chosen project destination is pinned in session state across captures and
resumes; a changed destination is refused.
Final callbacks are best-effort; keeping incremental `Stop` and `PreCompact`
capture matters because abrupt termination cannot guarantee exit callbacks.

Observation envelopes use schema `copilot-observation-v2`. A message is split
deterministically into content parts of at most 10,000 characters, retaining its
session/event identity, role, timestamp, zero-based `part_index`, `part_count` and
the complete original text's `content_sha256`. To verify a message, gather every
part for that original event, order by index, concatenate the part content and
check the SHA-256 of its UTF-8 text. Parts are lossless storage units, not separate
independent observations or summaries.

The adapter writes `{}` to stdout and returns exit 0 for handled failures as well
as successful captures: it is not an agent-blocking policy gate. A content-free
JSON diagnostic on stderr reports `saved`, `skipped`, `failed` or `unknown`.
The per-session durable result, when available, is recorded in
`$COPILOT_HOME/session-state/<session_id>/mempalace-save/status.json`
(under `~/.copilot` by default); input, filesystem or locking failures may only
report stderr.
Exit 0 or `{}` alone is **not** evidence that capture succeeded.

`saved` means the adapter accepted a complete helper receipt for the pending
batch and advanced its confirmed transcript prefix. Status format **version 3**
retains the prefix digest, pinned project and bounded receipt metadata: batch
digest, first/last drawer IDs, wing, room, route `mcp` and part count. A multipart
message produces more parts than original messages; those counts are not interchangeable.
This is separate from the hook
registration's version 1. Incompatible saved state is refused, not silently reset.
A repeated unchanged callback skips already captured messages.
Timeout, a nonzero helper exit or an incomplete/unrecognized receipt can
leave an **unknown** write outcome. The adapter retains the pending intent in
`status.json` and the snapshot in the same directory's `pending.jsonl`, and blocks
automatic retry until explicit reconciliation. Do not delete these files to force
a retry: the earlier attempt may already have written some or all messages.
The snapshot contains original message text and can remain after confirmed capture;
protect it like the source transcript. Its existence alone does not mean an attempt
is unsettled: inspect the status's pending intent and outcome.
Recovery needs independent evidence of what actually committed before uncertain
state can be reconciled. This pack does not automatically settle unknown writes
or migrate older status formats.

The helper honors MemPalace's auto-save setting and resolves the **hooks**, not CLI,
write-routing policy. If policy requires a missing daemon, it reports
`daemon_required_unavailable`. If policy selects a running daemon, it reports
`daemon_capture_unavailable`: that installed runtime's daemon tool path lacks the
required writer admission. Neither case starts a daemon or falls back silently.

For a policy-permitted non-daemon route, the helper uses the installed stdio MCP dispatcher,
with its existing hub forwarding or guarded local writer admission. It does not
invoke a raw add-drawer handler or replace a collection writer. Read-only policy
and peer writer locks remain effective: an active non-hub writer can prevent
capture, yielding `writer_unavailable`; read-only rejection before any write yields
`capture_read_only`. Do not delete locks or bypass the dispatcher to force a save.
Resolve writer ownership and deployment policy explicitly; having a working
interactive MCP connection does not prove a fresh hook process can acquire a writer.

Missing interpreter/helper/APIs or palace are reported rather than installed or
initialized. A confirmed no-write failure or disabled auto-save can clear pending
intent without claiming a save; after the prerequisite is corrected, a future
callback can try again. There is no automatic retry scheduler, and an unknown
partial attempt remains held even after its original error disappears.
This path does not call the upstream
`mempalace hook run` silent-save/toast path. There is no promised desktop toast or
`systemMessage`. The CLI can display progress messages while a command hook runs,
but `SessionEnd` output is not processed into the model. Do not use visible exit
text or an injected follow-up message as the success criterion.
For end-to-end verification, use an isolated test palace and inspect persisted
observations and capture status after a turn, compaction and graceful exit rather
than sending synthetic save events to your live palace. Verify the recorded
project wing, `diary` room and drawer receipt against the original observation
envelopes; hook settings and registration alone do not prove persistence.

Captured transcripts are source evidence, not automatic reflection, accepted
lessons, procedural outcomes or causal credit for retrieved advice. The adapter
does not start feedback or dreaming. Review and any separately opted-in learning
workflow remain explicit.

## Harness compatibility

The **read-first audit** hook protocol matches Claude Code's: stdin JSON with `tool_name` / `tool_input` / `session_id`, stdout
JSON with `hookSpecificOutput.additionalContext` to inject context. Verified with VS Code Copilot Chat and
Copilot CLI. Should work in any harness that consumes the same shape (Claude Code, Cursor).
This context-injection behavior does not apply to the `SessionEnd` save hook.

The **save** hook is Copilot-CLI-specific: it validates Copilot session state and
uses the companion helper to file original observations through MemPalace's
installed stdio MCP dispatcher and writer-admission path. The upstream
`mempalace hook run --harness claude-code` configuration
for other harnesses is a different capture route; its diary/mining behavior is not
the full-message receipt contract described here.

## License

Apache 2.0 — see [LICENSE.md](LICENSE.md).
