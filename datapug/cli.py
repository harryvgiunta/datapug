"""Command-line entry point. Maintenance commands do not load the TUI."""
from __future__ import annotations

import argparse
import sys
from importlib.metadata import version


def main(argv: list[str] | None = None) -> None:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "upgrade":
        parser = argparse.ArgumentParser(prog="datapug upgrade", description="Update this DataPug installation and its dependencies.")
        parser.parse_args(argv[1:])
        from .upgrade import upgrade

        status = upgrade()
        if status:
            parser.exit(status)
        return

    parser = argparse.ArgumentParser(prog="datapug", epilog="Run 'datapug upgrade' to update DataPug and its dependencies.")
    parser.add_argument("--version", action="version", version=f"DataPug {version('datapug')}")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--setup", action="store_true", help="Open the interactive setup guide, even on an existing installation")
    mode.add_argument("--migrate-from-pgtui", nargs="?", const="", metavar="DIR",
                      help="Preview importing PGTUI connections, dbt settings and AI providers (default: PGTUI_DATA_DIR or ~/.pgtui)")
    parser.add_argument("--apply", action="store_true", help="Import the previewed configuration and remembered credentials")
    parser.add_argument("--connections-only", action="store_true", help="Import only connections and Parquet bookmarks; skip dbt and AI settings")
    parser.add_argument("project", nargs="?", help="Open a dbt project directory (or a subdirectory)")
    args = parser.parse_args(argv)
    if args.migrate_from_pgtui is not None:
        from .migration import MigrationError, migrate_from_pgtui

        if args.project is not None:
            parser.error("Migration cannot be combined with opening a dbt project.")
        try:
            print(migrate_from_pgtui(args.migrate_from_pgtui, apply=args.apply, connections_only=args.connections_only))
        except MigrationError as exc:
            parser.exit(1, f"datapug: {exc}\n")
        return
    if args.apply or args.connections_only:
        parser.error("--apply and --connections-only require --migrate-from-pgtui.")
    if args.setup and args.project is not None:
        parser.error("Use --setup without a project directory to open the setup guide.")
    if sys.stdin is not None and sys.stdin.isatty() and sys.stdout is not None and sys.stdout.isatty():
        from ._terminal import run_terminal

        status = run_terminal(args.project, setup=args.setup)
    else:
        status, _ = _open_workspace(args.project, setup=args.setup, startup_updates=False)
    if status:
        parser.exit(status)


def _open_workspace(project: str | None, *, setup: bool, startup_updates: bool) -> tuple[int, str | None]:
    dbt_root = None
    if project is not None:
        from .extensions import require_dbt_extension
        from .fs import ProjectError

        try:
            dbt_root = require_dbt_extension("Opening a dbt project directory").discover_dbt_project(project)
        except ProjectError as exc:
            argparse.ArgumentParser(prog="datapug").error(str(exc))

    from .tui.app import DataPugApp
    from .tui.session import Session

    session = Session(dbt_root=dbt_root)
    opening = dbt_root is None and sys.stdout is not None and sys.stdout.isatty()
    app = DataPugApp(session, show_opening=opening, start_setup=setup, startup_updates=startup_updates)
    app.run()
    return app.return_code or 0, app.update_on_exit()
