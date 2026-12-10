"""Advisory token roles for styling original native SQL, never generating SQL."""
from __future__ import annotations

from sqlglot import Dialect, exp
from sqlglot.errors import ParseError, TokenError
from sqlglot.parser import Parser
from sqlglot.parsers.duckdb import DuckDBParser
from sqlglot.parsers.postgres import PostgresParser
from sqlglot.parsers.sqlite import SQLiteParser
from sqlglot.tokenizer_core import TokenType

from datapug.formatting import FormattingProfile
from datapug.sql import Token


_MAX_CHARS = 64_000
_MAX_TOKENS = 4_096
_MAX_DEPTH = 48
_HEADS = frozenset({"SELECT", "WITH", "VALUES", "INSERT", "UPDATE", "DELETE", "CREATE"})
_STANDARD_JOIN_PREFIX = frozenset('NATURAL INNER LEFT RIGHT FULL OUTER CROSS'.split())
_JOIN_PREFIX = _STANDARD_JOIN_PREFIX | {'ASOF', 'SEMI', 'ANTI', 'POSITIONAL'}
# Provide parser context for fragments; only original native token positions can receive edits.
_FRAGMENT_CONTEXT = {
    **dict.fromkeys(_JOIN_PREFIX | {'JOIN'}, 'SELECT 1 FROM t '),
    'FROM': 'SELECT 1 ',
    "CASE": "SELECT ",
    "WHERE": "SELECT 1 ", "HAVING": "SELECT 1 ", "QUALIFY": "SELECT 1 ",
    "ON": "SELECT 1 FROM t JOIN u ", "AND": "SELECT 1 WHERE TRUE ", "OR": "SELECT 1 WHERE TRUE ",
}
_CREATE_PREFIX = frozenset({"OR", "REPLACE", "TEMP", "TEMPORARY", "UNLOGGED", "TABLE"})
_TYPE_SPAN = "datapug_type_span"
_TYPE_SUFFIX = frozenset({"WITH", "WITHOUT", "TIME", "ZONE", "VARYING", "PRECISION", "UNSIGNED"})
# Some grammar words are scanned as VAR by SQLGlot. Only use these in
# unclaimed positions after parsing, never instead of an Identifier role.
_GRAMMAR_WORDS = frozenset("""
    ALTER ALWAYS AS ASC BY CAST CHECK CONFLICT DO EXCLUDE EXCLUDED GENERATED
    GROUP IDENTITY IF MATERIALIZED NOTHING ONLY OVER PARTITION PRECISION
    REPLACE RESTRICT STORED TEMP TEMPORARY TRY_CAST UNBOUNDED UNLOGGED
    VIRTUAL WITHOUT ZONE
""".split())
# A keyword-looking callable (e.g. LEFT) is not a keyword for styling. The
# following words can introduce a parenthesized grammatical construct.
_PAREN_KEYWORDS = frozenset("""
    ALL AND ANY AS BY CASE CAST CHECK CROSS DISTINCT ELSE EXISTS FILTER FROM
    GROUP GROUPING HAVING IN JOIN KEY LATERAL LIMIT NOT ON OR ORDER OVER QUALIFY
    PARTITION PRIMARY REFERENCES RETURNING ROW SELECT SOME THEN TRY_CAST
    UNIQUE USING VALUES WHEN WHERE WITH
""".split())


class _TypePositions(Parser):
    """Capture consumed type ranges on the AST (SQLGlot omits these positions).

    Attaching ranges rather than collecting them during parsing discards
    speculative parses automatically when SQLGlot retreats to try a column.
    The pinned parser is used only as an advisory recognizer.
    """

    def _parse_types(
        self, check_func: bool = False, schema: bool = False,
        allow_identifiers: bool = True, with_collation: bool = False,
    ) -> exp.Expr | None:
        start = self._curr.start if self._curr else None
        index = self._index
        node = super()._parse_types(check_func, schema, allow_identifiers, with_collation)
        if (isinstance(node, (exp.DataType, exp.ObjectIdentifier, exp.PseudoType))
                and start is not None and self._index > index):
            node.meta[_TYPE_SPAN] = (start, self._prev.end + 1)
        return node


class _PostgresPositions(_TypePositions, PostgresParser):
    pass


class _DuckDBPositions(_TypePositions, DuckDBParser):
    pass


class _SQLitePositions(_TypePositions, SQLiteParser):
    pass


_PARSERS = {"postgres": _PostgresPositions, "duckdb": _DuckDBPositions, "sqlite": _SQLitePositions}


