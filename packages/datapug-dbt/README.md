# datapug-dbt

Official dbt extension for [DataPug](https://github.com/harryvgiunta/datapug).

Installs into DataPug automatically via Python entry points (`datapug.extensions`) and adds:

- **dbt Explorer** — project file tree, model/source/seed/snapshot/test navigation, creation, move, rename, and deletion
- **dbt Jinja & YAML IntelliSense** — `ref()`, `source()`, `var()`, macro completion, offline diagnostics, hover, and star expansion
- **Runs panel** — structured dbt run/build/test execution, history, live node progress, and test investigation
- **Interactive Lineage graph** — upstream/downstream model & column tracing, impact analysis, and branch diff overlays
- **YAML Sheet / Form authoring** — structured schema.yml and generic/unit test editing
- **dbt AI skills** — `dbt-model-authoring`, `dbt-test-authoring`, `dbt-macro-authoring`, `dbt-repair`, `dbt-refactor`, and `dbt-documentation`

## Installation

Install DataPug with the official dbt extension (uses your existing `dbt` or `uv run dbt` runtime):

```sh
uv tool install --python 3.13 datapug --with datapug-dbt
```

Or install with bundled `dbt-core` + `dbt-postgres`:

```sh
uv tool install --python 3.13 datapug --with "datapug-dbt[postgres]"
```

To temporarily disable extensions when launching DataPug:

```sh
DATAPUG_DISABLE_EXTENSIONS=1 datapug
```

## License

MIT — see [LICENSE](LICENSE).
