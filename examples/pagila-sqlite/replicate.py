"""Build or independently verify the Pagila SQLite snapshot (Python 3.10+, stdlib only).

Run `python replicate.py verify` to compare the database to the pinned upstream
COPY dump. Use `build` to regenerate it; `--source-dir DIR` uses local copies
of the two pinned SQL files instead of downloading them. Neither command is
part of DataPug startup or dbt. See PROVENANCE.txt for the representation.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from itertools import chain
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from urllib.request import urlopen


COMMIT = "fef9675714cfba1756df4719b5e36075a7ddf90e"
URL = f"https://raw.githubusercontent.com/devrimgunduz/pagila/{COMMIT}/"
HASHES = {
    "pagila-schema.sql": "8ce358e4c8014087b85296694a0893887bd7a4190e3ce407f2721b86b98e5707",
    "pagila-data.sql": "fb81bec377687c83e11d2a24916ae28656d85550bf0ada798305bf7e2af9823b",
}
DATABASE = Path(__file__).with_name("pagila.sqlite3")
TABLE = re.compile(r"^CREATE TABLE public\.(\w+) \(\n(.*?)\n\)", re.M | re.S)
VIEW = re.compile(r"^CREATE (?:MATERIALIZED )?VIEW public\.(\w+) AS\n(.*?);", re.M | re.S)
COPY = re.compile(r"^COPY public\.(\w+) \(([^)]+)\) FROM stdin;\n(.*?)^\\\.$", re.M | re.S)
PARTITION = re.compile(r"^ALTER TABLE ONLY public.payment ATTACH PARTITION public\.(\w+) ", re.M)
# This is a translator for the hash-pinned pg_dump, not a general SQL parser.
AFFINITY = {
    "integer": "INTEGER", "smallint": "INTEGER", "public.year": "INTEGER",
    "boolean": "INTEGER", "bytea": "BLOB", "numeric(4,2)": "NUMERIC", "numeric(5,2)": "NUMERIC",
    "text": "TEXT", "character(20)": "TEXT COLLATE RTRIM", "timestamp with time zone": "TEXT",
    "date": "TEXT", "public.mpaa_rating": "TEXT", "text[]": "TEXT", "tsvector": "TEXT",
}


def source(name, directory):
    if directory:
        data = (directory / name).read_bytes()
    else:
        with urlopen(URL + name, timeout=30) as response:
            data = response.read()
    if sha256(data).hexdigest() != HASHES[name]:
        raise ValueError(f"{name}: not the expected bytes from Pagila {COMMIT}")
    return data.decode("utf-8")


def columns(body):
    for line in body.splitlines():
        line = line.strip().removesuffix(",")
        if line.startswith("PRIMARY KEY "):
            continue
        name, rest = line.split(" ", 1)
        kind, tail = re.split(r"(?= DEFAULT | NOT NULL|$)", rest, maxsplit=1)
        yield name, kind, tail


def column_sql(name, kind, tail):
    tail = re.sub(r" DEFAULT nextval\('[^']+'::regclass\)", "", tail)
    tail = tail.replace("now()", "CURRENT_TIMESTAMP").replace("::public.mpaa_rating", "")
    checks = {
        "boolean": f" CHECK ({name} IN (0, 1))",
        "public.year": f" CHECK ({name} BETWEEN 1901 AND 2155)",
        "public.mpaa_rating": f" CHECK ({name} IN ('G', 'PG', 'PG-13', 'R', 'NC-17'))",
    }
    return f"{name} {AFFINITY[kind]}{tail}{checks.get(kind, '')}"


# SQLite's DISTINCT aggregate cannot take the ', ' separator. Aggregate each
# actor/category once first (film titles themselves need not be distinct).
ACTOR_INFO = """WITH by_category AS (
    SELECT fa.actor_id, c.name AS category, group_concat(f.title, ', ') AS titles
    FROM film_actor fa JOIN film f USING (film_id)
    JOIN film_category fc USING (film_id) JOIN category c USING (category_id)
    GROUP BY fa.actor_id, c.category_id
)
SELECT a.actor_id, a.first_name, a.last_name,
       group_concat(b.category || ': ' || b.titles, ', ') AS film_info