def formatting_head(tokens: list[Token], dialect: str) -> int | None:
    """Recognize statements and fragments for which local formatting is safe."""
    first = 0
    while dialect != "sqlite" and first < len(tokens) and tokens[first].text == "(":
        first += 1
    if first == len(tokens) or tokens[first].kind != "word":
        return None
    head = tokens[first].text.upper()
    fragment = not first and head in _FRAGMENT_CONTEXT and (head != "QUALIFY" or dialect == "duckdb")
    if fragment and head in _JOIN_PREFIX:
        # LEFT(...) and similar native expressions are not JOIN fragments.
        modifiers = _JOIN_PREFIX if dialect == 'duckdb' else _STANDARD_JOIN_PREFIX
        for token in tokens[:4]:  # e.g. NATURAL LEFT OUTER JOIN
            word = token.text.upper() if token.kind == 'word' else ''
            if word not in modifiers:
                fragment = word == 'JOIN'
                break
        else:
            fragment = False
    native_head = (head == "FROM" and dialect == "duckdb" or head == "MERGE" and dialect != "sqlite"
                   or head == "REPLACE" and dialect == "sqlite" and len(tokens) > 1 and tokens[1].text.upper() == "INTO")
    if (not fragment and head not in _HEADS and not native_head) or (
        first and head not in {"SELECT", "WITH", "VALUES", "FROM"}
    ):
        return None
    if head == "CREATE":
        # Don't hand routines, triggers or other native compound statements to
        # the advisory parser, even when they contain recognizable queries.
        for token in tokens[1:]:
            if token.kind != "word" or token.text.upper() not in _CREATE_PREFIX:
                return None
            if token.text.upper() == "TABLE":
                break
        else:
            return None
    return first


def _supported(tokens: list[Token]) -> bool:
    if not tokens or len(tokens) > _MAX_TOKENS or tokens[-1].end - tokens[0].start > _MAX_CHARS:
        return False
    stack: list[str] = []
    pairs = {"(": ")", "[": "]", "{": "}"}
    for i, token in enumerate(tokens):
        if token.kind != "symbol":
            continue
        if token.text in pairs:
            stack.append(pairs[token.text])
            if len(stack) > _MAX_DEPTH:
                return False
        elif token.text in pairs.values():
            if not stack or stack.pop() != token.text:
                return False
        elif token.text == ";" and i != len(tokens) - 1:
            return False
    return not stack


def _name_key(node: exp.Identifier, dialect: str) -> str | None:
    if not node.name.isascii():
        return None
    if dialect == "postgres" and node.quoted:
        return node.name
    return node.name.lower()


def _alias_declaration(node: exp.Identifier) -> bool:
    parent = node.parent
    if isinstance(parent, exp.Alias):
        return node.arg_key == "alias"
    # CTE names behave as relation names, including references outside the
    # defining query. Their columns also behave as ordinary identifiers.
    return isinstance(parent, exp.TableAlias) and not isinstance(parent.parent, exp.CTE)


def _can_insert_as(node: exp.Identifier) -> bool:
    parent = node.parent
    if isinstance(parent, exp.Alias):
        return node.arg_key == "alias" and isinstance(parent.parent, exp.Select) and parent.arg_key == "expressions"
    if isinstance(parent, exp.TableAlias) and node.arg_key == "this":
        owner = parent.parent
        return owner is not None and not isinstance(owner, exp.CTE) and isinstance(owner.parent, (exp.From, exp.Join))
    return False


