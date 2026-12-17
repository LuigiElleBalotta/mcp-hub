from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from pathlib import Path

import uvicorn

import mcp_hub
from mcp_hub.config import load_config, save_config
from mcp_hub.hub_app import build_app
from mcp_hub.manager import HubManager
from mcp_hub.claude_config import import_servers, apply_servers
from mcp_hub.cleanup import list_processes, find_legacy_processes, describe_plan, execute_cleanup


async def serve_with_managed_shutdown(
    manager: HubManager, server: uvicorn.Server, shutdown_event: asyncio.Event | None = None
) -> None:
    """Starts every managed server, runs `server.serve()`, and guarantees
    every managed subprocess is stopped afterward.

    Round-2 review fix (Critical finding): `uvicorn.Server.serve()` returns
    normally on a graceful shutdown (e.g. Ctrl-C/SIGINT), not just on a
    crash -- that's the ONLY way the `serve` command currently exits, since
    it's the only subcommand this project ships. Without the `finally`
    below, every ordinary `serve` shutdown left every managed subprocess
    running (orphaned), since nothing ever called `stop_all()`. This runs on
    every exit path out of `serve()`: clean shutdown, signal, or an
    exception propagating out of `serve()` itself.

    Extracted to module level (rather than a closure inside `cmd_serve`) so
    it can be exercised directly in tests with a fake `server` whose
    `serve()` raises, without needing a live uvicorn server or a real CLI
    subprocess.

    `start_all()` is inside the try too: if it raises partway through (e.g. a
    bad `command` for one server raising `FileNotFoundError`), any servers it
    already spawned before the failure must still be stopped rather than
    orphaned -- `stop_all()`/`ManagedServer.stop()` are no-ops for servers
    that never started, so this is safe.
    """
    try:
        await manager.start_all()
        watcher = None
        if shutdown_event is not None:
            watcher = asyncio.create_task(_watch_shutdown(shutdown_event, server))
        await server.serve()
        if watcher is not None:
            watcher.cancel()
    finally:
        await manager.stop_all()


async def _watch_shutdown(event: asyncio.Event, server: uvicorn.Server) -> None:
    """Lets `/api/shutdown` (self-update flow) trigger the same graceful
    exit path as Ctrl-C, instead of requiring a caller to kill the process
    and skip `manager.stop_all()`."""
    await event.wait()
    server.should_exit = True


def wait_for_port(host: str, port: int, seconds: float = 30.0, interval: float = 0.5,
                  sleep=time.sleep, clock=time.monotonic) -> bool:
    """True once (host, port) can be bound. A hub that was just stopped (an update, "Esci") can still hold
    the port for a while; a new hub that exits at the first "address already in use" leaves nobody
    listening. Waits up to `seconds`, then lets the normal bind error happen."""
    import socket

    deadline = clock() + seconds
    announced = False
    while True:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind((host, port))
            return True
        except OSError:
            if clock() >= deadline:
                return False
            if not announced:
                print(f"port {port} is in use (a hub that is still closing?): waiting up to {seconds:.0f} s", flush=True)
                announced = True
            sleep(interval)
        finally:
            probe.close()


def cmd_serve(args: argparse.Namespace) -> None:
    print(f"mcp-hub v{mcp_hub.__version__}", flush=True)
    config = load_config()
    from mcp_hub import freefall_setup
    if freefall_setup.ensure_run_server(config):
        from mcp_hub.config import save_config
        save_config(config)
    wait_for_port(config.hub.host, config.hub.port)
    localhost_names = {"127.0.0.1", "localhost"}
    if config.hub.host not in localhost_names and not config.hub.authToken:
        sys.exit(
            f"Refusing to bind {config.hub.host}: set hub.authToken in config.json "
            "before binding anywhere other than 127.0.0.1/localhost."
        )
    # Servers started from here on die with the hub even if it is killed.
    from mcp_hub.jobobject import bind_children_to_this_process
    bind_children_to_this_process()
    manager = HubManager(config)
    shutdown_event = asyncio.Event()
    app = build_app(manager, shutdown_event)
    uvicorn_config = uvicorn.Config(app, host=config.hub.host, port=config.hub.port, log_level="info")
    server = uvicorn.Server(uvicorn_config)
    asyncio.run(serve_with_managed_shutdown(manager, server, shutdown_event))


def cmd_freefall_mcp(args: argparse.Namespace) -> None:
    from mcp_hub.freefall_mcp import main as run

    run()