FROM actor a LEFT JOIN by_category b USING (actor_id)
GROUP BY a.actor_id, a.first_name, a.last_name"""


def view_sql(name, query):
    if name == "actor_info":
        query = ACTOR_INFO
    else:
        query = query.replace("public.", "").replace("::text", "").replace('"substring"', 'substr')
        query = query.replace(") AS actors", ", ', ') AS actors").removesuffix("\n  WITH NO DATA")
        # PG sums NUMERIC exactly; add integer cents before converting back to dollars.
        query = query.replace("sum(p.amount)", "(sum(CAST(round(p.amount * 100) AS INTEGER)) / 100.0)")
    return f"CREATE VIEW {name} AS {query}"


def schema_statements(schema):
    constraints = defaultdict(list)
    for table, definition in re.findall(r"^ALTER TABLE ONLY public\.(\w+)\n    ADD (CONSTRAINT [^;]+);", schema, re.M):
        constraints[table].append(definition.replace("public.", ""))
    tables = dict(TABLE.findall(schema))
    partitions = PARTITION.findall(schema)
    inherited_key = re.search(r"PRIMARY KEY \([^)]+\)", tables["payment"])[0]
    for name, body in tables.items():
        if name == "payment":
            continue
        definitions = [column_sql(*parts) for parts in columns(body)] + constraints[name]
        if name in partitions:
            definitions.append(inherited_key)
        yield f"CREATE TABLE {name} (\n    " + ",\n    ".join(definitions) + "\n)"
    yield "CREATE VIEW payment AS " + " UNION ALL ".join(f"SELECT * FROM {p}" for p in partitions)
    for name, query in VIEW.findall(schema):
        yield view_sql(name, query)
    indexes = re.findall(r"^(CREATE (?:UNIQUE )?INDEX \w+ ON )public\.(\w+) USING btree (\([^;]+\));", schema, re.M)
    for prefix, table, keys in indexes:
        if table != "rental_by_category":  # A live view in SQLite; not indexable.
            yield prefix + table + " " + keys


def decode(field, kind):
    if field == r"\N":
        return None
    if kind == "boolean":
        return {"t": 1, "f": 0}[field]
    if kind == "bytea":
        if not field.startswith(r"\\x"):
            raise ValueError("Expected hex bytea in text COPY")
        return bytes.fromhex(field[3:])
    # No other text COPY escapes occur in the pinned input. Fail rather than
    # silently misread a new representation if this converter is ever repinned.
    if "\\" in field:
        raise ValueError(f"Unexpected COPY escape: {field!r}")
    return field  # SQLite column affinity converts integer / fixed-point fields.


def encode(value, kind):
    """Reverse the storage mapping, without using the input decoder."""
    if value is None:
        return r"\N"
    if kind == "boolean" and type(value) is int and value in (0, 1):
        return ("f", "t")[value]
    if kind == "bytea" and isinstance(value, bytes):
        return r"\\x" + value.hex()
    if kind.startswith("numeric") and type(value) in (int, float):
        decimal = Decimal(str(value))
        fixed = format(decimal, ".2f")
        if Decimal(fixed) == decimal:
            return fixed
    if AFFINITY[kind] == "INTEGER" and kind != "boolean" and type(value) is int:
        return str(value)
    if AFFINITY[kind].startswith("TEXT") and isinstance(value, str):
        return value
    raise ValueError(f"Unexpected SQLite value {value!r} for {kind}")


def copy_blocks(schema, data):
    tables = {name: list(columns(body)) for name, body in TABLE.findall(schema)}
    blocks = {}
    for name, header, payload in COPY.findall(data):
        names, kinds, _ = zip(*tables[name])
        if tuple(header.split(", ")) != names or name in blocks:
            raise ValueError(f"{name}: COPY columns differ from CREATE TABLE, or repeated block")
        blocks[name] = (names, kinds, payload.splitlines())
    if blocks.keys() != tables.keys() - {"payment"}:
        raise ValueError("COPY table coverage differs from upstream schema")
    return blocks


def build(path, schema, blocks):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA page_size = 4096")
        db.execute("BEGIN")
        for statement in schema_statements(schema):
            db.execute(statement)
        for name, (names, kinds, rows) in blocks.items():
            params = ",".join("?" for _ in names)
            values = (tuple(decode(v, k) for v, k in zip(row.split("\t"), kinds, strict=True)) for row in rows)
            db.executemany(f"INSERT INTO {name} VALUES ({params})", values)


def verify_table(db, name, names, kinds, source_rows):
    expected = Counter(source_rows)
    cursor = db.execute(f"SELECT * FROM {name}")
    if tuple(c[0] for c in cursor.description) != names:
        raise ValueError(f"{name}: output columns do not match COPY header")
    count = 0
    for row in cursor:
        line = "\t".join(encode(v, k) for v, k in zip(row, kinds, strict=True))
        if not expected[line]:
            raise ValueError(f"{name}: unexpected row {row!r}")
        expected[line] -= 1
        count += 1
    if any(expected.values()):
        raise ValueError(f"{name}: missing {sum(expected.values())} source rows")
    return count


def verify(path, schema, blocks):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite integrity or foreign-key check failed")
        # Compare persisted table, view, key and index definitions before reading
        # data. SELECT results alone would not reveal a lost constraint or view.
        observed = {row[0] for row in db.execute("SELECT sql FROM sqlite_schema WHERE sql IS NOT NULL")}
        if observed != set(schema_statements(schema)):
            raise ValueError("SQLite schema differs from the translated upstream definitions")
        counts = {name: verify_table(db, name, *block) for name, block in blocks.items()}
        partitions = PARTITION.findall(schema)
        names, kinds, _ = blocks[partitions[0]]
        payments = verify_table(db, "payment", names, kinds, chain.from_iterable(blocks[p][2] for p in partitions))
        for name, _ in VIEW.findall(schema):
            db.execute(f"SELECT * FROM {name} LIMIT 1").fetchall()
    for name, count in counts.items():
        print(f"{name}: {count:,}")
    print(f"Verified {sum(counts.values()):,} COPY rows from {len(counts)} tables; payment union: {payments:,}.")
    print(f"{path.stat().st_size:,} bytes; SHA-256 {sha256(path.read_bytes()).hexdigest()}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "verify"))
    parser.add_argument("--database", type=Path, default=DATABASE)
    parser.add_argument("--source-dir", type=Path, help="directory containing the unmodified pinned SQL dumps")
    args = parser.parse_args()
    schema = source("pagila-schema.sql", args.source_dir)
    blocks = copy_blocks(schema, source("pagila-data.sql", args.source_dir))
    if args.command == "verify":
        verify(args.database, schema, blocks)
    else:
        with TemporaryDirectory(dir=args.database.parent) as temp:
            new = Path(temp) / args.database.name
            build(new, schema, blocks)
            verify(new, schema, blocks)
            new.replace(args.database)


if __name__ == "__main__":
    main()
