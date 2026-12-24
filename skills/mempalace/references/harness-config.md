# Harness-specific MCP config locations

The same MemPalace server binary is registered in different files per harness:

| Harness | Config file |
|---|---|
| VS Code / Copilot Chat in VS Code | `~/Library/Application Support/Code/User/mcp.json` |
| GitHub Copilot CLI | `~/.copilot/mcp-config.json` (managed via `copilot mcp add/list/get/remove`) |
| Claude Code | `~/.claude/mcp.json` |
| Cursor | `~/.cursor/mcp.json` |

Canonical stdio command (any harness):

```
mempalace-mcp
```

Use the preprovisioned custom build's executable on `PATH` or its absolute
path, not the public distribution. Optional `--palace /path/to/palace`
to override the default `~/.mempalace`. Run `mempalace mcp` for the authoritative setup snippet.

## Optional task sidecar

The task service is an additional registration, not a replacement for
`mempalace-mcp`. Provision its installed package/environment separately, with
schema-2 configuration, accepted genesis and private credentials. Copying the
customization pack does not install, initialize or register the task service.
For the Python-native `mempalace-tasks setup configure` / `enable` / `check`
workflow, see the repository's [task setup guide](../../../sidecar/setup.md).
It requires the already prepared package, not a .NET runtime. Finish with
`check`, then load the registration in the affected harness session; a copied
skill, installed executable or saved registration alone does not prove readiness.

For harness-managed startup, register a stdio server named `mempalace-tasks`
using the preinstalled executable (an absolute executable path is recommended):

```text
mempalace-tasks mcp --config /absolute/path/tasks.json --timeout 10s
```

