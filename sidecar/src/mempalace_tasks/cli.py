"""Explicit local ownership commands and remote, read-only human inspection."""

import argparse
from contextlib import contextmanager, ExitStack
import json
import math
import os
import re
import sys
from uuid import uuid4

from .authority import AuthorityError, TaskAuthority
from .client import TaskClientError, TaskServiceClient
from .config import ConfigError, create_service_token, load_config
from .dashboard import GROUP_BY, make_presenter
from .execution import ExecutionError
from .discovery import DiscoveryError, connect
from .graph import read_graph, render_graph
from .launcher import start, startup_election, stop
from .platform_support import PlatformError
from .inspection import build_frame, run_inspection
from .runtime_clock import ClockError
from .maintenance import LeaseMaintenance
from .palace import PalaceClient, PalaceError
from .server import serve


def parse_duration(value):
    if type(value) is not str or re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)[smh]", value) is None:
        raise argparse.ArgumentTypeError("Duration must be a positive finite number with s/m/h suffix")
    try:
        seconds = float(value[:-1]) * {"s": 1, "m": 60, "h": 3600}[value[-1]]
    except (ValueError, OverflowError):
        seconds = float("inf")
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Duration must be positive and finite")
    return seconds


def _palace(config):
    return PalaceClient(config.hub_url, f"mptask/{config.authority_id}", token=config.hub_token)


@contextmanager
def owned_authority(config, *, initialize=False):
    """Exclusive owner; configuration and activation are verified against the palace."""
    authority = TaskAuthority(
        config.authority_id, _palace(config), config.runtime_dir,
        expected_configuration=config.configuration, initialize=initialize,
        system_actor=config.maintenance_actor, recovery_actor=config.recovery_actor,
    )
    try:
        authority.start()
        yield authority
    finally:
        authority.close()


def initialize(config, *, generate_token=False):
    """Explicit genesis creation or palace-only verification; never a serve fallback."""
    with owned_authority(config, initialize=True) as authority:
        if config.service_token is None:
            if not generate_token:
                raise ConfigError("Missing service credential; explicit --generate-token is required")
            create_service_token(config.service_token_file)
        if authority.state.configuration is not None:
            return {"ok": True, "already_initialized": True, "authority_id": config.authority_id}
        return authority.execute_current({
            **config.genesis, "operation": "authority_create", "command_id": str(uuid4()),
        })


def _maintenance(authority, config):
    return LeaseMaintenance(authority.bound_current(), authority.clock_source,
                            system_actor=config.maintenance_actor, recovery_actor=config.recovery_actor,
                            batch_limit=100)


def supervise(config, *, profiles, supervisor_id, worker_id, max_steps,
              interval_seconds=1, pool_size=1, filters=None, stop_event=None):
    """Explicit bounded host integration, NOT native Copilot/fleet dispatch.

    Profiles are trusted, preconstructed LocalProfile instances, never task-provided
    argv or dynamically imported adapters. This mode excludes a simultaneous serve
    owner. Simultaneous MCP/worker orchestration is deliberately not provided;
    an external coordinator would need the same authority and serialized tick
    ownership rather than two independent maintenance drivers.
    """
    from .supervisor import HostSupervisor

    if (type(max_steps) is not int or not 1 <= max_steps <= 1000000
            or type(interval_seconds) not in (int, float)
            or not 0 <= interval_seconds <= 15):
        raise ConfigError("Supervision requires bounded max_steps and an interval in 0..15 seconds")
    with owned_authority(config) as authority:
        host = HostSupervisor(
            authority.bound_current(),
            authority.clock_source, _maintenance(authority, config),
            supervisor_id=supervisor_id, worker_id=worker_id, profiles=profiles,
            pool_size=pool_size, filters=filters,
        )
        return host.run(max_steps=max_steps, interval_seconds=interval_seconds, stop_event=stop_event)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ConfigError("Invalid command-line arguments; use --help")