def cmd_import(args: argparse.Namespace) -> None:
    config = load_config()
    imported = import_servers(Path(args.from_path), config, project_scope=args.project)
    save_config(config)
    if imported:
        print(f"Imported {len(imported)} server(s), disabled by default: {', '.join(imported)}")
        print("Enable them in config.json (or the GUI) before starting the hub.")
    else:
        print("Nothing new to import.")


def _client_path(adapter, args: argparse.Namespace) -> Path:
    """The file to sync: --to wins, else the client's user-level file or (with
    --scope project) the one inside --project-dir."""
    if args.to_path:
        return Path(args.to_path)
    if args.scope == "project":
        return adapter.project_path(Path(args.project_dir or "."))
    path = adapter.user_path()
    if path is None:
        sys.exit(f"{adapter.label}: the user-level config path is not confirmed on this system; pass --to <file>.")
    return path


def cmd_apply_client(args: argparse.Namespace, config) -> None:
    """`apply --client X`: plan, show the diff, then (unless --dry-run) back up and write."""
    from mcp_hub.client_sync import ADAPTERS, apply_plan, plan_sync, sync_names

    adapter = ADAPTERS[args.client or "claude"]
    if args.project:
        sys.exit("--project (Claude Code's per-project section) belongs to the legacy form `apply --to`; "
                 "use --scope project --project-dir <dir> for a project file.")
    only = [n for n in args.only.split(",") if n] if args.only else None
    path = _client_path(adapter, args)
    try:
        names = sync_names(config, only, group=args.group)
    except ValueError as exc:
        sys.exit(f"{exc} (known groups: {', '.join(sorted(config.groups)) or 'none'})")
    plan = plan_sync(adapter, path, config, names)
    print(plan.summary())
    print(f"File: {path}")
    if plan.error:
        sys.exit(1)
    if not plan.changed:
        print("Nothing to change.")
        return
    print(plan.diff())
    if args.dry_run:
        print("(dry run: nothing was written)")
        return
    if not args.yes and input("Write these changes? [y/N] ").strip().lower() != "y":
        print("Cancelled.")
        return
    backup = apply_plan(plan)
    print(f"Written. Backup: {backup}" if backup else "Written (new file).")


def cmd_secrets(args: argparse.Namespace) -> None:
    """Manage the secrets kept in the OS credential store (never prints a value)."""
    from mcp_hub import secrets as store

    if not store.available():
        sys.exit("No credential store is available on this system (is the 'keyring' package installed?).")
    config = load_config()
    if args.action == "list":
        rows = store.stored_names(config.servers)
        for ref, where, present in rows:
            print(f"{'ok     ' if present else 'MISSING'}  {where}  {ref}")
        if not rows:
            print("No secret references in config.json.")
    elif args.action == "migrate":
        created = store.migrate_config_secrets(config.servers, only=args.server)
        if created:
            save_config(config)
        print(f"Moved {len(created)} secret(s) into the credential store." + (
            "\n" + "\n".join(created) if created else ""))
    elif args.action == "set":
        import getpass

        value = getpass.getpass(f"Value for {args.server}/{args.key} (hidden): ")
        if not value:
            sys.exit("Empty value: nothing stored.")
        store.set_secret(args.server, args.key, value)
        print(f"Stored {store.make_ref(args.server, args.key)}")
    elif args.action == "delete":
        print("Deleted." if store.delete_secret(args.server, args.key) else "There was no such secret.")


def cmd_groups(args: argparse.Namespace) -> None:
    from mcp_hub.config import valid_group_name

    config = load_config()
    if args.action == "list":
        for name, members in config.groups.items():
            print(f"{name}: {', '.join(members) or '(empty)'}")
        if not config.groups:
            print("No groups.")
    elif args.action == "set":
        if not valid_group_name(args.name):
            sys.exit("Group name: 1-40 characters of letters, digits, space . _ -")
        members = [m for m in args.servers.split(",") if m]
        unknown = [m for m in members if m not in config.servers]
        if unknown:
            sys.exit(f"Unknown server(s): {', '.join(unknown)}")
        config.groups[args.name] = list(dict.fromkeys(members))
        save_config(config)
        print(f"Group {args.name}: {', '.join(config.groups[args.name]) or '(empty)'}")
    elif args.action == "delete":
        if config.groups.pop(args.name, None) is None:
            sys.exit(f"Unknown group: {args.name}")
        save_config(config)
        print("Deleted.")


def cmd_rollback(args: argparse.Namespace) -> None:
    from mcp_hub.client_sync import ADAPTERS, rollback

    adapter = ADAPTERS[args.client]
    path = _client_path(adapter, args)
    try:
        restored = rollback(path)
    except (FileNotFoundError, ValueError) as exc:
        sys.exit(str(exc))
    print(f"Restored {path} from {restored}")


