# Import connections and settings from PGTUI

[User guide](../GUIDE.md)

The import copies missing records into DataPug. It leaves PGTUI's files and keyring entries in place. No SQL or dbt command runs, and your active workspace does not change.

## Preview, then apply

1. Close both apps. On the original machine, sign in as the same OS user. Do not move the old `~/.pgtui` directory: its absolute path identifies the saved credentials.
2. Preview what would be imported. This does not write files or open the keyring:

   ```sh
   datapug --migrate-from-pgtui
   ```

3. To import the missing items, unlock your OS keyring and run:

   ```sh
   datapug --migrate-from-pgtui --apply
   ```

For **connections and Parquet bookmarks only**, add `--connections-only` to both commands. For a custom old data home, pass its original path after `--migrate-from-pgtui` or set `PGTUI_DATA_DIR`. The destination is `~/.datapug` unless you set `DATAPUG_DATA_DIR`.

## What moves?

| Item | Result |
| --- | --- |
| PostgreSQL, D1, and Parquet | Imports connections and bookmarks. Remembered passwords and tokens are copied to **new OS keyring entries**. Enter session-only or deleted credentials again. |
| dbt workspaces | Imports project homes, enabled state, profiles path, target and runtime overrides, default sources YAML, and model preferences. Project-only bookmarks, PostgreSQL links, and protected targets are included. |
| AI providers | Imports PGTUI v3 profiles, remembered keys, and custom headers cleanly into DataPug's v4 settings format. A provider with a missing referenced secret is skipped. DataPug keeps its existing permissions, selected provider, and safe defaults (never auto-authorizing dbt hooks or broad warehouse writes from legacy SQL check toggles). |
| Drafts, history, functions, chats | Stay in PGTUI. Project files and `profiles.yml` are neither opened nor copied. |

**Already imported connections?** You can rerun the command for dbt settings. A workspace with only defaults takes the old configuration; an already configured workspace keeps its settings. Existing target protections are preserved.

**Did a save fail?** Each destination file is saved separately. Check which files the command says it completed, fix the reported problem, and rerun. Existing DataPug records win.
