# Install DataPug and connect a source

[User guide](../GUIDE.md)

## Install and open a project

Install [uv](https://docs.astral.sh/uv/), then run:

```sh
uv tool install --python 3.13 git+https://github.com/harryvgiunta/datapug.git
```

- In a dbt project, run `datapug .` to open it. From elsewhere, use `datapug <project-directory>`.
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

## Connect a source

A new workspace is blank and disconnected. Press **Ctrl+O**, choose a source, and enter:

| Source | What you need |
| --- | --- |
| PostgreSQL | Host, port, database, user, password, schema, and SSL mode. Use a restricted role; native SQL can change data and schema. |
| Cloudflare D1 | Account ID, database name or UUID, and API token. DataPug resolves names through Cloudflare's API. |
| Local Parquet | One existing `.parquet` or `.pq` file on this machine. Query it as `data` in DuckDB. No URLs, network shares, or globs. |

**Test** and **Cancel** save nothing. **Add** selects the workspace. Leave **Remember** off to keep credentials only for this session; turn it on to use your OS keyring.

On later launches, DataPug reconnects only the selected saved source. It doesn't run the saved SQL. Missing credentials leave the source disconnected; **F8** or **Cancel connection** stops a pending connection without running queued SQL.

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
