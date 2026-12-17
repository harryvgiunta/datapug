"""File encoders shared by captured grids and guarded query exports."""
from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from enum import StrEnum
from itertools import batched
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol, TextIO


class ExportFormat(StrEnum):
    CSV = "CSV"
    PARQUET = "Parquet"
    EXCEL = "Excel"

    @property
    def suffix(self) -> str:
        return ".xlsx" if self is ExportFormat.EXCEL else f".{self.lower()}"


class ExportError(ValueError):
    """A file error safe to surface even when it occurs inside a database read."""


class ResultWriter(Protocol):
    def start(self, columns: Sequence[str], dtypes: Sequence[str]) -> None: ...
    def writerows(self, rows: Iterable[Sequence[object]]) -> None: ...


class CsvWriter:
    def __init__(self, output: TextIO, headings: bool = True) -> None:
        self._writer = csv.writer(output)
        self._headings = headings

    def start(self, columns: Sequence[str], dtypes: Sequence[str]) -> None:
        if self._headings:
            self._writer.writerow(columns)

    def writerows(self, rows: Iterable[Sequence[object]]) -> None:
        self._writer.writerows(rows)


class _ExcelWriter:
    def __init__(self, workbook, headings: bool) -> None:
        self._book = workbook
        self._headings = headings
        self._blank = workbook.add_format()
        self._heading = workbook.add_format({"bold": True})

    def start(self, columns: Sequence[str], dtypes: Sequence[str]) -> None:
        if len(columns) > 16_384:
            raise ExportError("Excel supports up to 16,384 columns.")
        self._columns = columns
        self._new_sheet()

    def _new_sheet(self) -> None:
        self._sheet = self._book.add_worksheet()
        self._row = 0
        if self._headings:
            self._write(self._columns, self._heading)
            self._sheet.freeze_panes(1, 0)

    def _write(self, row: Sequence[object], style=None) -> None:
        for index, value in enumerate(row):
            if value is None:
                # A formatted blank keeps even an all-NULL row in the worksheet.
                self._sheet.write_blank(self._row, index, None, self._blank)
            elif isinstance(value, bool):
                self._sheet.write_boolean(self._row, index, value)
            elif ((isinstance(value, int) and abs(value) < 10**15)
                  or (isinstance(value, float) and math.isfinite(value))):
                self._sheet.write_number(self._row, index, value)
            else:
                # Literal strings never become executable formulas or hyperlinks.
                # Keep decimals and large integers out of Excel's 15-digit numbers.
                if self._sheet.write_string(self._row, index, str(value), style) < 0:
                    raise ExportError("Excel supports up to 32,767 characters per cell.")
        self._row += 1

    def writerows(self, rows: Iterable[Sequence[object]]) -> None:
        for row in rows:
            if self._row == 1_048_576:
                self._new_sheet()
            self._write(row)


def _field_names(columns: Sequence[str], headings: bool) -> list[str]:
    # Parquet always needs field names; duplicate SQL aliases must remain addressable.
    names = []
    used = set()
    for index, column in enumerate(columns, 1):
        base = column if headings and column else f"column_{index}"
        name = base
        suffix = 2
        while name.casefold() in used:
            name = f"{base}_{suffix}"
            suffix += 1
        names.append(name)
        used.add(name.casefold())
    return names


def _parquet_type(dtype: str, values):
    import pyarrow as pa

    dtype = dtype.upper()
    if dtype in {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "INT2", "INT4", "INT8", "UTINYINT", "USMALLINT", "UINTEGER"}:
        return pa.int64()
    if dtype == "UBIGINT":
        return pa.uint64()
    if dtype in {"FLOAT", "DOUBLE", "FLOAT4", "FLOAT8"}:
        return pa.float64()
    if dtype in {"BOOL", "BOOLEAN"}:
        return pa.bool_()
    if dtype in {"BLOB", "BYTEA"}:
        return pa.binary()
    if dtype == "DATE":
        return pa.date32()
    if dtype in {"TIMESTAMP", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S"}:
        return pa.timestamp("us")
    if dtype in {"TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE"}:
        return pa.timestamp("us", tz="UTC")
    if match := re.fullmatch(r"DECIMAL\((\d+),\s*(\d+)\)", dtype):
        return pa.decimal128(int(match[1]), int(match[2]))
    if not dtype:  # D1 supplies no declared result types.
        types = {type(value) for value in values if value is not None}
        if types == {int}:
            return pa.int64()
        if types == {float}:
            return pa.float64()
    # Unbounded numerics, nested values and untyped mixed columns use the
    # same lossless textual representation as CSV, with real Parquet nulls.
    return pa.string()


class _ParquetWriter:
    def __init__(self, output, headings: bool) -> None:
        self._output = output
        self._headings = headings
        self._writer = None
        self._names: list[str] = []

    def start(self, columns: Sequence[str], dtypes: Sequence[str]) -> None:
        self._names = _field_names(columns, self._headings)
        self._dtypes = dtypes

    def _open(self, columns):
        import pyarrow as pa
        import pyarrow.parquet as pq

        schema = pa.schema([
            (name, _parquet_type(self._dtypes[i] if i < len(self._dtypes) else "", columns[i]))
            for i, name in enumerate(self._names)
        ])
        return pq.ParquetWriter(self._output, schema)

    def writerows(self, rows: Iterable[Sequence[object]]) -> None:
        import pyarrow as pa

        for batch in batched(rows, 1024):
            columns = list(zip(*batch, strict=True))
            if self._writer is None:
                self._writer = self._open(columns)
            arrays = []
            for values, field in zip(columns, self._writer.schema, strict=True):
                if pa.types.is_string(field.type):
                    values = [None if value is None else str(value) for value in values]
                elif pa.types.is_integer(field.type) and any(type(v) is not int and v is not None for v in values):
                    raise ExportError("A column changed type during export. Use CSV or Excel for mixed values.")
                try:
                    arrays.append(pa.array(values, type=field.type))
                except (pa.ArrowException, TypeError, OverflowError) as exc:
                    raise ExportError("A column cannot be stored in its Parquet type. Use CSV or Excel.") from exc
            self._writer.write_batch(pa.RecordBatch.from_arrays(arrays, schema=self._writer.schema))

    def close(self) -> None:
        if self._names and self._writer is None:
            self._writer = self._open([()] * len(self._names))  # Empty result, still publish the schema.
        if self._writer is not None:
            self._writer.close()


@contextmanager
def export_file(path: Path, format: ExportFormat, headings: bool, *, overwrite: bool) -> Iterator[ResultWriter]:
    # Reserve a new destination before running SQL. On overwrite, only publish
    # after the final batch, format footer and file close all succeed.
    output = NamedTemporaryFile(dir=path.parent, delete=False) if overwrite else path.open("xb")
    written = Path(output.name)
    try:
        with output, ExitStack() as stack:
            if format is ExportFormat.CSV:
                text = stack.enter_context(io.TextIOWrapper(output, encoding="utf-8", newline=""))
                yield CsvWriter(text, headings)
            elif format is ExportFormat.EXCEL:
                from xlsxwriter import Workbook
                from xlsxwriter.exceptions import XlsxWriterException

                try:
                    with Workbook(output, {"constant_memory": True, "use_zip64": True}) as book:
                        yield _ExcelWriter(book, headings)
                except XlsxWriterException as exc:
                    raise ExportError("Could not write the Excel workbook.") from exc
            else:
                writer = _ParquetWriter(output, headings)
                stack.callback(writer.close)
                yield writer
        if overwrite:
            written.replace(path)
    except BaseException:
        written.unlink(missing_ok=True)
        raise