def _reference_aliases(statement: exp.Expr, dialect: str) -> set[int]:
    """Only classify references with an unambiguous local alias declaration.

    A qualified column may refer to a local relation alias. An unqualified
    ORDER BY name may refer to a unique projected alias. Other unqualified
    references (GROUP BY, WHERE, correlated or sibling scopes) can depend on
    catalog and dialect name-resolution rules, so leave their role unchanged.
    """
    references: set[int] = set()
    for query in statement.find_all(exp.Select):
        relation_names: dict[str, list[bool]] = {}
        relations = []
        if from_ := query.args.get("from_"):
            relations.append(from_.this)
        relations.extend(join.this for join in query.args.get("joins") or [])
        for relation in relations:
            if not isinstance(relation, exp.Expr):
                continue
            alias = relation.args.get("alias")
            name = alias.this if isinstance(alias, exp.TableAlias) else relation.this if isinstance(relation, exp.Table) else None
            if isinstance(name, exp.Identifier) and (key := _name_key(name, dialect)) is not None:
                relation_names.setdefault(key, []).append(isinstance(alias, exp.TableAlias))
        for column in query.find_all(exp.Column):
            if column.find_ancestor(exp.Select) is not query or column.args.get("db") or column.args.get("catalog"):
                continue
            qualifier = column.args.get("table")
            if isinstance(qualifier, exp.Identifier) and relation_names.get(_name_key(qualifier, dialect) or "") == [True]:
                references.add(id(qualifier))
        projection_names: dict[str, int] = {}
        for projection in query.expressions:
            alias = projection.args.get("alias") if isinstance(projection, exp.Alias) else None
            name = alias if isinstance(alias, exp.Identifier) else projection.this if isinstance(projection, exp.Column) else None
            if isinstance(name, exp.Identifier) and (key := _name_key(name, dialect)) is not None:
                projection_names[key] = projection_names.get(key, 0) + 1 if isinstance(alias, exp.Identifier) else 2
        if order := query.args.get("order"):
            # Only a bare ORDER BY item has projection-name precedence; in
            # expressions, native SQL may resolve the name against input data.
            for item in order.expressions:
                column = item.this if isinstance(item, exp.Ordered) else item
                if isinstance(column, exp.Column) and not column.table and isinstance(column.this, exp.Identifier):
                    key = _name_key(column.this, dialect)
                    if key is not None and projection_names.get(key) == 1:
                        references.add(id(column.this))
    return references


def _case(text: str, mode: str) -> str:
    if mode == "upper":
        return text.upper()
    if mode == "lower":
        return text.lower()
    return text


