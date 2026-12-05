# DataPug User Guide

## Run

**Install a release without a checkout.** From [DataPug releases](https://github.com/harryvgiunta/datapug/releases),
download the versioned `.whl`. In the download directory, install it with
[`uv`](https://docs.astral.sh/uv/) (example filename for 0.1.0):

```sh
uv tool install --python 3.13 ./datapug-0.1.0-py3-none-any.whl
```

Run `datapug --version`, then `datapug .` in your dbt project. Add `uv tool dir --bin`
to your `PATH` if the launcher is not found. If no tag has been published yet,
build the same wheel from the DataPug checkout with `uv build`, or use the checkout
instructions below. The PyPI project named `pgtui` is a different application.

From the root of the [DataPug checkout](https://github.com/harryvgiunta/datapug) on **Linux**,
run the installer as the user who will run DataPug (not with `sudo`):

```sh
sh install.sh
.venv/bin/datapug
```

The installer reuses `uv` or bootstraps a checksum-pinned installer with `curl`
into `~/.local/bin`. `uv sync --locked` gets the pinned Python version and missing
project packages. The script then smoke-tests `datapug --help` and checks native
keyring discovery without reading, writing or unlocking credentials.
The installed `.venv/bin/datapug` never invokes the installer or `sudo`.

- `sh install.sh --check` runs the checks without downloading or installing anything.
  A missing keyring is a warning: uncheck **Remember** for session-only use.
- `sh install.sh --with-keyring` also installs missing `gnome-keyring` and
  `dbus-daemon` packages with `dnf` (Rocky/RHEL) or `apt-get` if no native backend
  is detected. Only these system package operations may use `sudo`.
- `sh install.sh --check --with-keyring` exits nonzero if the required environment
  or native backend is missing. Discovery does not guarantee the vault is unlocked.

On other platforms, or if Python 3.13+ and [uv](https://docs.astral.sh/uv/) are
already set up, run these commands from the same checkout:

```sh
uv sync --locked
uv run datapug
```

To install or update the global `datapug` command from this checkout with `uv tool`,
close any running instances and run:

```sh
uv tool install --force --editable .
```

The editable installation keeps the global command on the checkout's code. Older
installed builds can reject workspace fields written by a newer checkout; update
the launcher before treating `workspace.json` as corrupt or moving it aside.

### First-run setup

Run `datapug` without a project directory in an interactive terminal. On first
launch, Luna's colored portrait appears first. After two seconds, or as soon as
you press a key or click, the **Setup guide** opens at **Data source**. The input
that dismissed the portrait does not select anything in setup.

Use the arrow keys or Tab / Shift+Tab to move between choices. Enter opens the
focused action; Space toggles a checkbox or switch. **Next** continues without
changing a setting. **Back** revisits a step.
**Skip guide** (Escape) opens the workspace; **Exit** (Ctrl+Q) closes DataPug
without marking setup complete. Neither undoes choices already saved in a form.
The guide itself never runs a query or dbt command.

1. **Source:** Stay disconnected, or choose PostgreSQL, Cloudflare D1, or a local
   Parquet file. The normal source form handles Test, Add, and remembered credentials.
   Adding a source selects its workspace. Cancel returns to the same guide step.
   **Choose example project** opens two Pagila choices. **Docker (PostgreSQL)**
   connects to an existing [Pagila database](#optional-pagila-test-data); it does
   not start Docker or import data. For Docker, the **make with example dbt project**
   checkbox at the bottom is off by default. **sqlite (no docker required)** always
   opens the [SQLite dbt example](#sqlite-dbt-example) without a connection form.
   Choose **Create** to write the project and leave the guide for its workspace.
2. **Workspace:** Name the active query page without changing its SQL or any dbt
   file. Set the results page size, visible panes, and theme across the application.
   New installations use **DataPug Dark**, the palette from the website workbench.
   To apply it to an existing installation, open **Settings → Theme → DataPug Dark**.
   A previously saved theme stays selected. For the same typeface, choose
   [Geist Mono](https://github.com/vercel/geist-font/releases) in your terminal emulator’s font settings.
   Pages, drafts, history, and dbt configuration belong to the selected source.
3. **dbt:** Leave the integration off, enable it for this workspace and link a
   directory containing `dbt_project.yml`, or open the new-project interview.
   The project form also accepts a profiles path, target override, runtime and default
   sources YAML. Only **Create** writes a new project.
4. **Controls:** Practice shortcuts without sending them to the editor, or open
   the full key list to see focus-specific bindings and change completion shortcuts.
5. **AI and privacy:** Providers and permissions are optional. Opening this step
   does not contact a provider or enable sample sharing, execution, or auto-accept.
6. **Review:** Check the current configuration and finish in the workspace.

To replay setup on any installation, including a migrated one, run **`datapug --setup`**.
From the checkout use `uv run --locked datapug --setup`. Interactive launches respect
your **Entry screen** preference. Setup bypasses the automatic connection attempt
for this launch. It does not reset settings. Do not combine it with a project path or migration.
Inside the IDE use **Settings → General → Setup guide** or accept **Setup guide** from
the `\setup` editor action search. `datapug <project-directory>` opens the project directly.

For an isolated walkthrough, start a new PowerShell window in the checkout and run:

```powershell
$env:DATAPUG_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ("datapug-setup-" + [guid]::NewGuid())
uv run --locked datapug --setup
```

Close that PowerShell window when finished to leave your normal data home unchanged.
On macOS/Linux use `DATAPUG_DATA_DIR="$(mktemp -d)" uv run --locked datapug --setup`.
The temporary directory isolates local app state, not external targets: choose **Continue
offline** to try the controls without connecting. Use a disposable project if testing file creation.

### Returning to the workspace

Subsequent interactive `datapug` launches briefly show the winking black pug drawn
from SQL. Its grin follows [Luna's photo](assets/luna.png): two close-set rows
of diamonds in gold settings. None of the SQL is executed. Start typing to enter
the editor, or press Escape to skip without editing. The animation is on by default.
Turn it off under
**Settings → General → Entry screen** to go straight to the workspace on future
launches. An explicit project launch (`datapug .` or `datapug <project-directory>`)
always opens the project directly.

A new workspace starts blank and disconnected. **Ctrl+O** opens the source form:

- **PostgreSQL**: host, port, database, user, password, schema, SSL mode.
- **Cloudflare D1**: account ID, database name or UUID, and a masked API token.
  Names resolve to stable database UUIDs through Cloudflare's official API.
- **Local Parquet**: one existing local `.parquet` or `.pq` file, exposed as `data`
  through DuckDB's lazy reader. URLs, network shares and globs are not accepted.

Test and Cancel save nothing. Add registers the connection. Remember stores
PostgreSQL passwords and D1 API tokens in the native OS keyring; turning it off
keeps credentials session-only. Metadata discovery reads catalogs, not table row counts. Startup
reconnects only the selected saved target, without executing or changing its draft.
Missing credentials leave the target disconnected. Use **Cancel connection** or
**F8** to abandon a pending connection; a late connection cannot run the queued SQL.

**Headless Linux (including Rocky/RHEL servers):** No keyring is needed to connect.
If Add reports “Secure system keyring unavailable or locked”, uncheck **Remember
credentials in system keyring** and retry **Add**. For an AI provider, uncheck
**Remember API key and headers in system keyring** before **Save & use**. Re-enter
the required secrets next time you start DataPug; there is no plaintext fallback.
If you do want persistence, a full desktop is not required: run an unlocked Secret
Service provider such as GNOME Keyring in the same user D-Bus session as DataPug.
See [python-keyring’s headless Linux setup](https://keyring.readthedocs.io/en/latest/#using-keyring-on-headless-linux-systems).

Run it with a restricted database role while trying the alpha. Manual Run sends
native SQL with your role's permissions, including writes and DDL; it is not a
read-only sandbox. Do not paste credentials or private data into public bug reports.

## Native SQL

The editor sends PostgreSQL SQL directly through psycopg, D1 SQLite SQL through
Cloudflare's REST API, or DuckDB SQL to the selected Parquet source. The source
determines the language; there is no independent dialect selector. PostgreSQL accepts
native queries, writes, DDL, transactions, temporary tables and server routines.
Statements run in document order and stop at the first failure. On PostgreSQL and
DuckDB, standalone table writes autocommit. Use `BEGIN` to group writes, including
`UPDATE`: `COMMIT` publishes them together and `ROLLBACK` discards them. You can
finish the transaction in a later Run on the same connection. A rollback cannot
undo an earlier commit. D1 does not support session transactions across HTTP requests.

Click the database name to switch sources. The query toolbar below it has one
command row: **Run**, the run-mode dropdown, **Actions**, the SQL/dbt switch (when
available), **Find**, and **Format**. Page pins stay directly underneath.

Choose **Run SQL**, **Explain** (PostgreSQL), **dbt Compile**, or the model run
option where available, then press **Run**. Picking a mode never runs it. The
SQL shortcuts **Ctrl+Enter** and **F5** still run native SQL. Use **Actions**
for page commands, query cancellation, and tools for the current file.

To run only the native statement under the caret, use **Ctrl+Shift+Enter**
(`\run-statement`). It uses the native connection and its protections, even if
the toolbar is set to a dbt action. Switch out of authored Jinja first. **Ctrl+Enter**
and **F5** still run the selection, or the whole script when nothing is selected.

Choose **Edit connection…** from the database menu or **Settings → Data source** to
update a PostgreSQL, Cloudflare D1, or local Parquet connection. Pick the workspace,
change its fields, then **Save and reconnect**. The workspace keeps its pages,
history, and local functions, even if the database or file changes. Editing another
workspace does not switch you to it. **Test connection** and **Cancel** leave the
original connection untouched. Saving clears results and closes the old connection;
finish any open transaction first. Uncheck **Remember** to remove the stored login
and use the new password or token for this session only.

Choose **Clone connection…** from the database menu or **Settings → Data source**
to start from an existing workspace. The form defaults to the current connection;
you can also pick a saved connection without connecting to it. For example, keep
the PostgreSQL host and database, change the user, and enter that user's password.
Passwords and D1 tokens start blank; check **Remember** to save the new credential.
**Test connection** and **Cancel** save nothing. **Add** opens a separate workspace
with a blank query page, even if you keep the same target. The original connection,
pages, and history stay intact. Cloning a Parquet connection does not copy the file.

To reuse a query in another environment, choose **Actions → Copy Page To Workspace…**
and select the destination. Its **Pages** list gets a new,
independent draft with the current SQL, page name, description, and cursor position.
You stay in the original workspace. Copying never connects to the destination,
executes SQL, or overwrites an existing page.

After a failed **Run SQL**, the failed result tab opens. It shows the statement
number, the reason and a suggested correction when known. When the database or
lexer locates the error, the editor underlines the token against a theme-colored
background, or marks an exact insertion point. **Shift+F8** or **Actions → Go to
query error** returns to it. Editing the draft clears the marker.
The footer shows the caret's **Char** position, the character at that position,
and its line and column. All three positions start at 1. A tab or line ending is
escaped; `EOF` means the caret is just past the last character.

If the database supplies no reliable position, only the failing statement's lines
are identified; no column is guessed. Locations inside generated SQL are labeled separately.
For a highlighted CTE, an error in a copied definition points back to its original
token, even when unrelated definitions between it and the selected CTE were skipped.
PostgreSQL retains its validated SQLSTATE. Raw driver messages, server DETAIL/HINT,
and SQL literals are not copied into status messages.

**Ctrl+K** previews SQL after expanding local saved functions, without connecting
or executing. Offline checks cover lexical boundaries and template expansion only;
the database remains the authority for SQL grammar, names and types. Semicolons
inside strings, comments, dollar-quoted routine bodies, SQL-standard `BEGIN ATOMIC`
bodies and SQLite trigger bodies are not document boundaries. SQLite bracket and
backtick identifiers retain their native meaning.

**Run SQL** (**Ctrl+Enter** or **F5**) pages reads by default on PostgreSQL,
DuckDB and D1, including reads in a multi-statement script. **Default rows**
is the page size: 50 initially, at most 10,000 (zero uses 10,000). The editor
and history retain your SQL. No `COUNT(*)` is added. PostgreSQL fetches one page
plus one lookahead row through a forward-only cursor, then closes it.
Writes (including modifying CTEs and `RETURNING`) and locking statements run
once, natively. The preview size does not limit how many rows are changed.
Reads inside your transaction stay on that connection and are not pageable.
PostgreSQL finishes native reads even if a view updates rows beyond the preview.
**Shift+F5** requires one read-only statement. Use
**Ctrl+Shift+F5** for an explicit native run, e.g. for a side-effecting function;
a rejected paged read is never automatically retried as a native command.

Highlight a top-level CTE name, declaration, complete body, or several consecutive
declarations, then press **Ctrl+Enter**. DataPug reads the **last highlighted CTE**
and includes only the definitions it depends on, directly or indirectly. An
unrelated earlier CTE is skipped even if you highlighted it too. The final
statement does not run, and your draft stays unchanged. A dependency containing a
write or an ambiguous template is refused. Ordinary SQL selections run as written;
use **Preview CTE** for models that need dbt compilation.

Before sending SQL on an idle PostgreSQL connection, Run checks that the server
still answers. If the connection has expired, the same Run reconnects to the saved
target and submits the captured SQL once. A lost transaction is not resumed on a
fresh connection. If the connection breaks *after* SQL was sent, check its outcome
before retrying: DataPug does not replay it.

**Cancel query** or **F8** requests a driver interrupt and stops the remaining
statements in the batch. It does not undo earlier commits or guarantee rollback
on D1. The connection stays busy until the driver finishes.

**Explain** (or `\explain`) opens a **Plan** tab in the results pane for one
read-only PostgreSQL query. Select SQL to explain just that selection, or use
the whole draft. The tree shows plan nodes, estimated rows, startup/total costs
in planner units, and conditions such as filters and join or index predicates.
With the tree focused, use **↑/↓**, **Page Up/Down** or **Home/End** to move through
it, **←/→** for long conditions, and **Space** to fold a branch.

Explain requires a live PostgreSQL connection outside a user transaction. It
uses `EXPLAIN (FORMAT JSON, ANALYZE FALSE)`: the query does not run, but planning
can evaluate immutable functions. Plans over 64,000 characters are withheld
in full. The viewer leaves row results and Run history unchanged.

In the Plan tree, **Ctrl+C** copies the complete raw JSON, including any literals.
**P** pins an estimate; after another Explain on the same source, **C** compares
the two estimates. Expand nodes for sort and group keys. To inspect an actual plan
captured elsewhere, use `\import-plan` and paste PostgreSQL JSON, not SQL. Its
reported rows and timings have an unverified origin; importing never runs `ANALYZE`.

The pager below each unpinned read result shows **Previous · Page N · Next**.
Click a button or press **Ctrl+Left / Ctrl+Right** with the grid focused. Each
page request re-reads only that statement, read-only, at the
requested position; it does not rerun the script, modify the editor or add history.
Authored `LIMIT` and `OFFSET` still apply. Pages are separate reads, not a frozen
snapshot: use a unique `ORDER BY` for repeatable order; concurrent changes can
still shift rows. Paging bounds the rows fetched, not the cost of sorting,
aggregating or skipping a deep offset. The default deadline is 30 seconds. On
a PostgreSQL workspace, **Settings → General → Max query timeout** sets 1–3,600
seconds per manually submitted statement, including result pages and full CSV
exports. A shorter server timeout still applies; manual Explain additionally has
a 30-second ceiling. F8 can interrupt an active run. This does not change the
limits on AI tools, background reads, or dbt subprocesses.

**Export → Full query result (rerun)** writes every row returned by the result
tab’s original read-only statement to CSV, starting at the first row regardless
of the displayed page. Your SQL’s `LIMIT` and `OFFSET` still apply. PostgreSQL
and DuckDB fetch the fresh result in batches; D1 reads separate bounded pages,
so concurrent changes can shift rows during export. Full export requires a
pageable result on its original connection, outside a user transaction. Choose
**All buffered rows** or **Selected rows** to export the captured data without
running SQL again. Clipboard copying still uses only the displayed buffer.
Copying one result cell gives you just its value, with no column name or added
newline. Copying multiple cells includes column headers and uses tab-separated text.
Result columns initially fit their contents up to 40 terminal cells. **Alt+Left**
and **Alt+Right** resize the focused column; copying and exporting use the full value.
With focus in the result grid, **Ctrl+F** finds text in the current buffer.
**F3** / **Shift+F3** move to the next / previous matching cell. Search does not
fetch another page or rerun the query.

Parquet connections are in-memory and restricted to the selected file. The file
is never modified. External writes, attachments, extension loading and configuration
bypasses are disabled; in-memory tables and native transactions remain available.
Parquet execution uses a 512 MiB DuckDB memory budget with disk spill disabled.

### Cloudflare D1

D1 uses the official [REST raw query API](https://developers.cloudflare.com/api/resources/d1/subresources/database/methods/raw/)
and [native SQLite SQL](https://developers.cloudflare.com/d1/sql-api/sql-statements/).
The source header and AI context show the SQLite version reported by D1. Use a
token scoped to the account/database with **D1 Read** for reads; **D1 Write** is
required for manual writes. Supplying a UUID avoids database-name listing.

Tables, views, generated columns and foreign keys populate the cached schema.
There is no local SQLite snapshot adapter or local fallback. Session transaction
commands, temporary objects and attached databases are refused. D1 also does not
support LATERAL joins or server CREATE FUNCTION; local saved SQL templates remain
available. Each statement is a separate request. Timeout/cancellation can discard
the response but cannot guarantee remote rollback; writes are never retried
automatically. Check the database before manually retrying an uncertain write.

D1’s raw query API has no cursor. Run checks each read's native `EXPLAIN`
program and requests one bounded page using an outer `LIMIT`/`OFFSET`. Only an
explicit native run bypasses paging for a regular `SELECT`; the raw API may
then return the full result. The 50 MB response and 30-second operation limits
still apply. Token-free workspace identities retain drafts after
Remember-off use; reconnect prompts for a token without redirecting to PostgreSQL.


## Saved SQL functions

The reusable function layer is retained as **source-scoped SQL query templates**.
A definition has a name, ordered parameters, a SQL body, and a description.
Its body is one SELECT, WITH, VALUES or TABLE query. Plain parameters use `@name`
in expression positions. Declare `name:relation` for a qualified schema/table name,
or `name:identifier` for one schema, table or column identifier. Typed arguments
must be SQL identifiers, not string literals or arbitrary SQL; expansion quotes
them safely. Separate identifier parameters can form `@schema.@table`.
A call in FROM or JOIN expands into a lateral subquery on
PostgreSQL/DuckDB or an ordinary derived table on D1. D1 templates cannot reference
outer relations through correlated arguments; no correlation translation is attempted.
Expression arguments are parenthesized and explicit aliases are preserved.
Quoted text, comments, quoted identifiers and dollar bodies are never substituted.
Cycles, arity/type mismatches, untyped identifier substitution and excessive expansion are refused.
`WITH ORDINALITY` is not supported on local template calls; schema-qualified native
server function calls are passed through unchanged.

These are local templates, not server-installed routines and not a substitute for
parameter binding on untrusted application input. PostgreSQL supports bound query
parameters; this layer supplies reusable parameterized relations without requiring
server deployment. Native CREATE FUNCTION statements remain ordinary SQL.

`\fn` (or `\functions`) opens the searchable Functions pane without replacing the editor.
Type to filter names, signatures or descriptions. Down enters the list; Up from its
first row (or an empty list) returns to search without clearing the filter. Enter
inserts the selected call at the original caret. For a new call at the start of a
statement, the picker creates `SELECT * FROM name();`, reusing an existing semicolon.
Inside FROM/JOIN it inserts only the relation call. Scalar-expression and argument
positions are left unchanged rather than inserting an invalid nested call.
Required arguments leave the caret inside the parentheses. Edit selected, New and Use
current query page as function are explicit management actions. Save persists a
definition; Run preview saves and executes its call without adding query history.
The preview's Arguments field takes only the argument list, not the function name or
a complete SQL statement. AI Apply changes the form draft only.

Reconnecting to the same saved source while the picker is open preserves its insertion
target. Changing or reloading the target document, moving its caret, or switching its
page, function draft or source requires reopening Functions before inserting.

In AI chat, typing `\fn` opens a searchable picker for the current source's saved
functions. Filter, press Down, then Enter to replace just the command with `name()`;
the caret lands inside the parentheses when arguments are required. Surrounding
message text and the SQL/function editors stay unchanged. Escape cancels the picker
and returns focus to the query editor without changing the chat draft. A restored
or pasted command does not open the picker by itself;
Enter or Ctrl+Enter activates it instead of sending. Choosing a function only edits
the local chat draft: it never sends a provider request, runs SQL or saves a definition.

### Data-quality library

Functions → **Install quality templates** stores a source-local native SQL library.
Installation never executes SQL and never runs automatically. Identical installations
are idempotent; a conflicting function name cancels the entire install without overwriting it.
Previously installed templates are saved functions and are not updated in place. To pick
up revised D1 schema and freshness checks, review the conflicting saved definitions,
rename any you want to keep or remove the old copies, then install the templates again.
Choose a template through the same searchable picker, provide its arguments, inspect
expanded SQL with Ctrl+K, then explicitly Run. In a hand-written query use
`SELECT * FROM name(...)`, not a bare call or a scalar SELECT expression: these are
local relation templates, not server-installed functions.

The `dq_` library covers row counts/deltas; NULL missingness and completeness;
predicate-based validity; distinct, excess duplicate and singleton metrics; min/max/
sum/average and range checks; string lengths, blanks and LIKE patterns; single-column
referential integrity; freshness in seconds; and visible column/schema metadata.
PostgreSQL and DuckDB additionally provide native regex and population/sample variance
and standard deviation. D1 SQLite does not pretend that extension-only functions exist.

Metrics return a `value` column, except `dq_schema_columns`, which returns names, types
and positions. Empty percentage denominators return NULL; duplicate metrics exclude
NULL; blank strings are distinct from missing values. Timestamp, regex, LIKE and type
spellings follow the selected engine. Metadata checks use string-valued schema/table
names and cannot distinguish an absent table from one the role cannot see.

These independently authored queries draw on [Soda's quality-check categories](https://github.com/sodadata/soda-core).
They are not a Soda contract runner or anomaly-detection service. Computation stays
inside PostgreSQL, D1 SQLite or the local DuckDB engine; no full dataset is fetched
into Python, and no server-installed routines or Soda dependency are required.

## dbt workspace

### Create a project with the setup assistant

Choose **Settings → Workspace Settings → New dbt Project with AI**. You do not
need to enable dbt first. Pick PostgreSQL, DuckDB for local Parquet, or remote
Cloudflare D1 with SQLite SQL. Enter a project name and an empty directory, or a
new directory under an existing parent. Reuse a connected source or open the
secure connection form, then choose the upstream relation.

The configured AI provider can recommend views or tables and starter tests. It
receives only the target type and your choices about refreshes and expected
rows—not project names, paths, connection details, or data. You can choose the
settings yourself if AI is unavailable. Enter passwords, tokens, and keys only
in the existing secure forms; the **Remember** options use your OS keyring.

**Create** writes the starter models, tests and profile guidance, links the selected
workspace and opens the project's `README.md`. It does not overwrite files or run dbt.
The last, optional step uses the existing AI provider settings. Choose a saved
provider or a **Custom endpoint** with your own OpenAI-compatible URL and model.
**yolo-auto (recommended)** links directly to the [sign-in and billing dashboard](https://yolo-auto.com/app),
[account signup](https://yolo-auto.com/signup) and [plans](https://yolo-auto.com/pricing).
Sign in or pay on the provider's site. Back in DataPug, choose **Enter API key**,
paste the key from your dashboard and choose **Save & use**. **Skip to workspace**
or Escape from provider settings keeps your current settings and opens the project.
PostgreSQL and DuckDB include a credential-free
profile template and instructions for external `dbt debug`, `dbt parse`, and
`dbt build`. D1 includes conditional verification instructions, not a profile:
you need an adapter that explicitly supports remote Cloudflare D1. A local
SQLite database or `dbt-sqlite` is not a substitute.

### Open and edit an existing project

With `datapug` installed, run **`datapug .`** from a dbt checkout or any of its
subdirectories. From the DataPug checkout use `uv run datapug <project-directory>`.
DataPug finds the nearest `dbt_project.yml`, opens the dbt explorer, and restores
that project's own workspace and drafts. It starts without a native SQL
connection and does not run dbt at startup.

Choose **Link PostgreSQL** to open a saved development connection for this project.
The native workspace keeps its own draft; linking does not execute the project
page. The editor shows the native database, schema and login separately from the
dbt profile, target and schema. Unresolved profile fields are shown as unknown.
Use **Source → Execution protection…** to restrict native Run to a single guarded
read or to block warehouse commands on a particular dbt output. These protections
are independent. Use a restricted role on production; a client setting is not a
database permission.

To link dbt to an existing **data-source workspace** instead, enable dbt in
**Settings → Workspace Settings**, then choose **Open & Save Project Home** and
select the project directory. **Project Home** in the dbt explorer opens the
same settings. Turning dbt off hides its tools and stops project-file autosave;
saved drafts remain readable in **Pages**.

**Path to dbt Profiles** accepts a private `profiles.yml` file or its directory.
Leave it blank to use `DBT_PROFILES_DIR`, the project directory, or `~/.dbt`,
in that order. **Workspace Default Target Override** is optional: a blank
override uses the `target:` under the profile named in `dbt_project.yml`.
**List Targets** shows the profile default and available outputs. Saving checks
that the effective target exists without connecting or running dbt. If the
default is templated, select a literal output as the override.

**dbt Runtime Override** takes a dbt executable or the directory of a Python
environment with dbt installed. Absolute paths and paths relative to the
project are supported. Leave it blank to try the project's `.venv` or `venv`,
then the active virtualenv or Conda environment, then `PATH`, and finally the
bundled dbt Core environment. The SQLite example selects `uv:dbt-sqlite` for
its isolated adapter; you can replace it with your own dbt-sqlite environment.
An invalid override does not fall back to another runtime. Commands inherit your
shell environment; DataPug does not source
activation scripts or implicitly load `.env` files for reviewed dbt runs. Set
credentials and routing variables in the process environment before starting
DataPug, or configure your private `profiles.yml`. A parent directory's `.env`
cannot silently replace the reviewed state or selection flags.

If DataPug reports a missing or mismatched `manifest.json`, open **dbt → Files →
Actions → Compile Project** (`\dbt-compile-project`). No model needs to be open.
Review the profile, target, and artifact directory, then confirm **Compile Project**.
dbt compiles the saved project and writes `manifest.json` and `run_results.json`
to `<target-path>/<target>` (for example, `target/dev`). Close the result dialog
to refresh dbt metadata. Compilation can connect to the target and evaluate
project macros; it does not run or build the models or change the native connection.

- Edits to project files, including SQL models, data tests, and YAML, autosave to
  disk after a short pause or when you switch pages. **Pages** remembers opened files
  and any unsaved drafts. Removing a page never deletes its project file.
- Applying a dbt draft in chat updates the affected files without switching explorer tabs or opening another page.
- Open `sources.yml` or another project `.yml` or `.yaml` file under **dbt → Files**.
  Use the YAML view option in **Actions** (**Alt+Y**) to switch between RAW and UI. UI opens with all
  groups expanded. List items show their contents: for example, `- name: orders`
  rather than `[0] Mapping`. Click the name or value on that row to edit it inline.
  **Enter** applies, **Esc** cancels, and **Shift+Enter**
  inserts a line break in a value. Selecting another field or returning to RAW also
  applies valid edits. Use the arrow or **Space** to fold a group, **A** to add an entry,
  and **Delete** to request removal. Switching views without editing leaves the YAML
  untouched. Incomplete YAML and
  constructs the form cannot edit losslessly (such as anchors, aliases and custom
  tags) stay in RAW. Private `profiles.yml` files and generated directories remain
  outside the explorer.
- To add a dbt source table, select the source and choose **Add Table** (**C**),
  or select its `tables` list and press **A**. Enter a name and press **Enter** for
  a name-only table. To include fields such as `identifier`, `description`, `columns`,
  or `config`, tab to **Optional table details** and enter a YAML mapping. **Ctrl+S**
  or **Add Table** accepts the whole entry as one undoable change. The name field
  clears and stays focused on the same source for the next table. **Esc** exits
  without adding the pending row. You can still select an existing table and use
  **A** to add a field or **C** to add a named column.
- **Actions → Close File** returns to the query or SQL model you
  were editing. **Alt+W** does the same with the file editor focused. If no query
  remains in the workspace, a blank one opens. The YAML draft stays in **Pages**.
- On a SQL model, **Actions → Show Page Details** opens its properties YAML at the model's
  entry. If no properties file exists, it opens a new YAML draft alongside the model.
- **Ctrl+click** a literal `source()` or `ref()` in the editor to open the local
  source YAML or model. **F12** follows the reference at the caret when a terminal
  does not forward modified clicks.
- **Shift+F12** (`\dbt-references`) finds statically resolved uses of a `ref()`,
  `source()`, macro, `doc()` block, or column. On a model output it follows the
  column downstream. **Enter** opens the selected usage at its location. A dynamic
  or unresolved call is not a reference to the enclosing model.
- When the active project is inside a Git worktree, the footer shows its branch
  and whether the repository is **clean** or **dirty**. Click the indicator or
  press **Alt+G** to see staged, working-tree, and untracked paths, including
  changes outside a nested project. Select a changed project file to see its
  saved diff. The indicator updates after saves and checks for external changes
  every 15 seconds; **Refresh** in the dialog checks immediately.
- In that dialog, enter a new branch name and choose **Create and switch**.
  The new branch starts at the current HEAD and keeps staged changes, edits,
  and untracked files. DataPug does not stage, commit, or contact a remote.
- **Actions → Git Diff** shows staged, working-tree, and unsaved changes.
  Toggle inline diff in **Actions** (**Alt+Shift+G**) to compare the editable draft with HEAD:
  removed lines appear in red above green additions. Removed text is visual only;
  selection, copy, undo, and saved files contain only your draft. The inline view
  supports files up to 128 KiB and 2,000 lines; the full Git Diff is still available.
  If a file changed externally, autosave keeps your draft without overwriting
  the file. **Actions → Reload File from Disk** loads the new baseline and leaves
  the previous editor text available via Undo.

### Lineage and editor feedback

- Select **dbt → Lineage** (or `\dbt-lineage`) for the open file's upstream
  dependencies, downstream consumers, and known column origins and uses. Expand
  branches to trace indirect dependencies; **Enter** opens a local resource.
  The graph uses current project files and drafts. An existing manifest can
  supply package metadata and dependencies that static analysis cannot recover.
  **Refresh** in the Files tab rereads project files and, if this workspace has a
  live connection, refreshes its catalog too. It does not run dbt or your draft.
  Counts are for indexed consumers; an empty branch does not prove nobody uses the model.
- **Problems** lists positioned syntax errors and warnings for the open file.
  The **Lineage** tree also lists them in a **File diagnostics** branch. Both
  panels show project index notes separately from file diagnostics. **Enter**
  on a file diagnostic jumps to the affected text. Long lists are paginated
  rather than capped; the existing draft, token, and scope limits still apply.
  Use `\problems` in native SQL or dbt. **N** / **P** jump to the next / previous
  issue. **Fix** is available only for a supported single edit. Switch scope with
  **S** to see explicitly checked project files. Cached or partial coverage and
  files not analyzed are not a clean project-wide lint result.
- Local warnings include missing or ambiguous columns in known inputs, output
  types that differ from model properties, and suspicious operands. `JOIN`
  checks distinguish different known key types from a key whose type cannot be
  verified. They never infer a mismatch from missing metadata alone.
- Argument counts are checked against matching cached overloads, including
  defaults and variadic arguments where the catalog exposes them. Selected
  built-in signatures are used when catalog entries are unavailable.
- PostgreSQL and DuckDB flag ungrouped columns. D1 uses SQLite affinity and
  coercion rules and warns when an ungrouped value may come from any row in its
  group. SQLite's single `min()`/`max()` extremum idiom is left alone. These
  draft checks neither validate against the warehouse nor run dbt.
- The model editor suggests `ref()`, `source()`, and macro names while typing
  Jinja. In `source()`, typing the first argument suggests source names declared
  in the project; typing the second suggests only that source’s tables. Neither
  requires accepting the `source()` suggestion first. **Ctrl+Space** requests
  suggestions; **Enter** (the default accept key) accepts the selection. Type a word or a
  substring, such as `attain` for `sales_attainment`. Choosing a source group
  stays in the table argument. Choosing a model or source table in `FROM` or
  `JOIN` finishes `) }}` and supplies a nonconflicting alias, preserving any
  alias already there. If you typed the closing parenthesis yourself, you can
  still accept the finish for a known literal call. After a joined alias the
  popup immediately offers `ON`; no extra space or shortcut is needed.
  At an empty `LEFT JOIN`, the model editor also offers indexed models and sources
  before you type `{{`. Accepting one inserts its literal `ref()` or `source()` call.
- Type `{{var` to see project variables, or start a name inside `var('...')`.
  Suggestions include YAML `vars:` declarations, top-level names in a standalone
  `vars.yml` or `vars.yaml`, and names used in literal `var()` calls in project YAML.
  They show names and file paths, never values. Accepting a name preserves an
  existing default argument or Jinja filter.
- In SQL around literal `source()` or `ref()` calls, type a relation alias and a
  dot (for example, `ON x.`) to see its known columns. This works while the join
  predicate is incomplete, even before an existing `WHERE`. Suggestions use the
  local project index and cached catalog; typing does not run dbt or query the database.
  After a joined relation, `ON` suggestions prefer declared foreign keys, then matching
  column names. Without either, known matching types can suggest a candidate; a type match
  alone does not establish a relationship. On PostgreSQL and DuckDB, text/integer key
  comparisons can include an explicit cast.
- Hover over a relation, column, or `SELECT *`, or press **F9** at the caret,
  to inspect known schema and types. Relation previews color data types using the
  current theme; move the pointer into the preview and scroll to inspect the other
  fields. The preview remains bounded and indicates when its 512-field limit is
  reached. Click its linked heading to open the indexed model SQL or source YAML.
  Hover over or select a relation alias, including the `o` in `o.order_id`, to
  see its source and known columns. Click the linked heading, **Ctrl+click** the
  alias, or press **F12** to jump to its CTE or derived query, a local dbt model
  or source declaration, or the exact table/view in **Schema**. Native SQL does
  not need dbt enabled. Unresolved bindings do not get a guessed destination.
  Select the field itself (`order_id`) or its full reference (`o.order_id`) to
  see where its value comes from. For a calculated output, select its `AS` name
  to see its known input columns. Ambiguous or unavailable origins aren't guessed.
  **Shift+F9** expands `*` in the draft only when the complete projection is known.
  YAML can document a partial schema; unknown columns and types are not invented.
- In a dbt SQL file, hover over an undeclared `source('raw', 'orders')` or press
  **F9** on it, then choose **Add missing source** (**Alt+Enter**). The action is
  also available for a known physical table with no dbt source declaration. If
  the source group exists, its own YAML file gets the new table. For new groups,
  choose a project-relative `.yml` or `.yaml` file under **Settings → Workspace
  Settings → Default sources YAML**. The default is `sources.yml` under the first
  model directory. The file is created if needed; the SQL does not change.

### Rename a model or output column

Open the model and press **F2** or choose **Rename Model**. **Preview Rename**
lists the file move and local reference and metadata edits, including supported
properties and selectors. **Apply Rename** rechecks the project before writing.
Versioned models, unresolved dynamic `ref()` calls, and unsaved dbt buffers that
could affect the result block the rename rather than risking a partial refactor.
Rename does not alter package files, run dbt, or change warehouse relations.

For a SQL model's output column, put the caret on its name and press **Shift+F2**
(`\dbt-rename-column`). Preview shows the definition, resolved downstream uses,
and supported YAML property edits without moving the file. Inherited output
names propagate through downstream projections; explicit aliases keep their
own names. Ambiguous bindings, name collisions, and unsupported column-bearing
metadata block the operation rather than leaving a partial rename.

Indexing and both rename commands honor `.dbtignore` and project-local
`.gitignore` rules (including nested `.gitignore` files). The rules apply
regardless of Git tracking status. Apply rechecks ignore rules and the input
inventory before writing.

### Compile and preview with dbt

Open a saved SQL model, select **dbt Compile** in the Run dropdown, and press
**Run** (or use `\dbt-compile`). Confirm **Compile** to run the workspace's `dbt compile` and open read-only compiled SQL next to the
editable model. It verifies the output belongs to that invocation, target and
saved model; changes to the draft, project config, profile or artifact files can
mark the view **stale**. Recompile to refresh the view without replacing Jinja.
Use `\dbt-compiled-counterpart` to jump between matching authored and compiled
text. Generated expressions without a reliable match have no jump destination.

In the Run dropdown, **Preview Model** (`\dbt-preview`) and **Preview CTE** (`\dbt-preview-cte`)
use `dbt show` against the dbt target, not DataPug's native SQL connection. Use
**Actions → Close compiled SQL** to dismiss the compiled pane.
For a CTE, place the caret inside its declaration in the source model. Preview
requires an unambiguous top-level CTE and compiles first if there is no current
compiled view. Results are bounded to at most 100 rows and do not enter native
SQL history. A row limit does not bound scan cost. Compile and preview can
connect to the warehouse and evaluate project code; use trusted projects.

### Run a model with dbt

On an open model, choose the dbt model run option from the Run dropdown and press
**Run**. Choose the model alone, its predecessors (ancestors), successors (descendants), or both.
Review the profile, target and scope, then choose **Run model** to materialize
the selection. **Run SQL** still executes SQL on the native connection.
Changing `profiles.yml` or `dbt_project.yml` after review requires a fresh Run,
even when the profile and target names stay the same. DataPug rechecks those files
before launch; it does not lock project files while dbt runs.
The editor also supports these commands:

| Backslash command | Selection |
| --- | --- |
| `\dbt-run` | Run the selected model file in this project. |
| `\dbt-run-with-deps` | Run the selected model and its upstream dependencies. |
| `\dbt-build` | Build the selected model, including its applicable tests. |
| `\dbt-test` | Run the tests selected for this model. |

DataPug saves the open model before running dbt Core in the workspace's selected
runtime. dbt uses the workspace target override, or the profile default, without
switching DataPug's native SQL connection. These actions can write to the target
and execute hooks. Use `\dbt-debug` to check the project setup and connection.

The dialog shows progress, the runtime and target, and per-node results from the
run's artifacts. Failed nodes are listed first; select one and press **Enter**
to open its SQL or YAML when the file is local. **Ctrl+R** reruns the selection.
Use `\dbt-results` to reopen the last report in this workspace. Full dbt output
stays in dbt's local log. **F8** or **Esc** cancels the process; already committed
changes may remain. Artifacts are written to `<target-path>/<target>` (default
`target/<target>`).
For a read-only summary in the output area, use `\dbt-report`; `\dbt-results`
opens the detailed report with its investigation and rerun actions.

Use `\dbt-selection` to run, build, or test a selection. Keep the desired
**Command** and type a name from `selectors.yml` into **Named selector**, or
leave it empty and enter a one-off **Select** and **Exclude** (for example
`state:modified+` and `tag:slow`). Supply a separate state directory containing `manifest.json` for
state selection or deferral. **Preview nodes** asks the selected runtime to list
the selection without building models. Review the target and nodes, then **Run
selection** or **Copy CLI**. The copied command omits `--vars` values; supply them
privately to reproduce an overridden run. On a fresh checkout choose **Install
dbt Packages (deps)** to review the package directory before dbt downloads or
replaces dependencies. No database profile is needed for that action.

With deferral enabled, the selected state directory is also the source of the
deferred manifest. A freshness selector such as `source_status:fresher+` needs
the previous state's `sources.json` **and** current freshness results for the
reviewed target; preview does not create fresh results for you.

### Investigate a failed data test

In a build or test report, highlight a failing local data test and choose
**Investigate test**. **Stored rows** reads the current contents of a verified
dbt failure table; it does not turn on `store_failures`. **Fresh recheck** runs
the supported compiled test SELECT against current data; it cannot recreate a
past snapshot. The native PostgreSQL connection must match the host, port, database,
user and schema verified for that invocation. Literal destinations and the setup
wizard's exact environment fields are supported. Changed routing, arbitrary Jinja,
unsupported SQL or stale artifacts can leave an action unavailable.

Select a failure cell, choose a compiled dependency and a top-level CTE, and
enter its grain column. **Capture before** counts matches for the selected key;
switch to the model output or another CTE and **Capture after** to see where the
key multiplied or disappeared. Each read retains at most 25 rows. A capped
comparison is labeled inexact. **Copy summary** includes the invocation, target
and counts, not the cell value, SQL or run variables. Rebuild after editing to
verify the fix.

For a verified failure, **Explain / regression** opens the selected test evidence.
Choose a matching model, inspect the metadata, then choose **Send reviewed evidence**
to request a synthetic regression fixture. Review its assumptions and YAML diff.
**Apply fixture** writes the file; it does not verify the repair. Plan a test,
compile or build separately, review its named target and run it explicitly. A
planned command or successful compile is not a passing test for that revision.

### Project variables and per-run overrides

Open **dbt Explorer → Actions → Edit Project Variables** or use `\dbt-vars`
to see which file owns the `vars:` mapping: `dbt_project.yml` or the project-root
`vars.yml`. Edit the mapping's contents, including nested package scopes, and press
**Ctrl+S**. Only the owner changes. If both files define variables, first consolidate
them in **Files**; the editor will not pick one for you. Completion offers variable
names visible to the model's package. Saving does not run dbt.

Model run, build, test, and compile dialogs and `\dbt-selection` accept an optional
**Variable overrides** YAML mapping, for example `{lookback_days: 7}`. Leave it blank
to use project defaults. DataPug passes overrides as `--vars` without saving them to
the project or carrying them into a new run. **Ctrl+R** retains the overrides when
rerunning a report. Do not enter secrets: dbt can record values in its logs and artifacts.

Runs with overrides write artifacts under `<target-path>/<target>/.datapug-vars` so
they do not replace the default artifacts. Model and CTE previews use the same
variables as their compiled SQL; recompile to change them. The offline SQL switch
and native Run continue to use project defaults.

### SQL ↔ dbt switch

Switch to **SQL** to preview the rendered query in the editor, or use
**Ctrl+K** to see it in the SQL pane without changing the draft. `\dbt` flips
the editor switch. **Run** (**Ctrl+Enter**) renders Jinja and executes the
resulting native query on the selected source; it does not run `dbt build`,
materialize the model, or execute hooks.

Offline rendering handles `{% set %}`, `{% if %}`, `{% for %}`, Jinja comments
and whitespace control, and `var()` values from `dbt_project.yml`. `ref()` and
`source()` use manifest relation names; literal sources also work from YAML.
If a linked SQL model needs dbt to resolve a `ref()`, render a macro, or replace
stale compiled SQL, the switch offers **Compile & Switch** on the workspace's
dbt target. This can connect to the warehouse and evaluate project macros; it only
starts when confirmed. **Ctrl+K** remains an offline preview.

Switching views is undoable. Compiled SQL is read-only, and switching back
restores the original Jinja without rewriting the model. Literal conversions
remain editable: switch back to dbt to normalize mapped relations and autosave
edits to a templated model.
The **dbt project file** badge and path stay visible in either view and after
restoring the page. SQL preview edits remain in Pages until converted back to the
authored template; they do not overwrite the Jinja file. Disabled dbt workspaces
retain the linked file badge and show the read-only draft.

### Assistant skills

With your AI provider configured, open a model and choose **Ask AI**. The assistant
uses three bundled skills: [Edit Model](datapug/ai/skills/dbt-edit-model/SKILL.md),
[Create Data Test](datapug/ai/skills/dbt-create-data-test/SKILL.md), and
[Add Documentation](datapug/ai/skills/dbt-add-documentation/SKILL.md). For example, ask
“Make me 10 tests for this model.” The assistant groups the requested changes into
one diff. With **Automatically Apply AI Edits** off, nothing is written until you
choose **Apply all changes**. With it on, DataPug saves the whole proposal without
a click. Neither mode runs models, tests, or dbt.

DataPug parses proposed dbt SQL's Jinja before offering Apply. A standalone
`{{ ref('orders') }}` or `{{ var('days') }}` wrapped in SQL quotes is rejected;
either quote style inside the call is valid. For an intentional SQL string,
escape the variable explicitly. These checks do not run dbt or validate the warehouse SQL.

With dbt enabled and a **Project Home** selected, you can also paste a query into
chat or the editor and ask **“Convert this to dbt and add sources based on schema.”**
For a table such as `people.staff`, the assistant can add `staff` under the existing
`people` source and use `{{ source('people', 'staff') }}` in the query. It reuses
declared source and table aliases rather than adding a duplicate. If no source file
exists, it can create `sources.yml` under the configured model path.

You can also ask for edits to other project `.yml` and `.yaml` files by name.
SQL and YAML are applied together. On an ordinary query page, converting SQL
updates the page without creating an unrequested model file.
Private profiles and ignored or generated files are not available to the YAML tools.

With a dbt project open, **“make a model”** asks chat to create a model from the
SQL you supplied, or from the current query when you didn't paste SQL. No filename
or open model is required. To specify a destination, end the request with
`put it under survey/rehires.sql`. With `model-paths: [models]`, this and
`models/survey/rehires.sql` select the same file. To request a companion change,
ask **“Create a new dbt model named `daily_orders` from this
query and add its sources.”** Apply writes the new file (automatically only if
Auto-Apply is enabled) without replacing the original page or running dbt.
The model appears in **Pages** and the file explorer. If no name is supplied by
the user, the assistant, or companion properties, the file is `new_model.sql` in
the configured model directory. An occupied model name or a file changed since
review blocks the proposal.

To move an existing project file, ask **“Move `models/file.py` to `models/survey/file.py`.”**
With the file open, **“Move this model into `models/survey`”** also works. Chat shows
the old and new paths and uses the same Apply setting. A move keeps the filename and
contents; it does not rewrite folder-specific configuration or path selectors.

**Settings → DBT preferences** controls the sections the assistant uses for new
model drafts in this workspace. **Model config** defaults to inheriting project
settings: generated models don't acquire a `{{ config(...) }}` header. Turn it
on to allow inline config. **Inputs**, **Transformations**, and **Output** control
whether to request named input, transformation, or final CTEs. **Comments**
controls generated section headings. Changing preferences doesn't edit existing
models or change the SQL ↔ dbt switch.

### Explorer actions

Under **dbt → Files → Actions**, **New File** takes a project-relative filename.
In **New Model**, `survey/model_name` and `survey/model_name.sql` both create
`models/survey/model_name.sql` by default, including the `survey` folder if needed.
Bare names and subfolders use the first configured model directory. To use another,
include its full project-relative path. **Create** opens the file for editing without
running SQL or dbt. The actions are also available as `\dbt-new-file` and `\dbt-new-model`.

Expand a folder and choose **Add new model**, **Add new test**, or **Add new
macro** to create a `.sql` file there. Custom paths and subfolders work the same
way. Existing analysis, snapshot, and seed folders also offer manual creation.
For a generated model, singular test, or macro, enter a filename, choose **Add
with AI**, describe what it should do, and choose **Generate**. Review or edit
the draft before choosing **Create**. Generation alone does not write or run it.

**Format Project** previews formatting changes for all local SQL models under the
configured model paths. It uses the workspace's SQL formatting preferences and
leaves Python models, macros and tests alone.

To use the team's tools instead, open **Project SQL tools** (`\dbt-project-tools`).
Choose **Current saved file** or **Git changed files** and supply the absolute path
to the project's pinned executable. Use **SQLFluff** for configured lint rules,
**sqlfmt** for authored dbt model queries, or **pgFormatter** for native PostgreSQL
SQL/PL/pgSQL without Jinja. Choose one tool, not a formatter chain. **Trust and run**
executes that tool and its project configuration: even a SQLFluff check with the dbt
templater can run macros, connect to the warehouse and write logs or artifacts.
No tool runs while typing. **Check only** reports findings; **Preview fixes for review**
shows proposed changes by file. Review the diffs before **Apply**. Use `\problems`
for positioned findings from the checked files.

**Document Project** synchronizes source and model columns in dbt properties YAML.
It uses source catalog metadata and the same model column lineage shown in the
editor. It fills in missing descriptions and preserves descriptions, tests and
settings on retained columns. A column is removed only when complete metadata
or a complete model projection shows it is gone. When the source catalog is
unavailable, the preview explains what could not be synchronized.
A verified `catalog.json` can fill missing types or comments as advisory metadata;
it is not proof of the live schema and cannot by itself justify removing columns.

For **Format Project** and **Document Project**, use **Previous** and **Next** to
review files, then **Apply** to write them. **Close** leaves the project unchanged.
Neither built-in action runs SQL or dbt.

For a model under review, open `\dbt-impact` and select a local baseline
`manifest.json`. Compare the draft's outputs and declared contract and inspect
indexed downstream resources and tests. Unknown or partial metadata stays marked;
this view does not run dbt or read rows. A separate data comparison requires verified
materializations, an explicit PostgreSQL read and a common, non-null, unique key.
Its counts compare those existing relations, not the unbuilt draft.

**Move Model** (`\dbt-move-model`) lets you select a SQL or Python model. Enter a
project-relative destination folder, such as `models/survey`, then choose **Preview
Move** and **Apply Move**. Missing folders are created on Apply. Open pages follow
the file to its new location. An occupied destination or unsaved source draft blocks the move.
Moving keeps the filename and file contents; it does not rewrite folder-specific
dbt settings or path selectors. After a source mapping changes, switch a stale SQL
preview back to its authored dbt draft and render it again before running it.

**Create Data Test** opens a manual editor with local SQL and model-column
IntelliSense (**Ctrl+Space**), without a database connection. Manual and AI-created
tests are saved as `.sql` files under the project's `test-paths` (`tests/` by default).
Expand **tests** below the model folders in the dbt explorer and open a file to
see the SQL that returns failing rows. Tests declared in properties YAML remain
in those YAML files.
Singular test SQL belongs outside dbt's reserved `generic/` and `fixtures/`
subdirectories. For a fixture-based unit test, open the model and choose **Create
Unit Test for This Model** (`\dbt-create-unit-test`). Supply synthetic `given`
inputs and `expect` rows and review the YAML before creating it. Creating is not
running: place the caret in the YAML entry and choose **Run Unit Test at Cursor**
(`\dbt-run-unit-test`) to review and run that test on the selected target.

**Generate & Serve Documentation** takes a port and uses bundled dbt Core
to build the documentation from saved files and serve it at `http://127.0.0.1:<port>/`.
This uses an offline PostgreSQL profile: lineage, descriptions, and tests are
included, but there is no warehouse catalog or query execution. Projects with dbt
package dependencies need their packages already installed. **Stop Documentation
Server** or exiting DataPug stops the server. Only the documentation artifacts and
configured docs assets are served, not profiles, logs, or the project directory.


## PostgreSQL schema catalog

Expand a relation in **Explorer → Schema** to see its columns and indexes.
Indexes show key columns in order, included columns, and whether they are
unique, partial, invalid, or deferrable. Partitioned tables nest their visible
children under **Partitions**, including tables that are themselves partitioned.
The catalog also lists sequences, installed extensions, collations, standalone
composite and domain types, and native routines grouped by schema.

On a live connection, select an index or a function/procedure overload and press
**Enter** to open its PostgreSQL definition. **View query** shows the defining
query of a view or materialized view; **Definition** on a table shows column and
constraint definitions, partition keys, and partition bounds where applicable.
Other catalog objects show their settings or type definitions. Aggregate routines
show signatures only. The viewer is read-only and copyable, not a schema dump.
Opening it does not run the displayed SQL, read table rows, or advance sequences.

Unqualified PostgreSQL relation names follow the connection's effective, ordered
`search_path`, including temporary-table shadowing. A table found only in another
schema must be qualified. Use `\refresh-pg-schema` with an exact schema name to
refresh just its metadata; use **Refresh schema** for a full refresh. Neither
action runs your draft. A cached snapshot is not a live visibility check.

Use `\pg-workload` for local workload and index evidence. **Read counters** reads
statistics visible to the connected role. **Read + estimate** also plans the
statement you supplied. Missing extension access, a statistics reset or a short
observation window limits what you can infer. Zero scans alone is not a reason
to drop an index. The review does not enable extensions or change indexes.


## IntelliSense

Local SQL analysis and ranking are source-scoped and offline, using cached metadata.
Bounded predicate-value reads are the explicit exception described below. Completion analyzes the active SQL
statement and query scope rather than listing every catalog column. It understands
aliases and shadowing, nested queries, CTE projections and explicit CTE column lists,
derived tables, local query-function outputs, and legal correlated outer references.
Incomplete quoted identifiers and unrelated unfinished SQL no longer disable the
whole list. Unknown derived names/types stay unknown rather than being invented.
To add another field to a `SELECT` list, type a comma, then type to filter the
available columns. Completion does not insert missing projection commas. It can
stay silent between a finished expression and its existing alias or `FROM` clause.

The last successful catalog snapshot is saved per connection identity in
`schema_cache.json`. After disconnect or restart, table-first completion, columns,
foreign keys, PostgreSQL enum labels, indexes, partition relationships, other catalog
objects, and native routine signatures use that snapshot without contacting the
database. The source header, completion details and permitted
AI schema context mark it **cached, with its capture time; it may be stale**.
Reconnect replaces the snapshot with freshly discovered metadata, including an
empty catalog if permissions or objects changed. No SQL is executed to restore it.
Use **Schema → Refresh schema** to reload the live catalog without running the
draft. A successful `SELECT *` or `SELECT alias.*` from an identifiable table
also checks its returned columns against the catalog, even when it returns no
rows. A mismatch triggers fresh discovery for the explorer, completion and hover;
the query is not rerun. An alias or computed result never becomes a table column.

Only committed catalog metadata is saved. Temporary PostgreSQL objects and routines,
transactions, result rows, distinct-value pools and credentials are excluded.
Definition text is fetched on demand; it is not cached or sent to AI. For
local Parquet, only the selected file's `data` schema survives restart, not in-memory
tables/macros. Cache-save errors preserve live metadata and never relabel a successful
connection or SQL statement as failed. A first successful connection is required:
older builds did not write a durable snapshot that could be recovered retroactively.

- After a table or alias, `WHERE`, `JOIN` and `LEFT JOIN` lead the list. After a
  joined table, expect `ON`/`USING` instead (except for cross and natural joins).
  Table and column slots prioritize exact names, prefixes, word starts and
  contiguous interior matches (at least three characters). Typos and subsequences
  remain fallbacks. `WITH` declarations offer `AS (` after the name and `SELECT` at
  the start of the body or main query.
  Accepting an unfinished keyword such as `SELECT`, `WHERE` or `JOIN` places the
  caret after its separator and opens suggestions for the next slot. Native table
  routines remain available by name, rather than leading empty FROM/JOIN slots.
- In a relation slot or at the start of a PostgreSQL statement, a matching schema
  prefix leads partial table-name matches. Accept the schema to insert `schema.`
  and narrow suggestions to that schema. Accepting a table at the start of a
  statement inserts `SELECT  FROM "schema"."table" AS alias` with the caret
  between SELECT and FROM.
  Accepting a field places the caret directly after its name. After a typed comma,
  IntelliSense excludes fields already projected in that scope.
- **Esc** in the query editor pauses SQL suggestions across typing, newlines and
  page changes. Backslash commands still work. Press **Esc** again to resume if
  IntelliSense is enabled in Settings. Neither keypress requests AI completion.
  **Settings → Auto Complete** controls how columns are inserted. By default,
  accepting the first column in an unbound SELECT generates a short alias and
  adds its source, for example `SELECT e.employee_id FROM hr.employees AS e`.
  The caret stays in the projection list. Turn off **Automatically add FROM**
  to choose the source yourself.
  Visible CTEs and their projected columns are also available before writing
  `FROM`. Accepting `picked.*` in a first projection inserts
  `SELECT p.* FROM picked AS p`. Turn off **Automatically add CTE FROM** to
  keep CTE suggestions without adding their source; turning off
  **Automatically add FROM** disables both kinds of automatic source insertion.
- **Qualify columns** defaults to **always**, using the visible relation alias.
  Choose **when needed** for bare columns with a single local source. Multiple
  sources, ambiguous names, and explicitly typed qualifiers keep their prefixes.
  FROM/JOIN table acceptance still inserts a short collision-free alias, preserving
  an existing alias and avoiding illegal aliases on DML/DDL targets. Mid-token edits undo once.
  Explorer insertions use the same caret scope and preserve schema-qualified names.
  Typing an alias prefix offers the relation and its qualified fields; a dot narrows
  completion to that relation without duplicating the dot or surrounding quotes.
- Declared foreign keys supply JOIN predicates while choosing a joined table and
  entering `ON`, in both directions. CTE and derived-table projections use their
  visible names when they expose every key column from the same input relation.
  Missing, transformed and ambiguous keys are not guessed. Parquet sources do not
  expose foreign keys. `USING` offers common columns. Projection stars expand
  without confusing `COUNT(*)` or multiplication.
  After a typed JOIN key, compatible opposite-side columns are proposed, with
  foreign-key pairs and matching names first. Completing a WHERE/HAVING operand
  proposes type-appropriate comparison operators rather than repeating the operand.
  `IN` creates a parenthesized list and cached values or native literal delimiters
  are offered in the next slot.
- PostgreSQL index names are suggested in index commands. `INSERT … ON CONFLICT`
  offers column lists from matching valid, non-partial, immediate unique indexes
  with plain column keys, excluding included columns. These are suggestions, not
  a server validation result. PostgreSQL catalogs also supply composite and domain
  casts, collations, and names in relevant object commands. dbt table hovers and
  permitted AI schema context include structural index details, not definitions.
- GROUP BY offers the full nonaggregate projection, expanding known `*`/`alias.*`
  fields and retaining complex expressions and unaggregated dependencies of mixed
  aggregate/window expressions. Already-grouped expressions, aliases and ordinals
  are deduplicated. Unresolved stars are not advertised as a complete grouping list.
- INSERT/UPDATE column lists, output aliases in ordering/grouping, native casts,
  window functions and SQL snippets are contextual rather than a global word list.
- PostgreSQL and DuckDB routine catalogs provide real signatures, return types and
  documentation; D1 uses native SQLite aids. Active-argument help prioritizes useful
  fields without pretending to be a complete SQL type checker. Native catalogs are
  captured on connection and successful schema changes, never while typing.
- Saved-function `relation` arguments offer tables and CTEs without adding aliases.
  Subsequent `identifier` arguments offer columns from the supplied preceding
  relations, not the function's output or unrelated query sources. Acceptance inserts
  a single identifier, preserving required quotes; explorer insertion follows the
  same rule. Unknown or ambiguous input relations do not supply guessed columns.
  These suggestions use cached metadata only.
- PostgreSQL enum/domain labels, including native enum-array elements, come from
  catalog metadata without reading rows. Other predicate values can come from rows
  already returned by Run; small native array cells supply element suggestions
  inside a PostgreSQL `ARRAY[]` or DuckDB list. Only proven source columns contribute
  samples; aliases keep the source column identity. Samples accumulate across
  runs within the column and memory limits, newest observations first.
  When entering a text, numeric or list predicate, choose **Select distinct
  ‹column›…** to browse more values, even if the editor already suggests samples.
  The lookup is read-only and does not run or edit your draft. Choose a value to
  replace just the current literal; undo restores it. With the value cache off,
  browsing still works on a connected source and the choices are not retained.
  **Ctrl+Space** can also fetch distinct values on a cache miss. Expanding an
  explorer column uses an explicit distinct read, never a filtered result sample.
  Typing, caret movement, tab switches and restore never fetch values.
  Values stay in memory and are cleared at exit, on reconnect, on schema refresh,
  after writes, and when the value cache settings change. **Clear cache** also
  revokes in-flight value publications. Limits bound retained values, not scan cost.

The popup shows kind, type, provenance and documentation. Long details and AI edit
previews scroll with Alt+Up/Down while keyboard focus stays in the editor. Local
completion remains available during a running query. Typing refreshes are coalesced;
catalog-name decoding, source snapshots and popup layout are reused. Accepting a
suggestion flushes pending local work first. These are editor suggestions, not server
grammar validation or a guarantee that a query will run.
The typing and diagnostic delays are scheduling intervals, not latency guarantees.
For a reproducible offline key-to-visible measurement, see [Verification](CONTRIBUTING.md#verification).

While you type, a red underline marks the exact token in a syntax or binding error.
For example, in `SELECT * FROM orders AS o WHERE x.id = 5`, the editor marks `x`
and tells you which aliases are visible. Hover or press **F9** for the explanation.
Checks cover supported CTEs, nested queries and write commands. They distinguish
ambiguous fields from merged `JOIN USING` keys, flag invalid output positions and
known-width scalar or set-operation mismatches, and check explicit insert targets
against literal values. These are dialect-specific errors; possible type mismatches
remain warnings.
The analysis runs offline, with or without dbt, and never blocks Run. The database
is still authoritative for dynamic SQL, extensions, and uncached metadata.

Direct kitty, Ghostty and WezTerm sessions show a wavy underline. Other terminals
use a straight underline. Set `DATAPUG_UNDERCURL=1` for another terminal that supports
curved underlines, or `=0` to force the straight fallback.

In native SQL and dbt drafts, hover over or select a CTE name at its declaration
or a relation reference, or press **F9** there. The popup shows the authored SQL
and inferred output columns and types. Scroll with the mouse or **Alt+Up/Down**.

### AI completion

F4 (or Ctrl+Shift+Space) requests a proposal through the existing configured
OpenAI-compatible provider. Settings → AI provider retains **Import yolo key**;
import fills the form, and explicit Save chooses whether to remember it. There is
no hidden provider fallback or automatic key import.

**AI completion while typing** is separately opt-in under AI settings. It waits
750 ms after a real edit, not a caret move, page restore or startup. Local suggestions
do not wait for AI. The request sends a bounded current SQL window and permitted
cached schema/signatures—no database reads, tool calls, query history, unrelated
pages or separate row-value payload. SQL literals can themselves contain sensitive
data. Disabling schema sharing also removes schema context from inline requests.

At most three bounded edits are returned, with a 15-second total deadline and no
automatic retry. Edits, caret movement, source/schema/provider/parameter changes,
page/function switches, Escape, pausing IntelliSense and app exit invalidate pending
results. Inspect the preview, then use the configured accept key (Enter by default).
An invisible preview cannot be accepted.
Suggestions never apply automatically—even if chat Auto accept is enabled—and never
execute SQL or save a function. For larger replacements, use the existing Ask AI chat.

## Workspace and keys

Schema, Pages, Functions, Results, SQL preview, History and Conversations retain the
workspace's resizable layout. Metadata IntelliSense remains offline; predicate
value reads and optional inline AI follow the controls above. Pages,
functions, history and chats are isolated by connection identity. Pane resizing,
result selection, clipboard copying and CSV export remain available.
Pages stay in creation order (oldest first), including when opened, edited or
filtered. Up from the first row or an empty list focuses search; Down returns to the list.
Use **Pin Page** (**Alt+P**) below the editor tools to keep a dbt file or query one click away.
**Ctrl+PageUp / Ctrl+PageDown** switches between this workspace's pinned pages. Each keeps its
draft and cursor across switches and restarts. **Unpin Page** removes the tab, not the draft.
Enter in an indented draft carries its leading spaces or tabs to the new line.
Query batches open **Results 1**, **Results 2**, and so on, one tab per statement.
The next run replaces unpinned results. Pin on Results 1 keeps a separate snapshot;
Pin on another result keeps that tab. Pinned tabs are marked ◆.
In a compact terminal such as 80×24, a run opens the full-width output instead
of squeezing rows below the editor. **Alt+2** switches between output and the
editor without losing the caret; **Alt+1** opens or closes Explorer as a drawer.
At larger sizes Explorer and output can stay visible alongside your work, and
**Alt+2** switches focus. Resize the panes when you want a different split.
In Ghostty on macOS and Linux, DataPug uses row-and-column mouse coordinates rather
than pixel coordinates. Click a schema row to browse it or **[x]** to close
Explorer. Type `\schema` in the editor to toggle it back on.
Drag the vertical dividers to resize Explorer or Conversations. Drag the horizontal
line beside **Query results**, or the title itself, to resize the editor and results.
**Close** or **Ctrl+W** closes the selected result tab, including **Results 1**.
Other tabs stay open, and the next run can show fresh results. **[x]** or **Escape**
with results focused hides the whole output window without discarding its tabs.
If the grid has a selection, Escape clears it first. Use `\results` to reopen the window.
After a successful run, each result tab shows its statement’s row count and timing.
The footer shows `Ready` for a single result or the number of results for a batch.
Hover a button to see its bound keyboard shortcut. New Query preserves the current
draft; connection forms retain field focus and selection across edits and connection work.

In **Settings → Keybindings**, select one of the four IntelliSense actions, press
the new shortcut, then choose **Save**. Changes apply immediately and are restored
at startup. **Default** stages the original key for the selected action. The same
key can be used in different contexts, but overlapping shortcuts are rejected.
Typing keys such as Space can navigate or accept when suggestions are visible;
otherwise they type normally. The IntelliSense toggle requires a non-typing key
because it also works with the suggestion list closed.
Esc still dismisses inline AI after the IntelliSense toggle is rebound.

In a multiline draft editor, **click once** to place the cursor. **Double-click**
to select the word between whitespace boundaries (`orders.order_id` stays together).
**Triple-click** to select the whole logical line, including indentation but not its
newline, even if the line wraps on screen. Click and drag to select a custom range.
After accepting a snippet with editable fields, **Tab** and **Shift+Tab** move
between its stops; **Esc** leaves the snippet. Otherwise **Tab** in the SQL query
pane indents at the caret or across selected lines, even when suggestions are
visible; **Shift+Tab** dedents. Both use the active dialect's **Indent size**;
Tab also respects **Use tab character**. Forms retain their field navigation.

**Format SQL** (**Ctrl+Shift+F**) formats the selection or whole SQL draft in one
undo step, in both the query and function editors. Open **Settings → Code
Formatting** to edit **Casing**, **Queries**, **Expressions**, **Spacing**, and
**Indentation**. The form opens on the current dialect; **Dialect profile** lets
you edit PostgreSQL, DuckDB, or Cloudflare D1 (SQLite) without switching sources.
The SQL preview updates as you edit the settings, using sample SQL rather than
your draft.
**Save profile** applies the selected profile to future Format SQL actions.
**Reset to defaults** stages the original style for that profile; save to keep it.
**Format as you type** is off by default. Enable it and save to format query and
function SQL after a brief typing pause with that dialect's profile. Each format
is undoable; opening or restoring a draft does not format it.

By default, **Collapse extra spaces** reduces runs of spaces or tabs between SQL
tokens to one. It leaves existing compact expressions compact: choose **One
space** under **Around operators** to turn `emp=123` into `emp = 123` as well.
Operators, commas, and parentheses each have an override; **Preserve** keeps
their existing horizontal spacing. **Break before predicates** controls whether
`AND` and `OR` start a new line, including in a standalone `WHERE` clause.
**Wrap JOIN** and **Wrap JOIN conditions** are independent. By default, `ON` and
`USING` start on indented lines, including in a standalone `LEFT JOIN` fragment.
**Wrap CASE branches** is on by default. Each `WHEN ... THEN ...` and `ELSE`
starts one indent level below `CASE`; `END AS fieldname` aligns with `CASE`.
Formatting preserves branch expressions and does not add a missing `ELSE`.

The default keeps existing case, uses four-space indentation, and wraps SELECT
lists at five items. Formatting leaves literal text, quoted names, and comment
contents intact. In an enabled dbt workspace, format the authored SQL directly:
Jinja expressions keep their exact spelling, and formatting never renders a
template, runs dbt, or executes SQL. **Always use AS for aliases** makes existing
aliases explicit; it does not invent new names.

Table names have a separate syntax color. **Find** selects literal matches;
Enter / Shift+Enter moves forward / back and wraps.
Fold arrows appear alongside line numbers for multiline sections. Click an arrow
or press **Shift+F7** on its line to collapse or expand that section. **Actions →
Fold/Expand All** (**F7**) expands any folds, or collapses all when none are folded.
Folds never leave the editor or change the SQL. Selection endpoints stay visible;
copying or running a selection still includes any folded lines it spans. Find opens
folds that hide a match.

| Keys | Action |
|---|---|
| Ctrl+Enter / F5 | Run SQL; reads are paged by default |
| Ctrl+Shift+Enter | Run the native statement at the caret |
| Alt+1 / Alt+2 | Toggle Explorer / switch between editor and output |
| F8 | Cancel the pending connection or interrupt the running query |
| Shift+F8 | Return to the most recent query error in the unchanged draft |
| Ctrl+F in SQL | Find in the current draft; Esc closes Find |
| Ctrl+Shift+F in SQL | Format the selection or whole draft |
| Tab / Shift+Tab in a SQL query | Next / previous active snippet stop; otherwise indent / dedent |
| F7 in SQL | Collapse or expand all sections |
| Shift+F7 in SQL | Toggle the section at the caret's line |
| F9 / F12 in SQL | Inspect a field or relation / jump to a known relation definition |
| Shift+F5 | Run one guarded read-only statement |
| Ctrl+Shift+F5 | Explicit native execution instead of guarded paging |
| Ctrl+Right / Ctrl+Left in a result grid | Fetch next / previous page |
| Ctrl+K / F6 | Preview expanded SQL, execute nothing |
| Ctrl+N | New query; new conversation when conversation tabs have focus |
| Ctrl+O | Add PostgreSQL, Cloudflare D1 or local Parquet |
| Ctrl+, | Settings |
| Ctrl+J | Open conversations and focus recent tabs |
| Ctrl+R in function mode | Save and run function preview |
| Ctrl+Space | Open local SQL completion |
| F4 / Ctrl+Shift+Space | Request AI completion |
| Ctrl+A in a text editor or chat composer | Select the entire draft |
| Alt/Option+Left / Right in a text editor or chat composer | Jump by word |
| Alt/Option+Up / Down | Jump by page; scroll completion details instead when they overflow |
| Up Arrow / Down Arrow with completion open (defaults) | Navigate suggestions |
| Enter with completion open (configurable) | Accept completion |
| Esc in the query editor (default toggle) | Pause or resume IntelliSense without changing the saved setting |
| Escape in Explorer (Schema, Pages or Functions) | Hide Explorer and return to the query editor at the same cursor position |
| Escape in the function editor (default bindings) | Return to the query and previous Explorer tab even with suggestions open; preserve the function draft |
| Escape in chat | Hide Conversations and return to the query editor without discarding the chat draft |
| Ctrl+Q | Return from function mode; otherwise quit |

Backslash entries are **editor actions**, available mid-query as well as at the start:
settings, functions, dbt, pages, pane visibility and AI. Only the command span is
removed; surrounding SQL stays intact. Commands inside SQL strings/comments are not
interpreted. These actions are never query clauses. The query language is SQL.

## PostgreSQL release and local service

**PostgreSQL 18.7** is the pinned development and CI target, not the latest major
release. [PostgreSQL 19 has been released](https://www.postgresql.org/about/news/postgresql-19-released-3449/);
the 18.7 checks do not establish compatibility with 19. The workspace and AI context
report the version of the connected server.

`compose.yaml` provides an optional, isolated development service on
`127.0.0.1:55434`, with database/user `datapug` and a dedicated named volume. Set
`DATAPUG_POSTGRES_PASSWORD` in a private `.env.postgres`, then run:

```powershell
docker compose --env-file .env.postgres up -d --build
```

The official 18.7 Docker tags were not available at cutover. `postgres.Dockerfile`
builds the official 18.7 source tarball, verifies its published SHA-256, and retains
the digest-pinned official PostgreSQL runtime/entrypoint. No password is baked into
the image and no sample schema is installed. The build context excludes application
files and secrets. Use a restricted database role and verified TLS for remote
production targets; the development role is not a production security policy.

The server and configured extension modules are rebuilt into a clean staging prefix;
the final image does not inherit older PostgreSQL module binaries.

### SQLite dbt example

In `datapug --setup`, choose **Choose example project → sqlite (no docker required)**.
Enter an empty or new directory and choose **Create**. Cancel before creation leaves
the destination untouched. The new project opens in a separate dbt workspace with no
native SQL connection. Save or skip optional AI setup to start working there. Reopen
the workspace later with `datapug <project-directory>`.

The checkout supplies [pagila.sqlite3](examples/pagila-sqlite/pagila.sqlite3) offline.
An installed copy of DataPug downloads the same pinned file from GitHub **only on
Create**. DataPug verifies its size and SHA-256 before publishing. dbt works
on the project copy, never the tracked database.

With `uv` on PATH, use `\dbt-selection`, choose **build**, and enter
`package:pagila_analytics` under **Select**. Choose **Preview nodes**, then **Run
selection**. The first explicit dbt command can download the isolated SQLite
adapter and Python runtime. No Docker, database credentials or global adapter
installation are needed. The project README gives the equivalent terminal
command. A successful build creates `stg_film` and `pagila_analytics_row_count`
and passes both SQL tests.

The database holds all 46,273 source rows from the same Pagila release as the
PostgreSQL sample. The seven payment tables feed one `payment` view, so its 16,049
payments are not counted twice. PostgreSQL server routines, triggers and type
operators are not SQLite features. See the [source, conversion notes and verification
command](examples/pagila-sqlite/PROVENANCE.txt) for the exact representation.

### Optional Pagila test data

For manual testing, load the DVD-rental dataset from
[Pagila v3.1.0](https://github.com/devrimgunduz/pagila/tree/fef9675714cfba1756df4719b5e36075a7ddf90e)
into a separate `pagila` database. This pinned dataset needs no third-party
extensions; the server remains PostgreSQL 18.7. Seeding is explicit, never part of
application startup or the default container image.

On a fresh service, create a `postgres NOLOGIN` role for the dump's object ownership,
then create `pagila` owned by `datapug`. Download `pagila-schema.sql` and
`pagila-data.sql` from the pinned revision into a temporary directory outside the
checkout. Copy them into the container's `/tmp` directory with
`docker compose --env-file .env.postgres cp`, then import schema and data together:

```powershell
docker compose --env-file .env.postgres exec -T postgres psql -X -U datapug -d pagila -v ON_ERROR_STOP=1 --single-transaction -f /tmp/pagila-schema.sql -f /tmp/pagila-data.sql
```

Do not also import `pagila-insert-data.sql`; it contains the same data.
Run `ANALYZE` after import.

Connect from DataPug with host `127.0.0.1`, port `55434`, database `pagila`, user
`datapug`, schema `public`, SSL mode `disable`, and the password from `.env.postgres`.
The dataset includes 1,000 films, 200 actors, 599 customers, 16,044 rentals,
16,049 payments, views, foreign keys and server routines. Data stays in the
`datapug_postgres-data` volume across container stops; removing that volume deletes it.

## AI assistance and privacy

Configure OpenAI-compatible providers in **Settings → AI providers → Providers**.
AI is optional. Keep named profiles for internal gateways, hosted providers and
local endpoints. Select a profile to edit it, or choose **New provider**. **Save & use**
persists and activates the profile for chat, inline completion and page details;
Cancel discards form edits. Delete provider requires a second confirmation click.
Switching providers revokes pending responses and unapplied proposals.
**yolo-auto account & billing** reopens the same browser links later. Opening a link
does not send a key, change the active provider, or start a subscription.

Enter the base URL (including `/v1` and any gateway path), API key, and optional
request headers. The headers field is free text: one `Name: value` per line, such
as `x-ntnx-harness-device-id: your-device-token`. Header text is visible while editing.
The API-key field takes the token only and sends `Authorization: Bearer …`.
For a custom Authorization header, leave API key blank. Duplicate header names,
control characters and HTTP routing/framing overrides are rejected.

Then choose **Populate models** to issue `GET /models` using that draft's URL, key
and headers, and select an ID from the dropdown. A full `/chat/completions` URL is
also accepted; discovery uses the corresponding `/models` path. Discovery sends
no SQL, follows no redirects, makes one bounded request, and never runs on startup
or while typing. Cancel or edit the connection fields to discard an in-flight
lookup. Manual model-ID entry remains available when discovery is unsupported.
Listing a model does not prove Chat Completions streaming or tool-call support.
If a provider prints a tool invocation instead of sending a structured call, chat
keeps it out of the transcript and reports the problem. No tool runs from printed
text. Use a model and endpoint with Chat Completions tool calling enabled.

Save stores profile names, URLs, selected model IDs, limits and Remember choices
locally. Remember stores **both API keys and header text only in the OS keyring**;
unchecked credentials remain session-only, including across provider switches and
later preference/function saves. JSON contains only credential references.
**Default thinking level** and **Default reasoning effort** belong to each provider
profile. Provider default omits the corresponding request field. Select a value
only if that provider/model supports it. In an individual chat choose **Reasoning**
to set either option for subsequent turns, or inherit the current provider defaults.
Those overrides persist with the conversation without changing other chats.

Enable **Request streaming token usage** for compatible providers that require
`stream_options.include_usage`; OpenAI receives that option automatically. Older
compatible endpoints can leave it unchecked. Counts the provider supplies are
recorded regardless of this option.
Limits can be saved before configuring an endpoint. Locked or unavailable saved
credentials block requests; metadata-only edits preserve their references rather
than silently deleting them. Re-enter missing credentials, or unlock the vault and
restart. Existing single-provider settings load as a Default profile without
rewriting the file until an explicit settings save; secrets never fall back to plaintext.

The chat header identifies the **AI model**, **Current page**, and, in dbt workspaces,
the **dbt model** targeted by the turn. Each turn sends fresh page identity and editor
text; linked-file snapshots are bounded, and a move-only request sends paths, not file
contents. A query page has no implicit existing model. **Open model…** opens the selected
model's page and chat; creating a new model keeps the original page. The assistant also
receives engine guidance and permitted schema/history/function context. Complete proposals
use SQL fences. Manual Apply is required unless **Automatically Apply AI Edits** is enabled;
neither path executes SQL. To authorize one immediate workspace function save, send
`Save function NAME` as its own message. Other function proposals remain available
for review and manual saving without opening the function form.

Past queries in **History** are not sent by default. **Settings → AI providers →
Allow Query History in Chat** is a separate, per-workspace permission from
**Allow Sample Data**. When enabled, a chat history-tool request can send excerpts
of up to ten prior SQL texts, including literals. Inline completion never receives
them. Turning sharing off does not retract data already sent to a provider.

For a question about one object, choose **Attach object** in chat and preview a
local dbt model, test or column. In an estimated Plan tree, **A** previews the
selected node. **Attach to chat** stages the displayed metadata; only sending a
question contacts the provider. That turn uses the attachment and your question,
without the ordinary chat history or tools.

For generated queries, dbt models, and SQL edits, the assistant is instructed to
use short, distinct relation aliases, qualify columns, and give computed outputs
concise names. Inline proposals reuse aliases already in scope. These are
generation instructions, not a rewrite of your SQL or your model's output names.

Schema discovery returns table names and column counts, not the full catalog of
columns. The `schema` tool takes `query` to find tables or `table` to retrieve
typed columns. With `table` set, `query` filters column names. A `next_offset`
can be passed back as `offset` with the same filters to read the next page.
Chat and SQL repair requests send `max_tokens: 8192`. Logs distinguish a provider
stopping at its length limit from DataPug stopping an oversized response stream.
Neither can make an incomplete response applicable. Inline completion retains
its separate, smaller response budget.

For data questions, chat gets a short list of saved function names for the current
source and is instructed to check their definitions before writing equivalent SQL.
It can search beyond that list by name or description. For example, with the quality
templates installed, “how many extra email entries are duplicates?” calls for
`dq_duplicate_count`; “which emails repeat?” needs a function or query that returns
the addresses instead. If no saved function fits, or you ask for standalone SQL,
chat is instructed to write the query directly. No template installation is needed
for the fallback.

**Test AI Queries is on by default.** Before a chat query draft can be applied,
DataPug checks the exact final SQL on its source, expanding saved functions first.
It checks every page of a multi-page proposal, even if the model calls no tools.
By default it uses native `EXPLAIN` without `ANALYZE`: a pass means the database
could plan the query, not that it ran successfully. If SQL fails a lexical or
database syntax/type check, DataPug sends the model the check error and gives it
up to **two repair attempts**. Each corrected draft is checked again. Repairs
cannot call tools or change pages that already passed. Connection and permission
failures are not reasons to rewrite SQL.

If no repair passes, **Apply anyway** copies the last complete query draft into
the editor for manual editing. It never runs it. Failed checks never auto-apply;
invalid proposal formats, stale targets and function-save guards still block Apply.
Turning Test AI Queries off keeps validation offline and disables repairs. Saved
off settings are preserved. Function drafts and inline completions are not run.

**Run read-only test queries** opts into bounded execution instead of planning.
Earlier settings that explicitly enabled execution retain that permission.
Sample Data and auto-accept remain off by default. PostgreSQL/DuckDB checks
use read-only transactions and refuse an existing user transaction. D1 checks
inspect server EXPLAIN bytecode and reject incomplete or unsafe programs; only
execution tests go on to run a bounded outer SELECT. Checks do not update the
editor's results or Run history. Timeouts and row caps do not guarantee cheap
queries or sandbox privileged functions; use a least-privileged database role.

For PostgreSQL, Test AI Queries also enables `explain_query`. It expands saved local
functions and inspects one read-only query using fixed
`EXPLAIN (FORMAT JSON, ANALYZE FALSE)` options. Caller-supplied EXPLAIN/options,
multiple statements, mutations and known unsafe functions are refused. The tool
shares read-only transaction, cancellation and source/permission guards with query
checks, with a deadline of the configured timeout or 30 seconds, whichever is lower.
Plans exceeding 64,000 characters are withheld in full rather than returned as a
partial tree. The driver can buffer the full JSON cell before this output limit;
it is not a peak-memory or database-work guarantee.

Plan scans, joins, row estimates and costs are not measured execution results or
proof that a query will run successfully. ANALYZE stays disabled, but PostgreSQL
planning can evaluate immutable functions. Plans can expose schema details and
SQL literals even when Allow Sample Data is off; no result rows are sampled.
AI plan inspection never changes drafts, results, history or query-execution receipts.

Streaming, questions, steering, cancellation, source/definition guards and saved
chat history remain available. No app HTTP server or browser is involved.

Recent conversations appear as closable tabs with status-colored dots. Hover over a
tab to read its full title, target, and status. Ctrl+J opens conversations and
focuses the strip; arrows navigate, Enter selects, and Delete/Ctrl+W closes a
tab. Closing the last open chat for the current target leaves a fresh composer
ready to type. Closed chats retain their drafts, history, and background requests.
You can open another page while a chat reads context and prepares its proposal.
Auto-Apply and an immediately requested function save require that chat to be
selected, visible, and still on its unchanged target. Returning to the chat does
not auto-apply a pending proposal. History reopens closed chats; permanent deletion
cancels the request. Conversations remain source-scoped.

Choose **Usage** in the assistant, or view **Settings → AI providers**, for the
current workspace's cumulative chat, inline completion and utility statistics.
Requests count actual dispatch attempts, including tool rounds, repairs and retries.
Chat turns count submitted prompts that reached at least one request; accepts count
applied proposals, accepted inline edits, and applied utility results. Cancelled or
discarded responses never count as accepts. Prompt, completion and total tokens are
provider-reported sums, with reporting coverage shown separately for each field;
missing usage is not estimated. These counters are persisted locally by workspace.

While the assistant is working, a wave of the theme’s accent color moves across its
status saying. The words follow the actual stage (connection, generation, schema,
history, functions, or validation), not a timer. Validation means offline lexical/template
checks, not server validation. Retry, cancellation, and error messages stay still.

### Workspace insights: local run receipts

Open `\dreams` and choose **Enable** to collect receipts for *future user-started
runs* in this workspace and target. It does not import SQL history or chats.
Receipts retain keyed identifiers, execution outcomes and client timings, not
SQL text, row values, profiles or prompts. Retention is up to 30 days.

The inbox shows a test that failed in its last two observed executions, or a
statement shape recurring across runs and accounting for at least 20% of captured
client time. Skipped tests are not passes. Client time may include previews; this
is not server-wide workload measurement or proof that an index would help.

Select a card to inspect its receipts. **Dismiss card** hides that observation;
**Forget receipts** deletes its evidence. Disabling collection purges receipts for
that scope. **Explain this card** previews the proposed disclosure; only **Send
reviewed evidence** contacts the configured provider. The inbox does not run SQL,
run dbt or make changes on your behalf.

### Local state

DataPug uses `~/.datapug` unless `DATAPUG_DATA_DIR` is set. Startup never imports
an older application's files or credentials. PostgreSQL passwords, D1 tokens
and remembered AI keys and headers use the native OS keyring. JSON stores
credential references only. Preferences, source metadata (including cached
catalog names, types, documentation and enum labels), SQL drafts, functions, history
and chats remain sensitive plaintext. Protect the data directory and
backups. Separate DataPug sessions can
save different pages in the same workspace. If both change the same query draft, look in
**Pages** for the recovered version. It is a separate page, not a second link that can
overwrite a dbt file. Invalid files and conflicting credential or settings saves still block
unsafe writes.

### Import connections from PGTUI

Close both apps. On the original machine, sign in as the same OS user and unlock
the keyring. Leave the old `~/.pgtui` directory in place: its original absolute
path is part of the keyring identity. Preview, then apply explicitly:

```sh
datapug --migrate-from-pgtui
datapug --migrate-from-pgtui --apply
```

Preview counts connections, Parquet bookmarks, dbt workspace configurations,
project-only bookmarks, protected dbt targets and AI providers without opening
the keyring. Apply imports missing records. Remembered PostgreSQL
passwords, D1 tokens, AI keys and custom headers are copied directly to new OS
keyring entries. Existing DataPug records win; the original files and keyring
entries are unchanged. Re-enter session-only or deleted connection credentials.
dbt settings follow the workspace, including cloned connections and project-only
workspaces. The import preserves the enabled switch (even for a disabled project),
project home, profiles path, target override, runtime override, default sources
YAML path, model preferences and linked PostgreSQL workspace. You can rerun it
after an earlier connection import. A workspace with only default dbt settings
receives the old configuration; an already configured one keeps its settings as
a unit. Protected dbt targets are added without removing existing protections.

No SQL or dbt command runs, and the active workspace does not change. Only paths
are imported: neither project files nor `profiles.yml` are opened or copied.
Drafts, history, functions and chats stay put.

For a custom old data home, pass `--migrate-from-pgtui "path/to/old/data"`, or
set `PGTUI_DATA_DIR`. The destination uses `DATAPUG_DATA_DIR`. To import connections
and Parquet bookmarks but skip dbt and AI settings, add `--connections-only` to both commands.
Providers with a missing referenced secret are skipped. Existing DataPug AI
permissions and the selected provider are preserved.
Each destination file is saved atomically; if a later file fails, the command
reports earlier completed files. Rerun after correcting the problem.

## Development

`uv run pytest -q` runs the suite with generated temporary Parquet data and an
isolated credential backend. Set `DATAPUG_TEST_POSTGRES_DSN` to an isolated PostgreSQL
database to include live engine checks. No bundled data fixtures or example databases ship.
D1 tests exercise the native HTTP adapter against a Cloudflare-protocol harness
backed by temporary SQLite, not a live Cloudflare account. No tokens are required.
The Python package, distribution, and installed command are all named `datapug`.

## License

[MIT](LICENSE). Original copyright attribution retained.
