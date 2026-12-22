# Install DataPug and connect a source

[User guide](../GUIDE.md)

## Install and open a project

Install [uv](https://docs.astral.sh/uv/), then install either the lightweight core SQL IDE or core + the official **`datapug-dbt`** extension:

```sh
# Lightweight core SQL IDE (PostgreSQL, Cloudflare D1, Parquet, Git, AI — no dbt bundle)
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git

# Core IDE + official datapug-dbt extension (uses your project's dbt / uv run dbt)
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git \
  --with "git+https://github.com/harryvgiunta/datapug.git#subdirectory=packages/datapug-dbt"
```

- To bundle `dbt-core` and `dbt-postgres` inside the tool environment as well, use the `[postgres]` extra on `datapug-dbt`.
- Set `DATAPUG_DISABLE_EXTENSIONS=1` to run the core IDE with extensions disabled while preserving saved dbt workspace metadata.
- With `datapug-dbt` installed, run `datapug .` in a dbt project to open it. From elsewhere, use `datapug <project-directory>`.
- Run `datapug` without a directory for [first-run setup](../GUIDE.md#first-run-setup). Use `datapug --setup` to replay it, including after migration.
- If your shell can't find `datapug`, add the directory printed by `uv tool dir --bin` to `PATH`, then try `datapug --version`.

**Prefer a release?** Download a `.whl` from [GitHub Releases](https://github.com/harryvgiunta/datapug/releases). From the download folder, pass its filename to `uv tool install --python 3.13`, for example `uv tool install --python 3.13 ./datapug-0.1.0-py3-none-any.whl`. Don't install `pgtui` from PyPI; it's a different application.

## Run from a checkout

```sh
uv sync --locked
uv run datapug
```

On Linux you can instead run `sh install.sh`, then `.venv/bin/datapug`. Start the installer as your normal user, not with `sudo`. It reuses `uv` or installs it in `~/.local/bin`, syncs the locked environment, and checks the launcher and keyring.

| Linux installer option | When to use it |
| --- | --- |
| `sh install.sh --check` | Check the setup without downloading or installing anything. A missing keyring is a warning. |
| `sh install.sh --with-keyring` | Install missing GNOME Keyring and D-Bus packages with `dnf` or `apt-get`. Only the system package install may need `sudo`. |
| `sh install.sh --check --with-keyring` | Require a discoverable native keyring. This does not unlock or test credentials. |

To make the global command track this checkout, close DataPug and run `uv tool install --force --editable .`. Update an older launcher before treating a newer checkout's `workspace.json` as corrupt.

## Upgrade DataPug

Interactive workspace launches check in the background for a newer commit on the official DataPug GitHub HTTPS branch you installed. The default is to notify you. An unavailable network doesn't prevent opening or closing the editor. Setup, help, version, migration and noninteractive launches don't check. Set `UV_OFFLINE=1` to skip network checks for that launch.

In **Settings → General**, select your update preference:

- **Notify:** show an update notice. To install it, close DataPug and run `datapug upgrade`.
- **Automatic:** show the notice, then install after a normal quit if the workspace saved successfully. DataPug rechecks the update and defers if another interactive session is using the installation. Open DataPug again to use the new code.
- **Off:** skip the startup check and automatic installation. `datapug upgrade` is still available.

Checks look for a change to your installed Git branch, even if the package version is unchanged. They don't send your SQL, database credentials or dbt project contents. Dirty checkouts, detached branches, fixed wheels, pinned commits or tags, and unofficial repositories are not automatically updated.

The manual `datapug upgrade` command updates the copy you launched, not the dbt project in your current directory:

- **GitHub uv tool install:** uv updates DataPug and its dependencies from the source you originally installed. It does not switch you from the default branch to `dev`.
- **Git checkout:** from the DataPug checkout, run `uv run --locked datapug upgrade`. It fast-forwards your current branch from its configured upstream and syncs the checkout environment from `uv.lock`. For a global editable install, it fast-forwards the linked checkout and updates the tool environment instead. It stops on local changes or diverged history; it never stashes, resets, or switches branches.
- **Downloaded wheel:** install the newer release wheel with `uv tool install --python 3.13 <path-to-new-wheel>`. A fixed wheel does not track a Git branch.

**Don't have `upgrade` yet?** Once the command is on your installed branch, run `uv tool upgrade datapug` once for a GitHub tool install. For an older checkout, run `git pull --ff-only`, then `uv sync --locked` (or `uv tool install --force --editable .` for a global editable launcher).

To open a dbt project actually named `upgrade`, use `datapug ./upgrade`.

## Optional OMP agent runtime

DataPug installs as a pure-Python wheel with no mandatory Node, Bun, or Docker dependency. Native SQL, IntelliSense, dbt runs, and stateless OpenAI-compatible AI utilities (inline completion, page metadata, Document Project descriptions, evidence explanation, and Dreams) work without installing any extra binary.

To enable interactive OMP-backed AI chat and multi-file overlay authoring, install the `omp` CLI (Protocol v2) and verify it under **Settings → AI: Runtime & Sandbox → Check runtime**. DataPug resolves `omp` in order: `DATAPUG_OMP_BIN`, your configured path in Settings, then `PATH`. DataPug never downloads or auto-installs `omp`; if `omp` is absent or lags behind after `datapug upgrade`, OMP chat degrades gracefully with an actionable status notice while all editor, database, dbt, and stateless utility features continue working.

## Connect a source

A new workspace is blank and disconnected. Press **Ctrl+O**, choose a source, and enter:

| Source | What you need |
| --- | --- |
| PostgreSQL | Host, port, database, user, password, schema, and SSL mode. Use a restricted role; native SQL can change data and schema. |
| Cloudflare D1 | Account ID, database name or UUID, and API token. DataPug resolves names through Cloudflare's API. |
| Local Parquet | One existing `.parquet` or `.pq` file on this machine. Query it as `data` in DuckDB. No URLs, network shares, or globs. |

**Test** and **Cancel** save nothing. **Add** selects the workspace. Leave **Remember** off to keep credentials only for this session; turn it on to use your OS keyring.

On later launches, DataPug reconnects only the selected saved source. It doesn't run the saved SQL. Missing credentials leave the source disconnected; **F8** or **Cancel connection** stops a pending connection without running queued SQL. A [PostgreSQL connection from a dbt profile](dbt-projects.md#open-an-existing-project) stays disconnected until you review the profile and choose **Connect PostgreSQL**.

## Headless Linux or a locked keyring

- For a connection, uncheck **Remember credentials in system keyring**, then choose **Add**. For an AI provider, uncheck **Remember API key and headers in system keyring** before **Save & use**.
- Enter the secret again next time. There is no plaintext fallback.
- To remember secrets, run an unlocked Secret Service provider in the same user D-Bus session as DataPug. See [python-keyring's headless setup](https://keyring.readthedocs.io/en/latest/#using-keyring-on-headless-linux-systems).

## Try setup without changing your settings

In a new PowerShell window from the checkout:

```powershell
$env:DATAPUG_DATA_DIR = Join-Path ([IO.Path]::GetTempPath()) ("datapug-setup-" + [guid]::NewGuid())
uv run --locked datapug --setup
```

On macOS or Linux, use `DATAPUG_DATA_DIR="$(mktemp -d)" uv run --locked datapug --setup`. Choose **Continue offline**. The temporary directory isolates app state, not external databases or project files; use a disposable project for file creation.
