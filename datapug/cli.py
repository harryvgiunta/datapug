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
    dbt_root = None
    if args.project is not None:
        if args.setup:
            parser.error("Use --setup without a project directory to open the setup guide.")
        from .dbt import DbtError
        from .dbt_run import discover_dbt_project

        try:
            dbt_root = discover_dbt_project(args.project)
        except DbtError as exc:
            parser.error(str(exc))

    from .tui.app import DataPugApp
    from .tui.session import Session

    session = Session(dbt_root=dbt_root)
    interactive = dbt_root is None and sys.stdout is not None and sys.stdout.isatty()
    DataPugApp(session, show_opening=interactive, start_setup=args.setup).run()
