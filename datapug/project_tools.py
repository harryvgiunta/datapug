"""Explicit, read-only invocations of a user-selected project SQL tool."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from datapug.dbt import DbtError
from datapug.dbt_create import ARTIFACT_ROOTS
from datapug.dbt_edits import DbtDraft, save_dbt_drafts
from datapug.dbt_files import DbtFile, DbtFiles
from datapug.dbt_git import git_status
from datapug.dbt_ignore import DbtIgnore
from datapug.dbt_run import _WindowsJob, _kill_and_reap, _native_dbt, _stop_process_tree
from datapug.sql import SqlError, lex_sql, statement_spans
from datapug.tui.dbt_layout import DbtFormatError, _holes

TOOLS = {'sqlfluff': 'SQLFluff', 'sqlfmt': 'sqlfmt', 'pg_format': 'pgFormatter'}
_FILE = 128 * 1024
_BATCH = 2 * 1024 * 1024
_OUTPUT = 1024 * 1024
_TIMEOUT = 60
_CONTROLS = {'sqlfluff': ('.sqlfluff', '.sqlfluffignore', 'pyproject.toml', 'setup.cfg', 'tox.ini', 'pep8.ini'),
             'sqlfmt': ('pyproject.toml',), 'pg_format': ('.pg_format',)}
# Wait for Windows job assignment before starting the selected CLI. os.read (not a
# buffered read) leaves the entire SQL payload on the inherited stdin pipe.
_GATE = ("import os,sys,subprocess;sys.exit(subprocess.call(sys.argv[1:],stdin=sys.stdin,stdout=sys.stdout,"
         "stderr=sys.stderr) if os.read(0,1)==b'x' else 1)")


@dataclass(frozen=True)
class ToolFinding:
    path: str
    code: str
    description: str
    warning: bool
    line: int | None
    column: int | None
    start: int | None
    end: int | None


@dataclass(frozen=True)
class CheckedFile:
    path: str
    before: DbtFile
    checked: bool = False
    findings: tuple[ToolFinding, ...] = ()
    note: str = ''
    draft: DbtDraft | None = None


@dataclass(frozen=True)
class ToolReport:
    root: Path
    tool: str
    files: tuple[CheckedFile, ...]
    controls: dict[str, bytes | None]

    @property
    def drafts(self) -> tuple[DbtDraft, ...]:
        return tuple(entry.draft for entry in self.files if entry.draft is not None)


def _executable(tool: str, chosen: str, perl: str) -> tuple[str, ...]:
    path = Path(chosen).expanduser()
    if tool == 'pg_format' and perl:
        runtime = Path(perl).expanduser()
        if (not runtime.is_absolute() or runtime.name.lower() not in {'perl', 'perl.exe'} or not _native_dbt(runtime)
                or not path.is_absolute() or path.name.lower() not in {'pg_format', 'pg_format.pl'} or not path.is_file()):
            raise DbtError('Choose the installed pg_format Perl script and the absolute path to its Perl interpreter.')
        # MSYS Perl's FindBin recognizes forward slashes when locating pgFormatter's lib/.
        return str(runtime), path.as_posix()
    if tool not in TOOLS or not path.is_absolute() or path.name.lower() != tool + ('.exe' if os.name == 'nt' else ''):
        raise DbtError('Enter the absolute path to the selected tool executable, without arguments.')
    if not _native_dbt(path):
        raise DbtError('The selected tool is not an installed executable. Nothing was installed or run.')
    return (str(path),)


async def _invoke(executable: tuple[str, ...], cwd: Path, args: tuple[str, ...], data: bytes = b'') -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('SQLFMT_')}
    env.update(PYTHONIOENCODING='utf-8', PYTHONSAFEPATH='1', NO_COLOR='1')
    argv = (*executable, *args)
    job = _WindowsJob() if os.name == 'nt' else None
    if job:
        argv = (getattr(sys, '_base_executable'), '-I', '-S', '-c', _GATE, *argv)
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=job is None, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)))
    try:
        process = await asyncio.shield(spawn)
        assert process.stdin and process.stdout
        if job:
            job.assign(process.pid)
            process.stdin.write(b'x')
        process.stdin.write(data)
        process.stdin.close()
        output = bytearray()
        while chunk := await process.stdout.read(32 * 1024):
            output.extend(chunk)
            if len(output) > _OUTPUT:
                raise DbtError('Project tool output exceeded 1 MiB. No partial results were accepted.')
        code = await process.wait()
        _stop_process_tree(process, job)  # A descendant may outlive the CLI.
        return code, output.decode('utf-8-sig')
    except BaseException as exc:
        cleanup = asyncio.create_task(_kill_and_reap(spawn, job))
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        if isinstance(exc, (OSError, UnicodeError, NotImplementedError)):
            raise DbtError('Could not launch the tool or read its UTF-8 output. Check the selected installation.') from None
        raise
    finally:
        if job:
            job.close()


def _inputs(project: DbtFiles, current: str | None) -> tuple[str, ...]:
    ignored = DbtIgnore(project)
    if current is not None:
        path = project.editable_path(current)
        if path.suffix.lower() != '.sql' or path.relative_to(project.root).as_posix() != current or ignored.match_file(current):
            raise DbtError('Select a saved, non-ignored authored project SQL file.')
        return (current,)
    status = git_status(project.root)
    if status is None:
        raise DbtError('Changed files requires an active local Git worktree.')
    paths = []
    for item in status.changes:
        path = status.root / item.path
        if item.submodule or not path.is_relative_to(project.root) or path.suffix.lower() != '.sql':
            continue
        relative = path.relative_to(project.root).as_posix()
        try:
            path = project.editable_path(relative)
        except DbtError:
            continue  # Hidden, linked, generated, or otherwise unavailable.
        if not path.is_file() or ignored.match_file(relative):
            continue
        if 'U' in item.xy or item.xy in {'AA', 'DD'}:
            raise DbtError(f'Resolve Git conflicts in {relative} before using project tools.')
        paths.append(relative)
        if len(paths) > 32:
            raise DbtError('More than 32 changed authored SQL files. Select a current file instead.')
    return tuple(sorted(paths))


def _controls(project: DbtFiles, tool: str, paths: tuple[str, ...]) -> dict[str, bytes | None]:
    controls = {'dbt_project.yml', '.dbtignore'}
    for relative in paths:
        for folder in Path(relative).parents:
            controls.update((folder / name).as_posix() for name in (*_CONTROLS[tool], '.gitignore'))
    if len(controls) > 512:
        raise DbtError('Too many nested configuration paths for a single tool review.')
    result = {}
    total = 0
    for relative in sorted(controls):
        path = project._path(relative)
        try:
            if not stat.S_ISREG(path.stat().st_mode):
                raise DbtError('Project tool settings must be regular files.')
            with path.open('rb') as stream:
                data = stream.read(_FILE + 1)
        except FileNotFoundError:
            result[relative] = None
        else:
            total += len(data)
            if len(data) > _FILE or total > _BATCH:
                raise DbtError('Project tool settings exceed review limits.')
            result[relative] = hashlib.sha256(data).digest()
    return result


def _prepare(home: str, tool: str, current: str | None, blocked: frozenset[str]) -> ToolReport:
    project = DbtFiles(home)
    if project.config_error:
        raise DbtError('Repair dbt_project.yml before running a project tool.')
    paths = _inputs(project, current)
    files, total = [], 0
    for relative in paths:
        if relative in blocked:
            raise DbtError(f'Save or reload the open draft for {relative} first.')
        source = project.read(relative)
        size = len(source.text.encode('utf-8'))
        total += size
        if size > _FILE or total > _BATCH:
            raise DbtError('Tool review limit: 128 KiB per file and 2 MiB per selection.')
        files.append(CheckedFile(relative, source))
    return ToolReport(project.root, tool, tuple(files), _controls(project, tool, paths))


def _positions(text: str):
    ends = list(re.finditer(r'\r\n?|\n', text))
    starts = [0, *(m.end() for m in ends)]
    stops = [*(m.start() for m in ends), len(text)]

    def position(line, column):
        if type(line) is int and type(column) is int and 1 <= line <= len(starts) and column >= 1:
            offset = starts[line - 1] + column - 1
            if offset <= stops[line - 1]:
                return offset
        return None
    return position


def _lint_record(entry: CheckedFile, root: Path, payload: str, code: int) -> tuple[CheckedFile, bool]:
    if code not in (0, 1):
        raise DbtError('SQLFluff could not lint this file. Check the selected version, dialect, project and templater.')
    try:
        rows = json.loads(payload)
        if rows == [] and code == 0:
            return replace(entry, note='Ignored or skipped by SQLFluff.'), False
        if not isinstance(rows, list) or len(rows) != 1:
            raise ValueError
        record = rows[0]
        if root / record['filepath'] != root / entry.path:
            raise ValueError
        violations = record['violations']
        if not isinstance(violations, list) or len(violations) > 1000 or (code and not violations):
            raise ValueError
        stats = record.get('statistics', {})
        if not isinstance(stats, dict):
            raise ValueError
        # SQLFluff parses normalized LF. A different source length (e.g. the
        # project decoded the file with another encoding) cannot authorize edits.
        source_chars = len(entry.before.text) - entry.before.text.count('\r\n')
        same_source = stats.get('source_chars', source_chars) == source_chars
        if not violations and (not same_source or stats.get('segments') == 0 and entry.before.text.strip()):
            return replace(entry, note='SQLFluff did not analyze the full authored source.'), False
        pos = _positions(entry.before.text)
        findings, fixable, mapped = [], False, True
        for row in violations:
            rule, message = row['code'], row['description']
            if not isinstance(rule, str) or not re.fullmatch(r'[\w.-]{1,80}', rule) or not isinstance(message, str):
                raise ValueError
            line = row.get('start_line_no', row.get('line_no'))
            col = row.get('start_line_pos', row.get('line_pos'))
            start = pos(line, col)
            end = pos(row.get('end_line_no', line), row.get('end_line_pos', col))
            if not same_source or start is None or end is None or end < start:
                line = col = start = end = None
                mapped = False
            if rule in {'TMP', 'PRS', 'LXR'} or row.get('fatal'):
                mapped = False
            if rule == 'TMP':  # Adapter or macro exceptions can include credentials.
                message = 'The project templater could not render this authored SQL.'
            explanation = ''.join(c for c in ' '.join(message.split())[:1024] if c.isprintable())
            findings.append(ToolFinding(entry.path, rule, explanation, bool(row.get('warning')), line, col, start, end))
            fixable |= bool(row.get('fixes', row.get('fixable', False)))
        return replace(entry, checked=True, findings=tuple(findings),
                       note='' if mapped else 'No fixes: parse, template, or unmappable diagnostic.'), fixable and mapped
    except (KeyError, TypeError, ValueError, RecursionError):
        raise DbtError('SQLFluff returned an invalid or unrelated report; no fixes are available.') from None


def _newlines(source: str, result: str) -> str:
    endings = set(re.findall(r'\r\n?|\n', source))
    if len(endings) > 1:
        raise DbtError('Mixed line endings: no formatter change is proposed.')
    return re.sub(r'\r\n?|\n', lambda _: next(iter(endings)), result) if endings else result


def _protected(text: str) -> tuple[str, ...]:
    if not re.search(r'{[{%#]', text):
        return ()
    return tuple(text[h.start:h.end] for h in _holes(text))


def _propose(entry: CheckedFile, output: str) -> CheckedFile:
    source = entry.before.text
    try:
        if (not output.strip() and source.strip() or len(output.encode()) > _FILE or
                any(ord(c) < 32 and c not in '\r\n\t' for c in output)):
            raise DbtError('Empty, oversized, or invalid formatter output. No fix proposed.')
        output = _newlines(source, output)
        if _protected(source) != _protected(output):
            raise DbtError('The formatter changed a protected template region; no fix proposed.')
    except (DbtError, DbtFormatError) as exc:
        return replace(entry, note=str(exc))
    return replace(entry, draft=DbtDraft(entry.path, entry.before, output) if output != source else None)


def _sqlfmt_scope(project: DbtFiles, entry: CheckedFile, dialect: str = 'postgres') -> bool:
    path = project.root / entry.path
    roots: dict[Path, bool] = {}
    for kind, setting in ARTIFACT_ROOTS.items():
        if project.config.get(setting[0]) == [] and kind != 'model':
            continue
        for folder in project.directories(*setting):
            roots[folder] = roots.get(folder, True) and kind == 'model'
    if not next((roots[p] for p in path.parents if p in roots), False):
        return False
    # A model folder may contain a migration or native routine. Accept only one
    # authored read query after treating Jinja tags as opaque, never rendering them.
    text = entry.before.text
    try:
        chunks, cursor = [], 0
        for h in _holes(text) if re.search(r'{[{%#]', text) else ():
            chunks.extend((text[cursor:h.start], ' placeholder ' if h.kind in {'relation', 'value'} else ' '))
            cursor = h.end
        query = ''.join((*chunks, text[cursor:]))
        tokens = lex_sql(query, dialect=dialect)
        spans = iter(statement_spans(tokens, dialect=dialect))
        first = next(spans, None)
        return (first is not None and next(spans, None) is None
                and tokens[first.head].text.upper() in {'SELECT', 'WITH', 'VALUES', 'TABLE'})
    except (SqlError, DbtFormatError):
        return False


async def _check_file(report: ToolReport, project: DbtFiles, entry: CheckedFile, executable: tuple[str, ...],
                      fixes: bool, dialect: str, safe_config: str) -> CheckedFile:
    root, path = report.root, str(report.root / entry.path)
    tool = report.tool
    if tool == 'sqlfluff':
        code, payload = await _invoke(executable, root, ('lint', '--format', 'json', '--processes', '1', '--', path))
        entry, can_fix = _lint_record(entry, root, payload, code)
        if not fixes or not can_fix:
            return entry
        # SQLFluff's own fix engine filters templated patches and checks even
        # suppressed parse/template errors. Never use the in-place file command.
        args = ('fix', '--config', safe_config, '--stdin-filename', path, '-')
    elif tool == 'sqlfmt':
        if not _sqlfmt_scope(project, entry, dialect):
            return replace(entry, note='Skipped: sqlfmt requires an authored dbt model query, not native DDL.')
        config = next((str(root / folder / 'pyproject.toml') for folder in Path(entry.path).parents
                       if report.controls.get((folder / 'pyproject.toml').as_posix()) is not None), None)
        options = ('--config', config) if config else ()
        code, _ = await _invoke(executable, root, ('--check', '--single-process', *options, '--', path))
        if code not in (0, 1):
            return replace(entry, note='sqlfmt could not check this file; no fix proposed.')
        if code == 0 or not fixes:
            return replace(entry, checked=True, note='Clean or excluded by sqlfmt.' if not code else 'Needs formatting.')
        args = ('--single-process', '--safe', '--no-jinjafmt', *options, '-')
    else:
        if dialect != 'postgres' or re.search(r'{[{%#]', entry.before.text):
            return replace(entry, note='Skipped: pgFormatter requires native PostgreSQL SQL or PL/pgSQL without Jinja.')
        config = next(((root / folder / '.pg_format').as_posix() for folder in Path(entry.path).parents
                       if report.controls.get((folder / '.pg_format').as_posix()) is not None), None)
        # Explicit CLI switches take precedence over output/inplace settings in the rcfile.
        args = ('--no-rcfile', '--noinplace', '--output', '-', '--format', 'text', '--maxlength', '0',
                *(('--config', config) if config else ()), '-')
    code, output = await _invoke(executable, root, args, entry.before.text.encode('utf-8'))
    if code:
        return replace(entry, note=f'{TOOLS[tool]} could not safely format this file (exit {code}); no fix proposed.')
    entry = _propose(replace(entry, checked=True), output)
    if not fixes and entry.draft:
        return replace(entry, draft=None, note='Needs formatting.')
    return entry


def recheck_report(report: ToolReport) -> DbtFiles:
    project = DbtFiles(report.root)
    paths = tuple(entry.path for entry in report.files)
    if _controls(project, report.tool, paths) != report.controls:
        raise DbtError('Project settings or ignore rules changed. Run the tool again.')
    if any(project.read(entry.path) != entry.before for entry in report.files):
        raise DbtError('A checked file changed. Run the tool again.')
    return project


def apply_report(report: ToolReport) -> dict[str, DbtFile]:
    return save_dbt_drafts(recheck_report(report), report.drafts)


async def run_project_tool(home: str, tool: str, chosen: str, current: str | None, *, trusted: bool,
                           fixes: bool, dialect: str, blocked: frozenset[str] = frozenset(), perl: str = '') -> ToolReport:
    if not trusted:
        raise DbtError('Trust this project and selected executable explicitly before running it.')
    executable = _executable(tool, chosen, perl)
    try:
        async with asyncio.timeout(_TIMEOUT):
            report = await asyncio.to_thread(_prepare, home, tool, current, blocked)
            project = DbtFiles(report.root)
            with tempfile.TemporaryDirectory(prefix='datapug-tools-') as temp:
                safety = Path(temp) / '.sqlfluff'
                if tool == 'sqlfluff' and fixes:
                    safety.write_text('[sqlfluff]\nfix_even_unparsable = False\n', encoding='utf-8')
                files = []
                for entry in report.files:
                    files.append(await _check_file(report, project, entry, executable, fixes, dialect, str(safety)))
            report = replace(report, files=tuple(files))
            await asyncio.to_thread(recheck_report, report)
            return report
    except TimeoutError:
        raise DbtError('Project tool deadline exceeded. No partial results were accepted.') from None