def _parser():
    parser = _Parser(prog="mempalace-tasks",
                     description="Explicit task service ownership and remote read-only inspection")
    parser.add_argument("--config", help="Absolute schema-2 JSON configuration (or MPTASK_CONFIG)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("setup", help="Configure, enable or check task-MCP readiness explicitly")
    for name, description in (
        ("validate-config", "Validate configuration read-only, without creating or starting anything"),
        ("init", "Explicit new-authority init, not data-loss recovery; idempotent with intact state"),
        ("serve", "Run foreground authenticated MCP; requires prior init"),
        ("mcp", "Run stdio MCP frontend; reuse/start launcher owner or connect to external owner"),
        ("start", "Explicitly start/reuse a configured launcher owner"),
        ("connect", "Discover an authenticated ready owner; never starts unless --start"),
        ("stop", "Drain the expected instance and confirm listener and ownership release"),
        ("inspect", "Query the running service's health, without local ownership"),
        ("reconcile", "Exclusive offline reconciliation/maintenance; service must be stopped"),
        ("status", "Read a coherent task status snapshot"),
        ("list", "Read a coherent task snapshot page"),
        ("show", "Read one task and its authority-provided eligibility"),
        ("history", "Read task event history"),
        ("watch", "Watch bounded read-only snapshots"),
        ("dashboard", "See Tasks work in progress at a glance"),
        ("graph", "Read a complete goal dependency graph"),
    ):
        command = commands.add_parser(name, help=description, description=description)
        command.add_argument("--config", default=argparse.SUPPRESS)
        if name == "validate-config":
            command.add_argument("--allow-missing-service-token", action="store_true",
                                 help="Allow an absent service token without creating it")
        if name == "mcp":
            command.add_argument("--no-autostart", action="store_true",
                                 help="Only connect to an existing owner, even with launcher lifecycle")
        if name in {"start", "connect", "stop", "mcp"}:
            command.add_argument("--timeout", type=parse_duration, default=10.0)
        if name == "connect":
            command.add_argument("--start", action="store_true",
                                 help="Explicitly consent to configured launcher startup")
        if name == "stop":
            command.add_argument("--instance-id", required=True,
                                 help="Expected instance_id from a prior connection")
        if name == "serve":
            command.add_argument("--startup-ticket-stdin", action="store_true", help=argparse.SUPPRESS)
        if name == "init":
            command.epilog = (
                "Replays the palace journal without matching local recovery files. "
                "Serve requires accepted genesis; only explicit init may create it."
            )
            command.add_argument("--generate-token", action="store_true",
                                 help="Exclusively create a missing 0600 service token; never prints it")
        if name in {"inspect", "status", "list", "show", "history", "watch", "dashboard", "graph"}:
            command.add_argument("--timeout", type=parse_duration, default=10.0,
                                 help="Overall timeout for each read, e.g. 10s")
        if name == "graph":
            command.add_argument("--goal", dest="goal_id", required=True, help="Root goal ID")
            command.add_argument("--format", choices=("text", "dot", "mermaid"), default="text",
                                 help="Output format (default: text)")
            command.add_argument("--show-titles", action="store_true",
                                 help="Show task titles alongside IDs in text edges")
        if name == "dashboard":
            command.add_argument("--project", help="Limit to this project")
            command.add_argument("--goal", dest="goal_id", help="Limit to this goal ID")
            command.add_argument("--watch", action="store_true", help="Refresh until duration or Ctrl-C")
            command.add_argument("--plain", action="store_true", help="Append frames without terminal controls")
            command.add_argument("--group-by", choices=GROUP_BY, default="goal",
                                 help="Group tasks by goal (default), status or project")
            command.add_argument("--refresh", dest="refresh_seconds", type=parse_duration,
                                 help="Watch interval (default: 5s)")
            command.add_argument("--duration", dest="duration_seconds", type=parse_duration,
                                 help="Watch duration (default: 10m)")
        if name in {"status", "list", "show", "history", "watch"}:
            command.add_argument("--json", action="store_true", help="Canonical JSON, one frame per line")
            if name in {"show", "history"}:
                command.add_argument("task_id")
            if name in {"status", "list", "watch"}:
                command.add_argument("--project")
                command.add_argument("--goal", dest="goal_id")
                command.add_argument("--status")
                command.add_argument("--assignee")
                command.add_argument("--kind")
                command.add_argument("--needs-attention", action=argparse.BooleanOptionalAction, default=None)
            if name != "show":
                command.add_argument("--limit", type=int, default=100)
                command.add_argument("--cursor")
            if name == "history":
                command.add_argument("--after-record-seq", type=int, default=0)
            if name == "watch":
                command.add_argument("--refresh", dest="refresh_seconds", type=parse_duration, default=5.0)
                command.add_argument("--duration", dest="duration_seconds", type=parse_duration, default=600.0)
    return parser


def _emit(value):
    print(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False))


