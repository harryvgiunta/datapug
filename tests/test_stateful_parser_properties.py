"""Reproducible lexical, edit-span, command-context and formatted-value properties."""
from datetime import datetime, timezone
from decimal import Decimal
from random import Random
import sqlite3

import duckdb
import pytest

from datapug.completion.context import command_span
from datapug.completion.engine import complete, distinct_choices
from datapug.sql import lex_sql, parse_sql
from datapug.tui.palette import view_for
from datapug.tui.results import result_cell
from datapug.tui.session import Session


_PARTS = ("SELECT ", "WITH x AS (", "/*", "*/", "--", "\r\n", "\n", " FROM data AS d ",
          "d.", "id", " label ", "'", "''", '"', '""', "E'", "\\", "$x$", "[", "]", "`",
          "(", ")", ";", "@param", " JOIN ", "=", " WHERE ", "1e-", "\x00", "\N{GRINNING FACE}", "e\u0301")


def drafts(rng):
    # Include broken prefixes of a coherent query as well as unrelated token soup.
    query = "WITH x AS (SELECT ';' AS label FROM data) SELECT x.label FROM x; -- tail"
    yield from (query[:i] for i in range(len(query) + 1))
    yield "SELECT " + "(" * 64 + "id FROM data"
    yield "/*" * 64 + " select; " + "*/" * 63
    for _ in range(120):
        text = ''.join(rng.choices(_PARTS, k=rng.randint(1, 36)))
        yield text[:rng.randrange(len(text) + 1)]


@pytest.mark.parametrize('dialect', ['sqlite', 'duckdb', 'postgres'])
def test_partial_documents_have_lossless_tokens_and_applicable_completion_edits(parquet_source, dialect):
    rng = Random(0xA17E)
    schema = Session({parquet_source.id: parquet_source}).schema
    for text in drafts(rng):
        tokens = lex_sql(text, dialect=dialect, allow_incomplete=True)
        end = 0
        for token in tokens:
            assert (token.start, token.text) == (end, text[end:token.end]), (dialect, text)
            assert end < token.end <= len(text)
            end = token.end
        assert end == len(text)
        doc = parse_sql(text, dialect=dialect)
        if doc.errors:
            assert not doc.statements and not doc.ranges
            for issue in doc.errors:
                assert issue.message and issue.line >= 1
                assert issue.span is None or 0 <= issue.span[0] <= issue.span[1] <= len(text)
        else:
            assert doc.statements == tuple(text[a:b] for a, b in doc.ranges)
            last = 0
            for a, b in doc.ranges:
                assert last <= a < b <= len(text)
                last = b
        for caret in {len(text), rng.randrange(len(text) + 1)}:
            result = complete(text, caret, schema, dialect=dialect, manual=True)
            ctx = result.context
            assert 0 <= ctx.start <= ctx.end <= len(text), (dialect, text, caret)
            if ctx.blocked:
                assert not result.items
            for item in result.items:
                a = ctx.start if item.start is None else item.start
                b = ctx.end if item.end is None else item.end
                assert 0 <= a <= b <= len(text), (dialect, text, caret, item)
                landed = a + len(item.insert) - item.cursor_back
                assert 0 <= landed <= len(text) - (b - a) + len(item.insert)
                assert all(0 <= stop <= len(item.insert) for stop in item.tab_stops)


def test_backslash_commands_never_continue_on_the_next_line(parquet_source):
    session = Session({parquet_source.id: parquet_source})
    document = 'select 1;\n\\settings\n'
    assert command_span(document, len(document)) is None
    assert view_for(session, document, '', 0, row=2, commands_only=True) is None
    view = view_for(session, document, '\\settings', 4, row=1, commands_only=True)
    assert [entry.action for entry in view.entries] == ['settings', 'setup']
    assert document[view.start:view.end] == '\\settings'


@pytest.mark.parametrize('dialect', ['postgres', 'duckdb', 'sqlite'])
def test_command_spans_replace_the_whole_word_only_in_sql_code(dialect):
    rng = Random(0xC0DE)
    for _ in range(100):
        word = ''.join(rng.choices('QabDUt-m', k=rng.randrange(30)))
        cut = rng.randrange(len(word) + 1)
        before = rng.choice(['', 'select 1; ', "select 'a''b';\n", '-- before\r\n', '/* before */ '])
        after = rng.choice(['', ' rest', ';select 2', '\n', '9'])
        start = len(before)
        doc = before + '\\' + word + after
        assert command_span(doc, start + cut + 1, dialect=dialect) == (start, start + len(word) + 1, word[:cut])
        wrappers = [("'", "'"), ('"', '"'), ('/*', '*/'), ('--', '\n')]
        wrappers += [('[', ']'), ('`', '`')] if dialect == 'sqlite' else [('$body$', '$body$')]
        for left, right in wrappers:
            doc = before + left + '\\' + word + right + after
            assert command_span(doc, start + len(left) + cut + 1, dialect=dialect) is None
        for delimiter in '/.':
            assert command_span(before + delimiter + word, start + cut + 1, dialect=dialect) is None


def test_scalar_offers_round_trip_through_engines_without_changing_values(parquet_source):
    rng = Random(0xCE11)
    schema = Session({parquet_source.id: parquet_source}).schema
    sql = 'select * from data where label = '
    sqlite = sqlite3.connect(':memory:')
    try:
        with duckdb.connect() as duck:
            for dialect, con in [('sqlite', sqlite), ('duckdb', duck)]:
                ctx = complete(sql, len(sql), schema, dialect=dialect).context
                values = [None, '', True, False, -(2**62), 2**62, 0.125, b'\x00\xff',
                          "'); SELECT 2; --", '[bold]', '\\', '\r\n', '\u2028', 'e\u0301', '\N{GRINNING FACE}',
                          datetime(2025, 1, 15, 10, 5, tzinfo=timezone.utc), Decimal('12.625')]
                alphabet = "a'\t\n\";\\,$[]" + '\u00df\N{GRINNING FACE}'
                values += [''.join(rng.choices(alphabet, k=rng.randrange(80))) for _ in range(48)]
                values += [rng.randbytes(rng.randrange(32)) for _ in range(16)]
                for value in values:
                    offers = distinct_choices(ctx, [value], False, dialect).items
                    assert len(offers) == 1, (dialect, value)
                    expected = value.isoformat() if isinstance(value, datetime) else value
                    assert con.execute('select ' + offers[0].insert).fetchall() == [(expected,)], (dialect, value)
                    # Grid values are literal text, not Rich markup; CR is a terminal control.
                    assert result_cell(value).plain == ('NULL' if value is None else str(value).replace('\r', ''))
                for value in [float('nan'), Decimal('Infinity'), '\x00', 'x' * 4097, [1, 2], {'x': True}]:
                    assert not distinct_choices(ctx, [value], False, dialect).items
    finally:
        sqlite.close()
