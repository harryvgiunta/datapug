# Try DataPug with Pagila

[User guide](../GUIDE.md)

To explore dbt or [practice tracing lineage](lineage.md), start with the SQLite example. Use the PostgreSQL instructions only if you want a local server.

**Sample data:** Thanks to [Devrim Gündüz and the Pagila contributors](https://github.com/devrimgunduz/pagila) for the DVD rental schema and data, [Robert Treat](https://github.com/xzilla/pagila) for his work on the PostgreSQL port, and Mike Hillyer of the MySQL AB documentation team for the original [Sakila database](https://dev.mysql.com/doc/sakila/en/sakila-introduction.html).

## SQLite dbt example

On first launch or on the first step of `datapug --setup`, choose **Try DataPug** for a local copy of Pagila DVD rentals. No database account, Docker, Git or AI provider is required.

1. Review the download and choose an empty or new directory with an existing parent. **Enter** in the directory field focuses **Create**; press **Enter** again to confirm the GitHub download. **Esc** goes back without downloading. Creation does not run a query or build models.
2. In the focused blank query beside `README.md`, enter:

   ```sql
   select count(*) as films from main.film
   ```

3. Press **Ctrl+Enter** or click **RUN SQL**. The SQLite **dbt target** returns `1000` before the first build. This is not a native SQLite connection. The first dbt command uses `uv` on `PATH` and may download Python and the isolated `dbt-sqlite` adapter. If the runtime is unavailable, your query stays intact. Install `uv` or choose a [dbt-sqlite runtime](dbt-projects.md#choose-the-dbt-profile-target-and-runtime), then retry.
4. Browse **Schema**, open `models/stg_film.sql` under **dbt → Files**, or return to `README.md` to preview the build selection. After building, you can also query `pagila_analytics_row_count`.

AI setup stays out of this path unless you select **Open AI exercise (draft only)**. You can also set it up later from [chat](ai.md#ask-about-a-page-dbt-project-or-local-function).

### Open a clone or create another copy

The [Pagila Analytics repository](https://github.com/harryvgiunta/pagila-analytics) is a standalone dbt project, not part of the DataPug install. [Use the template](https://github.com/harryvgiunta/pagila-analytics/generate) for your own GitHub remote, or open a clone directly:

```sh
git clone https://github.com/harryvgiunta/pagila-analytics.git
cd pagila-analytics
datapug .
```

In a clone, open `README.md` under **dbt → Files** and run the first build to populate the local warehouse. The tracked `data/public.db` stays unchanged. To start without Git or browse the raw tables before building, use the example menu instead:

1. Open the source menu and choose **Load example project → sqlite (no docker required)**. You can also use **Choose example project** in `datapug --setup`.
2. Choose **Create**. Each load suggests a new directory (`pagila_analytics_sqlite`, then `_2`, `_3`, and so on), or you can pick another empty or new directory. Existing projects, data, drafts and AI settings are kept. The menu and full guide open the README and offer optional AI setup if no provider is configured. Press **Ctrl+N** to open a blank query for the SQL above.
3. The **Schema** tab shows the SQLite project's tables, views and columns without a build. Open `models/stg_film.sql` under **dbt → Files** to inspect the project. To reopen it later, run `datapug .` in its directory.

**To build the example:** With `uv` on `PATH`, open the project README and choose **Run selection…**. **Build** and `package:pagila_analytics` are already selected. Choose **Preview nodes**, then **Run selection**. The first dbt command can download the isolated SQLite adapter and Python runtime. Reopening with `datapug .` also selects that runtime without a saved override.

**To run a model:** Open the **Run** dropdown above the editor, choose **Model + predecessors (ancestors)**, then choose `models/pagila_analytics_row_count.sql` if a model picker appears. The command starts on the displayed SQLite target and reports progress in **Runs**.

**To run an open test:** Open `tests/valid_row_count.sql` and press **F5**. **Build & test** starts immediately, building its upstream models and running just that test. Choose **Test file** to test existing models without rebuilding them. Click **Runs** to revisit the result; **Ctrl+click** a test row to open its file.

A successful build creates 15 models and runs 64 tests. The film count is 1,000. The project README includes terminal commands and a [staff and rentals exercise](#build-staff-and-rentals-with-ai-and-git).

**AI Apply is not a build:** Applying a new model saves its project files. Choose a model run from the **Run** dropdown to create its table or view in SQLite. The schema reloads after the dbt run; use **Refresh schema** after changes made outside DataPug. Schema reads are metadata-only and do not create a native SQLite connection.

**To remove an example:** Select it in the source menu, choose **Remove project from list**, and confirm. Its files, database and saved drafts stay intact so you can reopen it. Delete that example's directory yourself when you no longer want its files. Other example copies are independent.

Both example wizards download the [pinned project release](https://github.com/harryvgiunta/pagila-analytics/releases/tag/v1.0.1) only on **Create** and verify its size and SHA-256. The SQLite wizard copies the input into a private `pagila.sqlite3` and points sources at `main`. The PostgreSQL wizard uses `public` and leaves out the SQLite file and local profile. See [data provenance](https://github.com/harryvgiunta/pagila-analytics/blob/dev/data/PROVENANCE.txt).

<a name="build-the-missing-rentals-fact-table"></a>
## Build staff and rentals with AI and Git

Build the example before starting the exercise. The [project walkthrough](https://github.com/harryvgiunta/pagila-analytics#your-turn-who-handled-each-checkout-and-how-much-did-it-earn) covers branching, drafting the two missing models, testing and committing. A clone already has Git history. When creating a copy through the menu you can choose **Set up local Git** and **Open AI exercise (draft only)**. Neither is required.

Follow [EXERCISE.md](https://github.com/harryvgiunta/pagila-analytics/blob/dev/EXERCISE.md) manually or paste it into [Ask AI](ai.md#ask-about-a-page-dbt-project-or-local-function). Review the changes, run a full build and [commit](dbt-files.md#sync-commit-and-review-changes-with-git) on your own feature branch.

## Start the local PostgreSQL service

1. From the DataPug checkout, set `DATAPUG_POSTGRES_PASSWORD` in a private `.env.postgres` file.
2. Start the service:

   ```sh
   docker compose --env-file .env.postgres up -d --build
   ```

3. In DataPug, press **Ctrl+O** and choose PostgreSQL. Use host `127.0.0.1`, port `55434`, database `datapug`, user `datapug`, and the password you set.

The container starts empty. Development and CI use PostgreSQL **18.7**; the app reports the version of the server you're actually using. The image builds the checksummed source and extensions on the pinned runtime. Only the local loopback port is exposed.

## Optional Pagila test data

Do this only on the development service. It loads the DVD-rental dataset into a **separate database**; neither DataPug startup nor the setup guide imports data.

1. On a fresh service, create a `postgres` role with `NOLOGIN` for object ownership. Create a `pagila` database owned by `datapug`.
2. Download `pagila-schema.sql` and `pagila-data.sql` from [Pagila v3.1.0](https://github.com/devrimgunduz/pagila/tree/fef9675714cfba1756df4719b5e36075a7ddf90e) into a temporary directory. Copy both into the container's `/tmp` using `docker compose --env-file .env.postgres cp`.
3. Import the schema and data together:

   ```sh
   docker compose --env-file .env.postgres exec -T postgres psql -X -U datapug -d pagila -v ON_ERROR_STOP=1 --single-transaction -f /tmp/pagila-schema.sql -f /tmp/pagila-data.sql
   ```

4. Run `ANALYZE` in `pagila`. Do **not** import `pagila-insert-data.sql`; it duplicates the data.
5. Connect with database `pagila`, schema `public`, and SSL mode `disable` for this local service. In setup, open **Choose example project**. To create the companion dbt project, check **make with example dbt project** before selecting **Docker (PostgreSQL)**.

Stopping the service keeps the data. Removing its `datapug_postgres-data` volume deletes it. For remote databases, use a restricted role and verified TLS, not the development settings above.
