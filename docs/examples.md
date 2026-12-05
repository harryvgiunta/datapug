# Try DataPug with Pagila

[User guide](../GUIDE.md)

To explore dbt or [practice tracing lineage](lineage.md), start with the SQLite example. Use the PostgreSQL instructions only if you want a local server.

## SQLite dbt example

1. Run `datapug --setup`. Choose **Choose example project → sqlite (no docker required)**.
2. Pick an empty or new directory and choose **Create**. Save or skip optional AI setup. You now have a project with its own writable copy of Pagila and no native SQL connection.
3. Open `models/stg_film.sql` under **dbt → Files**. You can inspect the project without a build. To reopen it later, run `datapug .` in its directory.

**To build the example:** With `uv` on `PATH`, open `\dbt-selection`. Choose **build**, enter `package:pagila_analytics` under **Select**, choose **Preview nodes**, then **Run selection**. The first explicit dbt command can download the isolated SQLite adapter and Python runtime.

A successful build creates two views, `stg_film` and `pagila_analytics_row_count`, and passes two SQL tests. The count is 1,000 films. The generated project README gives the equivalent terminal commands.

The checkout includes the [SQLite database](../examples/pagila-sqlite/pagila.sqlite3); an installed copy downloads that pinned file only on **Create** and verifies its size and checksum. The dbt example does not add a general SQLite-file connection to DataPug. See the [data source and conversion notes](../examples/pagila-sqlite/PROVENANCE.txt).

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
5. Connect with database `pagila`, schema `public`, and SSL mode `disable` for this local service. In setup, **Choose example project → Docker (PostgreSQL)** connects to that database; check **make with example dbt project** to create the companion project.

Stopping the service keeps the data. Removing its `datapug_postgres-data` volume deletes it. For remote databases, use a restricted role and verified TLS, not the development settings above.
