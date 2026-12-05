"""Time SQL typing in the completion engine: uv run python -m benchmarks.completion."""
import asyncio
from argparse import ArgumentParser
from math import ceil
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from datapug.completion.engine import complete
from datapug.sql import ColumnDef, RoutineDef, SchemaContext, TableDef


def catalog(size: int) -> SchemaContext:
    table_columns = (ColumnDef("id", "integer"), ColumnDef("amount", "numeric"))
    tables = tuple(TableDef(f"archive_{i % 64:02}.event_{i:05}", columns=table_columns) for i in range(size))
    tables += (TableDef("sales.orders", columns=table_columns), TableDef("sales.order_items", columns=table_columns))
    routines = tuple(RoutineDef(f"archive_{i % 64:02}.metric_{i:05}", ("id integer",), "numeric")
                     for i in range(size))
    routines += (RoutineDef("sales.project_amount"), RoutineDef("sales.project_tax"))
    return SchemaContext(tables, default_schema="sales", routines=routines)


def percentiles(times: list[float]) -> str:
    times.sort()
    return f"{median(times):8.2f}  {times[ceil(len(times) * .95) - 1]:8.2f}"


def measure(prefixes: tuple[str, ...], schema: SchemaContext, samples: int, *, cold: bool) -> str:
    documents = tuple((document.replace("|", "", 1), document.index("|")) for document in prefixes)
    if not cold:
        for document, offset in documents:
            complete(document, offset, schema)
    times = []
    for sample in range(samples):
        if cold:
            # New catalog tuple identities with the same contents. Snapshot creation
            # is outside the timer; first completion against the snapshot is not.
            current = SchemaContext(tuple(t for t in schema.tables), default_schema=schema.default_schema,
                                    routines=tuple(r for r in schema.routines))
        else:
            current = schema
        document, offset = documents[sample % len(documents)]
        start = perf_counter_ns()
        complete(document, offset, current)
        times.append((perf_counter_ns() - start) / 1_000_000)
    return percentiles(times)


async def measure_popup(schema: SchemaContext, samples: int) -> None:
    from datapug.engine import DataSource
    from datapug.tui.app import DataPugApp
    from datapug.tui.session import Session

    source = DataSource("postgres", "PostgreSQL", "", "disconnected", "postgres",
                        datasets={t.name: {"rows": None, "columns": t.columns} for t in schema.tables},
                        default_schema=schema.default_schema, routines=schema.routines)
    with TemporaryDirectory() as data:
        session = Session({source.id: source}, data_dir=data)
        app = DataPugApp(session)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            palette = app.palette
            show = palette._show
            rendered: asyncio.Future[float] | None = None
            expected = ""

            def show_and_measure(view) -> None:
                show(view)
                if rendered is not None and view.token == expected:
                    future = rendered

                    def after_refresh() -> None:
                        if not future.done() and palette.suggestions_visible:
                            future.set_result(perf_counter_ns())

                    app.call_after_refresh(after_refresh)

            palette._show = show_and_measure
            lead = "SELECT * FROM sales."
            complete(lead + "o", len(lead) + 1, session.schema)
            loop = asyncio.get_running_loop()
            print("Textual Pilot, edit to visible qualified relation popup (ms):")
            print(f"{'Snapshot':20}  {'p50':>8}  {'p95':>8}")
            for cold in (False, True):
                times = []
                for sample in range(samples):
                    if cold:
                        source.datasets = dict(source.datasets)
                        session.refresh_schema()
                    app.editor.load_text(lead)
                    app.editor.move_cursor((0, len(lead)))
                    expected = ("o", "or", "ord", "orde")[sample % 4]
                    rendered = loop.create_future()
                    start = perf_counter_ns()
                    app.editor.insert(expected)
                    end = await asyncio.wait_for(rendered, 5)
                    times.append((end - start) / 1_000_000)
                print(f"{'Cold' if cold else 'Warm':20}  {percentiles(times)}")


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, help="generated relations/routines (authoring: 64, engine: 3000)")
    parser.add_argument("--samples", type=int, help="edits per scenario (authoring: 3, engine: 24)")
    parser.add_argument("--tui", action="store_true", help="also time a visible Textual completion popup")
    parser.add_argument("--authoring", action="store_true", help="run only the offline SQL/dbt key-to-render benchmark")
    parser.add_argument("--model-lines", type=int, default=128, help="generated SELECT projections in the dbt model")
    parser.add_argument("--history", type=int, default=1000, help="generated history rows for authoring")
    args = parser.parse_args()
    if args.size is None:
        args.size = 64 if args.authoring else 3000
    if args.samples is None:
        args.samples = 3 if args.authoring else 24
    if min(args.size, args.samples, args.model_lines) < 1 or args.history < 0:
        parser.error("size, samples and model-lines must be positive; history must be non-negative")
    schema = catalog(args.size)
    if args.authoring:
        from benchmarks.authoring import measure_authoring
        asyncio.run(measure_authoring(schema, args.samples, args.model_lines, args.history, percentiles))
        return
    scenarios = (
        ("relation", tuple(f"SELECT * FROM {token}|" for token in ("o", "or", "ord", "orde"))),
        ("qualified relation", tuple(f"SELECT * FROM sales.{token}|" for token in ("o", "or", "ord", "orde"))),
        ("routine in scope", tuple(f"SELECT {token}| FROM sales.orders" for token in ("p", "pr", "pro", "proj"))),
        ("qualified routine", tuple(f"SELECT sales.{token}|" for token in ("p", "pr", "pro", "proj"))),
        ("relation typo", ("SELECT * FROM odrer|",)),
    )
    print(f"Completion engine only (no Textual edit-to-popup/rendering): {len(schema.tables):,} relations, "
          f"{len(schema.routines):,} routines, {args.samples} edits per cell")
    print("Cold = first edit on a fresh snapshot in the same process. Times are milliseconds.")
    print(f"{'Edit':20}  {'Warm p50':>8}  {'Warm p95':>8}  {'Cold p50':>8}  {'Cold p95':>8}")
    for label, prefixes in scenarios:
        warm = measure(prefixes, schema, args.samples, cold=False)
        cold = measure(prefixes, schema, args.samples, cold=True)
        print(f"{label:20}  {warm}  {cold}")
    if args.tui:
        asyncio.run(measure_popup(schema, args.samples))


if __name__ == "__main__":
    main()