def main(argv=None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["setup"]:
        from .setup import main as setup_main
        return setup_main(arguments[1:])
    if len(arguments) >= 3 and arguments[0] == "--config" and arguments[2] == "setup":
        from .setup import main as setup_main
        return setup_main([*arguments[3:], "--config", arguments[1]])
    try:
        try:
            args = _parser().parse_args(argv)
        except SystemExit as exit:
            return int(exit.code)
        if args.command == "mcp":
            from .stdio_frontend import main as stdio_main
            options = {"no_autostart": True} if args.no_autostart else {}
            return stdio_main(args.config, timeout=args.timeout, **options)
        if args.command == "dashboard" and not args.watch and (
            args.refresh_seconds is not None or args.duration_seconds is not None
        ):
            print("invalid_configuration: --refresh and --duration require --watch", file=sys.stderr)
            return 2
        config = load_config(args.config, allow_missing_service_token=(
            (args.command == "init" and args.generate_token)
            or (args.command == "validate-config" and args.allow_missing_service_token)))
        if args.command == "validate-config":
            _emit({
                "ok": True, "schema_version": config.schema_version,
                "authority_id": config.authority_id, "lifecycle": config.lifecycle,
                "host": config.host, "port": config.port, "hub_url": config.hub_url,
                "runtime_dir": str(config.runtime_dir),
                "service_token_file": str(config.service_token_file),
                "service_token_present": config.service_token is not None,
            })
            return 0
        if args.command in {"start", "connect", "stop"}:
            if args.command == "stop":
                _emit(stop(config, expected_instance_id=args.instance_id, timeout=args.timeout))
            else:
                info = (start(args.config or os.environ.get("MPTASK_CONFIG"), timeout=args.timeout)
                        if args.command == "start" or args.start
                        else connect(config, timeout=args.timeout))
                _emit(info.public())
            return 0
        if args.command in {"inspect", "status", "list", "show", "history", "watch", "dashboard", "graph"}:
            is_dashboard = args.command == "dashboard"
            command = ("watch" if args.watch else "status") if is_dashboard else args.command
            present = make_presenter(sys.stdout, live=args.watch, plain=args.plain,
                                     group_by=args.group_by) if is_dashboard else None
            try:
                info = connect(config, timeout=args.timeout)
            except (DiscoveryError, PlatformError) as error:
                if not is_dashboard:
                    raise
                code = error.code if re.fullmatch(r"[a-z0-9_]+", error.code) else "connection_failed"
                scope = {key: value for key in ("project", "goal_id")
                         if (value := getattr(args, key)) is not None}
                present(build_frame(command, None, scope=scope, error={"code": code}))
                return 1
            client = TaskServiceClient(info.url, token=info.token, timeout=args.timeout)
            if args.command == "graph":
                first, nodes, edges = read_graph(client, args.goal_id)
                output = render_graph(first, nodes, edges, args.format, show_titles=args.show_titles) + "\n"
                binary = getattr(sys.stdout, "buffer", None)
                if args.format != "text" and binary is not None:
                    binary.write(output.encode("utf-8"))
                else:
                    sys.stdout.write(output)
                return 0
            if args.command == "inspect":
                health = client.call_tool("mptask_health", {})
                _emit(health)
                return 0 if (health.get("fresh") is True
                             and health.get("maintenance", {}).get("ok") is True) else 1
            if is_dashboard:
                options = {key: value for key in ("project", "goal_id", "refresh_seconds", "duration_seconds")
                           if (value := getattr(args, key)) is not None}
                return run_inspection(client, command, {"limit": 500, **options},
                                      stdout=sys.stdout, stderr=sys.stderr, present=present)
            options = {key: value for key, value in vars(args).items()
                       if key not in {"command", "config", "timeout"}}
            return run_inspection(client, command, options, stdout=sys.stdout, stderr=sys.stderr)
        if args.command == "init":
            result = initialize(config, generate_token=args.generate_token)
            _emit(result)
            return 0 if result["ok"] else 1
        if args.command == "serve":
            ticket = None
            if args.startup_ticket_stdin:
                ticket = sys.stdin.buffer.read(2049)
                sys.stdin.close()
            with ExitStack() as election:
                election.enter_context(startup_election(config, ticket=ticket))
                with owned_authority(config) as authority:
                    serve(authority, _maintenance(authority, config), token=config.service_token,
                          host=config.host, port=config.port, config=config, on_ready=election.close)
            return 0
        with owned_authority(config) as authority:
            maintenance = _maintenance(authority, config)
            tick = maintenance.tick()
            health = authority.health()
            _emit({"authority": health, "maintenance": maintenance.health(), "tick": tick})
            return 0 if health["fresh"] and maintenance.health()["ok"] and not tick["unfinished"] else 1
    except KeyboardInterrupt:
        return 130
    except SystemExit as exit:
        if exit.code is None or exit.code == 0:
            return 0
        print("service_exit: Server startup or shutdown failed", file=sys.stderr)
        return 1
    except ConfigError as error:
        print(f"{error.code}: {error}", file=sys.stderr)
        return 2
    except (AuthorityError, TaskClientError, ClockError, PalaceError,
            ExecutionError, DiscoveryError, PlatformError) as error:
        # Never print exception details, full requests, credential paths or config blobs.
        code = error.code if re.fullmatch(r"[a-z0-9_]+", error.code) else "operation_failed"
        print(f"{code}: Task operation failed; inspect authority diagnostics before retrying", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("operation_failed: Cannot complete the configured task operation", file=sys.stderr)
        return 1
    except Exception:
        print("internal_error: Task service failed; no exception payload was disclosed", file=sys.stderr)
        return 1