def cmd_apply(args: argparse.Namespace) -> None:
    config = load_config()
    if args.client or args.dry_run or args.group:
        cmd_apply_client(args, config)
        return
    if not args.to_path:
        sys.exit("apply: pass --to <file> (Claude Code) or --client claude|cursor|vscode.")
    migrated = apply_servers(Path(args.to_path), config, project_scope=args.project)
    print(f"Applied {len(migrated)} server(s) to {args.to_path}: {', '.join(migrated) or '(none)'}")

    if args.cleanup and migrated:
        migrated_configs = {name: config.servers[name] for name in migrated}
        matches = find_legacy_processes(list_processes(), migrated_configs, self_pid=os.getpid())
        if not matches:
            print("No legacy processes found to clean up.")
            return
        print(describe_plan(matches))
        if not args.yes:
            answer = input("Close these processes now? [y/N] ")
            if answer.strip().lower() != "y":
                print("Cleanup skipped.")
                return
        count = execute_cleanup(matches)
        print(f"Closed {count} process(es).")


def _robust_output() -> None:
    """A Windows console or pipe is often cp1252: printing a diff with a character it cannot
    encode (a block, a dash) must not crash the command. Replace instead of raising."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(errors="replace")
            except (OSError, ValueError):
                pass


def main() -> None:
    from mcp_hub.paths import augment_path

    _robust_output()
    augment_path()
    parser = argparse.ArgumentParser(prog="mcp_hub")
    parser.add_argument("--version", action="version", version=f"mcp-hub {mcp_hub.__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve").set_defaults(func=cmd_serve)
    sub.add_parser("freefall-mcp", help="stdio MCP server that runs Freefall tasks (used by the hub)").set_defaults(
        func=cmd_freefall_mcp)

    import_parser = sub.add_parser("import")
    import_parser.add_argument("--from", dest="from_path", required=True)
    import_parser.add_argument("--project", default=None)
    import_parser.set_defaults(func=cmd_import)

    apply_parser = sub.add_parser("apply")
    apply_parser.add_argument("--to", dest="to_path", default=None)
    apply_parser.add_argument("--project", default=None)
    apply_parser.add_argument("--client", choices=["claude", "cursor", "vscode"], default=None,
                              help="write the hub's endpoints into this client's config (with a diff preview)")
    apply_parser.add_argument("--scope", choices=["user", "project"], default="user")
    apply_parser.add_argument("--project-dir", default=None, help="folder of the project file (--scope project)")
    apply_parser.add_argument("--only", default=None, help="comma-separated server names")
    apply_parser.add_argument("--group", default=None, help="only the servers of this group")
    apply_parser.add_argument("--dry-run", action="store_true", help="show the diff, write nothing")
    apply_parser.add_argument("--cleanup", action="store_true")
    apply_parser.add_argument("--yes", action="store_true")
    apply_parser.set_defaults(func=cmd_apply)

    groups_parser = sub.add_parser("groups", help="named sets of servers")
    groups_sub = groups_parser.add_subparsers(dest="action", required=True)
    groups_sub.add_parser("list")
    gset = groups_sub.add_parser("set", help="create or replace a group")
    gset.add_argument("name")
    gset.add_argument("servers", help="comma-separated server names")
    gdel = groups_sub.add_parser("delete")
    gdel.add_argument("name")
    groups_parser.set_defaults(func=cmd_groups)

    secrets_parser = sub.add_parser("secrets", help="keep env secrets in the OS credential store")
    secrets_sub = secrets_parser.add_subparsers(dest="action", required=True)
    secrets_sub.add_parser("list", help="show which secret references exist and whether each is stored")
    migrate = secrets_sub.add_parser("migrate", help="move plaintext secrets of config.json into the store")
    migrate.add_argument("--server", default=None, help="only this server")
    for action in ("set", "delete"):
        sp = secrets_sub.add_parser(action)
        sp.add_argument("server")
        sp.add_argument("key")
    secrets_parser.set_defaults(func=cmd_secrets)

    rollback_parser = sub.add_parser("rollback", help="restore the newest backup of a client's config")
    rollback_parser.add_argument("--client", choices=["claude", "cursor", "vscode"], required=True)
    rollback_parser.add_argument("--scope", choices=["user", "project"], default="user")
    rollback_parser.add_argument("--project-dir", default=None)
    rollback_parser.add_argument("--to", dest="to_path", default=None)
    rollback_parser.set_defaults(func=cmd_rollback)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