See the [generic stdio snippet and verified Copilot CLI example](../../../sidecar/README.md#registration-examples).
Do not register human `start` or `connect` commands as stdio servers: they emit
connection metadata, whereas `mcp` keeps stdout protocol-only. The config's
`lifecycle: "launcher"` opts into autostart/reuse of one shared HTTP owner;
`external` (default) only connects and fails if no ready owner exists. There is
no implicit init, migration, package installation or systemd requirement.

Each harness session runs a frontend, not a new stateful authority. EOF leaves
the shared owner running; human lifecycle operations remain explicit. The
optional timeout defaults to ten seconds per startup/upstream exchange, not
session lifetime. Tool schemas, arguments and results are forwarded unchanged;
no automatic mutation retry or epoch rewriting occurs. An owner change requires
explicit frontend reconnection, even with a fixed HTTP port.

[Direct Streamable HTTP](../../../sidecar/README.md#direct-streamable-http-alternative)
remains an alternative: explicitly start/host the owner, then register its exact
numeric-loopback `/mcp` URL. Fixed ports permit fixed URLs; `port: 0` needs fresh
authenticated discovery after restart. Stdio performs that discovery at frontend
startup. The direct HTTP registration needs a securely supplied
Bearer header from its private service-token file. Use the harness's supported
credential/configuration mechanism; do not commit tokens or paste them into
tasks. Copilot CLI exposes its MCP configuration manager through `/mcp`.

All sessions share one owner. The workflow agent's tool selectors assume
`mempalace-tasks` and `mempalace` aliases; keep those names aligned with actual
registrations. MCP connectivity alone does not supply a native fleet dispatcher
or host heartbeat/recovery adapter.

## Procedural context

Copilot CLI uses a **single** `hooks/mempalace-hooks.json` registration,
separate from MCP. Follow the [runtime installation and migration](../../../README.md#step-1--copy-or-symlink-the-customization-pack):
keep `dispatch.py`, `_hooklib/`, `handlers/` and all companion helpers together
in `COPILOT_HOOK_DIR`; install the complete `skills/dreaming/scripts/` tree
under `${COPILOT_HOME:-~/.copilot}`. Remove only this pack's four old
registrations, not private configs or other hooks. A leftover registration
beside the dispatcher suppresses that handler to avoid duplicate effects.

`python3` runs the dispatcher. Procedural discovery uses `MEMPALACE_PYTHON`
or the executable `~/.local/share/uv/tools/mempalace/bin/python` with the
custom build. Save requires the explicit setting. Procedural storage needs
the running MemPalace hub for `MEMPALACE_PALACE_PATH` or the configured palace;
no local backend fallback, install, hub startup or task sidecar is implied.
Hub search may update salience; that is not outcome evidence.

Dispatcher settings: `--config PATH`, then `COPILOT_MEMPALACE_HOOKS_CONFIG`,
then `${COPILOT_HOME:-~/.copilot}/hooks/mempalace-hooks.config.json`. Use a
private, non-linked file (0600). A **missing file at any selected path** means
defaults: reflex and save enabled, steering disabled, procedural
`guidance_drafts`. Invalid or unreadable dispatcher files keep reflex and
save defaults but disable steering and procedural.

To opt out of automatic procedural delivery and drafts, set
`COPILOT_MEMPALACE_HOOKS_DISABLE=procedural` before launch or use:

```json
{"version":1,"handlers":{"procedural":{"enabled":false}}}
```

Alternatively set `handlers.procedural.config` to `{"mode":"off"}` or
`{"path":"/absolute/private/legacy-config.json"}`. A missing or invalid
**referenced legacy config** keeps procedural off. A valid mapping requires
the exact worktree root, absolute interpreter/script paths and a private
state root (0700) outside the palace and repository. A legacy `off` remains
off. The standalone adapter requires its own config; don't register it too.

Automatic discovery needs POSIX `fcntl`, a private session and exactly one
local/worktree GitHub `origin` (HTTPS or Git SSH, no URL rewrites). It binds
the resolved root and lowercase `owner/repository` to one startup `precheck`.
The explicit project wing wins; otherwise use the unique alias/name match
or propose the normalized main worktree name. Never guess between wings.
`health:"ok"` with a resolved wing and `has_rules:false` skips guidance
and drafts. Shared sessions, uncertain pairing, missing runtime or private
state, unavailable hub, timeout and ambiguous scope stop automatic delivery.
Check startup diagnostics, correct the cause and start a new session; a prompt
does not reset a latch. A missing session ID or `fcntl` is a silent no-op.

The optional session-store path is ingestion input, not an operational
dependency for guidance/bookkeeping. Its configured absolute spelling remains
stable when the file or parent directory disappears. Before drafting, existing
components are checked for unsafe ownership, writable ancestors and symlinks;
an existing store must be private, regular and singly linked. Automatic drafts
do not read or pass this store. Only an explicit `draft --out` export can use
it or fall back to captured sources.

Only exact search names `mempalace_search` and `mempalace-mempalace_search` are
recognized. Unknown wrappers or semantically failed search results abstain.
Pre-tool bookkeeping preserves start-generation identity; post-tool output
offers a bounded private-packet pointer, not an acknowledgment or replacement
search result. For nonempty offers, Stop or PreCompact can file a review
pointer in the resolved wing's `procedural-drafts` room through the hub.
The pointer carries rule IDs, a repository-based summary and session/generation
reference, not prompts or turn quotes. The transport receipt stays in private
state. Shared or ambiguous worker identity latches automatic delivery
off; a new prompt does not prove older workers stopped. Manual commands remain
available.

Unavailable advice is not healthy empty guidance. Keep palace source/event records
and adverse history. Local transport receipts are not durable learning,
application reports or task state.

### Manual delivery and recovery

Ordinary recall and its before-decision context view work in untracked sessions,
with advice off, or when this adapter is unavailable. No task service or host
certification is needed for that path. Use the existing explicit `task-guidance`
and `use-check` commands only under current target consent; an emitted pointer
is an offer to read, not reading, intent, action or helpfulness.

After reading full conditions/exceptions and checking applicability, acknowledge
intent visibly. Recheck independently current identity/context/permissions and
sources immediately before each advised action if any tool/event/time intervened.
Task/constraint/repository/actor changes and compaction require a refreshed
context and packet, never adoption of another actor's packet or receipt.
Unknown procedural identity withholds procedures, not ordinary work.

This manual protocol does not certify native delivery or pinned cache slots.
Cached epochs cannot grant permission or defer revocation. Separately consented
historical receipts are optional; unwritten acknowledgment remains valid. An
uncertain receipt append retries the exact immutable artifact, and Stop does
not attribute helpfulness. A `low` confidence item is a hypothesis to verify,
not an action guide. Dreaming's `procedural-review` can change confidence, not
grant approval, run trials or promote, retire or replace a rule.