def style_tokens(sql: str, tokens: list[Token], dialect: str, profile: FormattingProfile) -> tuple[dict[int, str], dict[int, str]]:
    """Return original-token spelling changes and prefixes, keyed by index.

    SQLGlot never supplies replacement text: its positions and node kinds only
    identify roles. The native lexer owns all edited spans. Preserve means
    preserving authored spelling; newly inserted AS uses uppercase in that mode.
    """
    modes = {
        "keyword": profile.keyword_case, "alias": profile.alias_case,
        "identifier": profile.identifier_case, "type": profile.type_case,
    }
    if not profile.always_as and all(mode == "preserve" for mode in modes.values()):
        return {}, {}
    if dialect not in _PARSERS or not _supported(tokens):
        return {}, {}
    origin = tokens[0].start
    head = tokens[0].text.upper()
    context = ('INSERT OR ' if head == 'REPLACE' else '' if head == 'FROM' and dialect == 'duckdb' else
               _FRAGMENT_CONTEXT.get(head, ''))
    source = context + sql[origin:tokens[-1].end]
    origin -= len(context)
    native = {(token.start - origin, token.end - origin): i for i, token in enumerate(tokens)}
    starts = {token.start - origin: i for i, token in enumerate(tokens)}
    parser_dialect = Dialect.get_or_raise(dialect)
    parser = _PARSERS[dialect](dialect=parser_dialect)
    try:
        parsed_tokens = parser_dialect.tokenize(source)
        if len(parsed_tokens) > _MAX_TOKENS:
            return {}, {}
        statements = parser.parse(parsed_tokens, source)
        if len(statements) != 1:
            return {}, {}
        statement = statements[0]
        if not isinstance(statement, (exp.Query, exp.Values, exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Create)):
            return {}, {}
        if isinstance(statement, exp.Create) and statement.args.get("kind") != "TABLE":
            return {}, {}
        nodes = list(statement.walk())
        if any(isinstance(node, exp.Command) for node in nodes):
            return {}, {}
        alias_references = _reference_aliases(statement, dialect)
    except (ParseError, TokenError, RecursionError):
        return {}, {}

    roles: dict[int, str] = {}
    prefixes: dict[int, str] = {}

    def claim(index: int, role: str) -> None:
        if index in roles and roles[index] != role:
            roles[index] = "opaque"
        else:
            roles[index] = role

    def node_index(node: exp.Expr) -> int | None:
        start, end = node.meta_get("start"), node.meta_get("end")
        if isinstance(start, int) and isinstance(end, int):
            return native.get((start, end + 1))
        return None

    # Map positive identifier roles first; a lexer keyword (e.g. a column
    # named type or name) is not a grammar keyword just because of its spelling.
    for node in nodes:
        if not isinstance(node, exp.Identifier):
            continue
        index = node_index(node)
        if index is None:
            continue
        token = tokens[index]
        if token.kind not in {"word", "quoted_identifier", "string"}:
            continue
        if isinstance(node.parent, (exp.Parameter, exp.Placeholder, exp.Anonymous)):
            claim(index, "opaque")
            continue
        if token.kind == "word" and (node.quoted or node.name != token.text):
            claim(index, "opaque")
            continue
        alias = _alias_declaration(node) or id(node) in alias_references
        claim(index, "alias" if alias else "identifier")
        if not profile.always_as or not index or not _can_insert_as(node):
            continue
        previous = tokens[index - 1]
        if previous.text.upper() == "AS":
            continue
        if dialect == "duckdb" and index + 1 < len(tokens) and tokens[index + 1].text == ":":
            continue
        prefixes[index] = _case("AS", profile.keyword_case) + " "

    # Ordinary calls and placeholders aren't candidate keywords. Native
    # parameters may span more than one token (:p, $p, $1), while @p is
    # already opaque in the native lexer. Exclude those adjacent word tokens
    # even if the advisory parser represents them as identifiers.
    for node in nodes:
        if isinstance(node, exp.Func) and (index := node_index(node)) is not None:
            claim(index, "opaque")
    for i, token in enumerate(tokens):
        if token.kind == "word" and i and tokens[i - 1].text in {":", "$"} and tokens[i - 1].end == token.start:
            if not (i >= 2 and tokens[i - 1].text == tokens[i - 2].text == ":" and tokens[i - 2].end == tokens[i - 1].start):
                claim(i, "opaque")
                prefixes.pop(i, None)

    # A parser token may cover multiple native words (DOUBLE PRECISION,
    # GROUP BY), but never partially replace a native literal or identifier.
    words: dict[int, tuple[int, ...]] = {}
    for i, parsed in enumerate(parsed_tokens):
        first = starts.get(parsed.start)
        if first is None:
            continue
        last = first
        while last < len(tokens) and tokens[last].end - origin <= parsed.end + 1:
            last += 1
        if last == first or tokens[last - 1].end - origin != parsed.end + 1:
            continue
        part = tokens[first:last]
        if all(token.kind == "word" and token.text.isascii() for token in part) and " ".join(token.text.upper() for token in part) == " ".join(parsed.text.upper().split()):
            words[i] = tuple(range(first, last))

    # Only use type spans on retained AST nodes; mark a recognized type head
    # and the words of standard multiword modifiers. A domain/user-defined
    # type isn't inferred from its spelling alone.
    parsed_starts = {token.start: i for i, token in enumerate(parsed_tokens)}
    for node in nodes:
        span = node.meta_get(_TYPE_SPAN)
        if not isinstance(span, tuple):
            continue
        first = parsed_starts.get(span[0])
        if first is None:
            continue
        head = parsed_tokens[first]
        if head.token_type not in parser.TYPE_TOKENS:
            for index in words.get(first, ()):
                roles.setdefault(index, "opaque")
            continue
        for index in words.get(first, ()):
            roles.setdefault(index, "type")
        for j in range(first + 1, len(parsed_tokens)):
            parsed = parsed_tokens[j]
            if parsed.end >= span[1]:
                break
            if all(word in _TYPE_SUFFIX for word in parsed.text.upper().split()):
                for index in words.get(j, ()):
                    roles.setdefault(index, "type")

    for i, indexes in words.items():
        parsed = parsed_tokens[i]
        spelling = " ".join(tokens[index].text.upper() for index in indexes)
        if (spelling not in parser_dialect.tokenizer_class.KEYWORDS and spelling not in _GRAMMAR_WORDS):
            continue
        # A type token in non-type syntax (NULL, ARRAY, INTERVAL or an
        # object name) can be a keyword, but don't guess at standalone types.
        if parsed.token_type in parser.TYPE_TOKENS and spelling not in {"NULL", "ARRAY", "INTERVAL"}:
            continue
        following = indexes[-1] + 1
        if following < len(tokens) and tokens[following].text == "(" and spelling.split()[-1] not in _PAREN_KEYWORDS:
            continue
        for index in indexes:
            if index and tokens[index - 1].text == ".":
                continue
            roles.setdefault(index, "keyword")

    replacements = {}
    for index, role in roles.items():
        token = tokens[index]
        if role in modes and token.kind == "word" and token.text.isascii():
            replacement = _case(token.text, modes[role])
            if replacement != token.text:
                replacements[index] = replacement
    return replacements, {index: prefix for index, prefix in prefixes.items() if roles.get(index) == "alias"}
