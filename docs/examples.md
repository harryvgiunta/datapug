# Try DataPug with Pagila

[User guide](../GUIDE.md)

To explore dbt or [practice tracing lineage](lineage.md), start with the SQLite example. Use the PostgreSQL instructions only if you want a local server.

## SQLite dbt example

1. Open the source menu and choose **Load example project → sqlite (no docker required)**. You can also use **Choose example project** in `datapug --setup`.
2. Choose **Create**. Each load suggests a new directory (`pagila_analytics_sqlite`, then `_2`, `_3`, and so on), or you can pick another empty or new directory. Existing projects, data, drafts and AI settings are kept. Optional AI setup appears only when no provider is configured.
3. The **Schema** tab shows the SQLite project's tables, views and columns without a build. Open `models/stg_film.sql` under **dbt → Files** to inspect the project. To reopen it later, run `datapug .` in its directory.

**To build the example:** With `uv` on `PATH`, click **Run** from the project README. **Build** and `package:pagila_analytics` are already selected. Choose **Preview nodes**, then **Run selection**. The first dbt command can download the isolated SQLite adapter and Python runtime. Reopening with `datapug .` also selects that runtime without a saved override.

**To run a model:** Open the **Run** dropdown above the editor, choose **Model + predecessors (ancestors)**, then choose `models/pagila_analytics_row_count.sql` if a model picker appears. The command starts on the displayed SQLite target and reports progress in **Runs**.

**To run an open test:** Open `tests/valid_row_count.sql` and press **F5**. **Build & test** starts immediately, building its upstream models and running just that test. Choose **Test file** to test existing models without rebuilding them. Click **Runs** to revisit the result; **Ctrl+click** a test row to open its file.

A successful build creates eight views (seven staging models and `pagila_analytics_row_count`), three fact tables and three dimension tables. The count is 1,000 films. The generated README includes terminal commands, a query joining all three dimensions and a [rental modeling exercise](#build-the-missing-rentals-fact-table).

**AI Apply is not a build:** Applying a new model saves its project files. Choose a model run from the **Run** dropdown to create its table or view in SQLite. The schema reloads after the dbt run; use **Refresh schema** after changes made outside DataPug. Schema reads are metadata-only and do not create a native SQLite connection.

**To remove an example:** Select it in the source menu, choose **Remove project from list**, and confirm. Its files, database and saved drafts stay intact so you can reopen it. Delete that example's directory yourself when you no longer want its files. Other example copies are independent.

**To query the example:** Press **Alt+W** to leave the README. Enter `select count(*) as films from main.film` and press **Ctrl+Enter**. The SQLite dbt target returns `1000` even before a build. After building, you can also query `pagila_analytics_row_count`. No PostgreSQL connection is involved.

The checkout includes the [SQLite database](../examples/pagila-sqlite/pagila.sqlite3); an installed copy downloads that pinned file only on **Create** and verifies its size and checksum. The dbt example does not add a general SQLite-file connection to DataPug. See the [data source and conversion notes](../examples/pagila-sqlite/PROVENANCE.txt).

## Build the missing rentals fact table

Both the SQLite and PostgreSQL projects build and pass their tests before you start this exercise. Explore `models/marts/` first:

| Table | What one row represents | Pagila rows |
| --- | --- | ---: |
| `fct_payments` | A receipt, with the film, store and amount in cents | 16,049 |
| `fct_inventory` | A DVD copy, with its checkout count and current availability | 4,581 |
| `fct_film_performance` | A catalog film, including titles with no copies | 1,000 |
| `dim_film` | A film with its rating, runtime and rental terms | 1,000 |
| `dim_customer` | A customer with their registration date, home store and location | 599 |
| `dim_store` | A branch with its manager ID, district, city and country | 2 |

Join `fct_payments` to `dim_film` on `film_id`, `dim_store` on `store_id` and `dim_customer` on `payer_id = customer_id`. The DVD's store can differ from the payer's `home_store_id`. The README query uses that distinction to compare revenue from customers registered at another branch.

**Your task:** How much did each rental earn, and which DVDs are still out? Create `models/marts/fct_rentals.sql` with one row per checkout. Use `stg_rental` for the renter and timestamps, `stg_inventory` for the film and store, and `fct_payments` for receipt counts and revenue. Keep open and unpaid rentals.

**Watch the grain:** Rental `4591` has six payments from different customers. A direct join repeats the checkout. Look at how `fct_film_performance` groups each input before joining. Your result should show one row for that rental, customer `182` and `1,394` cents.

Add `unique` and `not_null` tests for `rental_id` in `models/properties.yml` and a relationship test from the renter's `customer_id` to `dim_customer`. Use `tests/reconcile_film_performance.sql` as a guide for checking totals. Rebuild the project and check for **16,044 rentals**, **183 still open**, **16,049 payments** and **6,741,651 cents**.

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
