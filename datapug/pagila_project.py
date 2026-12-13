"""Shared contents of the PostgreSQL and SQLite Pagila dbt starters."""

# The PostgreSQL catalog check and the generated dbt sources use the same contract.
PAGILA_INPUTS = {
    "film": ("film_id", "title"),
    "inventory": ("inventory_id", "film_id", "store_id"),
    "rental": ("rental_id", "inventory_id", "customer_id", "rental_date", "return_date"),
    "payment": ("payment_id", "rental_id", "customer_id", "payment_date", "amount"),
}

PAGILA_GUIDE = """
## Explore the DVD rental business

Start with `models/stg_film.sql` and `models/pagila_analytics_row_count.sql`.
The four `stg_` views read the sources in `models/sources.yml`. The count view
should show 1,000 films. Follow `ref()` into `models/marts/` to see how the
meaning of one row (the **grain**) changes:

- `fct_payments`: one receipt, including zero-value payments (16,049 rows).
- `fct_inventory`: one physical DVD, even if never rented (4,581 rows).
- `fct_film_performance`: one title by film ID, even if not stocked (1,000 rows).

Which film earned the most? After building, run this query. On PostgreSQL,
prefix the table with your development schema.

```sql
select title, copy_count, rental_count, revenue_cents
from fct_film_performance
order by revenue_cents desc, film_id
limit 5
```

TELEGRAPH VOYAGE leads with 23,173 cents. Look in `models/properties.yml`
for key and relationship tests. Each query in `tests/` returns only violations.

## Your turn: build fct_rentals

How much did each checkout earn, and which DVDs are still out? The starter
builds without this table. Add `models/marts/fct_rentals.sql` yourself:

1. Start with `ref('stg_rental')`. Keep one row per `rental_id`, including open
   rentals. Keep `customer_id` (the renter), `inventory_id`, `rented_at` and
   `returned_at`. Look up `film_id` and `store_id` in `ref('stg_inventory')`.
2. Add `payment_count` and `revenue_cents` from `ref('fct_payments')`. A payer
   need not be the renter. Group receipts by rental before joining and keep
   unpaid rentals with zero counts and cents. See how `fct_film_performance`
   combines measures without multiplying rows.
3. Document the grain in `models/properties.yml`. Test `rental_id` for
   uniqueness and nulls. Add a SQL test that compares your total revenue to
   the payments table, then run the full build again.

Check your result: 16,044 rentals, 183 with no return, 16,049 payments and
6,741,651 cents. Rental 4591 should appear once, with customer 182, six
payments and 1,394 cents.
"""

PAGILA_FILES = (
    ("models/stg_film.sql", "select *\nfrom {{ source('raw_input', 'records') }}\n"),
    ("models/pagila_analytics_row_count.sql", "select count(*) as row_count\nfrom {{ ref('stg_film') }}\n"),
    ("models/stg_inventory.sql", """\
select inventory_id, film_id, store_id
from {{ source('raw_input', 'inventory') }}
"""),
    ("models/stg_rental.sql", """\
select
    rental_id,
    inventory_id,
    customer_id,
    rental_date as rented_at,
    return_date as returned_at
from {{ source('raw_input', 'rental') }}
"""),
    ("models/stg_payment.sql", """\
select
    payment_id,
    rental_id,
    customer_id as payer_id,
    payment_date as paid_at,
    -- Round each receipt before summing to avoid floating-point drift in SQLite.
    cast(round(amount * 100) as integer) as amount_cents
from {{ source('raw_input', 'payment') }}
"""),
    ("models/marts/fct_payments.sql", """\
select
    p.payment_id,
    p.rental_id,
    p.payer_id,
    p.paid_at,
    i.film_id,
    i.store_id,
    p.amount_cents
from {{ ref('stg_payment') }} as p
join {{ ref('stg_rental') }} as r on r.rental_id = p.rental_id
join {{ ref('stg_inventory') }} as i on i.inventory_id = r.inventory_id
"""),
    ("models/marts/fct_inventory.sql", """\
select
    i.inventory_id,
    i.film_id,
    i.store_id,
    -- Count actual checkouts, not the empty row for an unrented copy.
    count(r.rental_id) as rental_count,
    case
        when count(r.rental_id) > count(r.returned_at) then 'rented'
        else 'available'
    end as stock_status
from {{ ref('stg_inventory') }} as i
left join {{ ref('stg_rental') }} as r on r.inventory_id = i.inventory_id
group by i.inventory_id, i.film_id, i.store_id
"""),
    ("models/marts/fct_film_performance.sql", """\
-- Joining copies directly to receipts would count each copy once per payment.
with stock as (
    select film_id, count(*) as copy_count, sum(rental_count) as rental_count
    from {{ ref('fct_inventory') }}
    group by film_id
),
sales as (
    select film_id, count(*) as payment_count, sum(amount_cents) as revenue_cents
    from {{ ref('fct_payments') }}
    group by film_id
)
select
    f.film_id,
    f.title,
    coalesce(stock.copy_count, 0) as copy_count,
    coalesce(stock.rental_count, 0) as rental_count,
    coalesce(sales.payment_count, 0) as payment_count,
    coalesce(sales.revenue_cents, 0) as revenue_cents
from {{ ref('stg_film') }} as f
left join stock on stock.film_id = f.film_id
left join sales on sales.film_id = f.film_id
"""),
    ("models/properties.yml", """\
version: 2

models:
  - name: stg_film
    description: One catalog entry per film, including titles not stocked in stores.
    columns:
      - name: film_id
        description: Catalog key checked by tests/valid_input_key.sql.
      - name: title
        data_tests: [not_null]

  - name: pagila_analytics_row_count
    description: One row with the size of the film catalog.
    columns:
      - name: row_count
        description: Number of staged films, not physical copies.

  - name: stg_inventory
    description: One physical copy of a film at a store.
    columns:
      - name: inventory_id
        data_tests: [unique, not_null]
      - name: film_id
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('stg_film')
                field: film_id
      - name: store_id
        data_tests: [not_null]

  - name: stg_rental
    description: One checkout of a physical copy, whether returned or not.
    columns:
      - name: rental_id
        data_tests: [unique, not_null]
      - name: inventory_id
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('stg_inventory')
                field: inventory_id
      - name: customer_id
        description: Customer who checked out the copy.
        data_tests: [not_null]
      - name: rented_at
        data_tests: [not_null]
      - name: returned_at
        description: Null while the rental is open.

  - name: stg_payment
    description: One receipt from the parent payment relation across all months.
    columns:
      - name: payment_id
        data_tests: [unique, not_null]
      - name: rental_id
        data_tests:
          - not_null
          - relationships:
              arguments:
                to: ref('stg_rental')
                field: rental_id
      - name: payer_id
        description: Paying customer, not necessarily the renter.
      - name: paid_at
        data_tests: [not_null]
      - name: amount_cents
        description: Amount collected in whole cents, including zero-value receipts.
        data_tests: [not_null]

  - name: fct_payments
    description: One payment attributed to the rented film and its stocking store.
    columns:
      - name: payment_id
        data_tests: [unique, not_null]
      - name: rental_id
        description: Multiple payments can refer to the same checkout.
      - name: amount_cents
        description: Sum this measure for revenue, not the catalog rental rate.

  - name: fct_inventory
    description: One row per physical copy at the time of the build.
    columns:
      - name: inventory_id
        data_tests: [unique, not_null]
      - name: rental_count
        description: Lifetime checkouts, including any open rental.
      - name: stock_status
        data_tests:
          - not_null
          - accepted_values:
              arguments:
                values: ['available', 'rented']

  - name: fct_film_performance
    description: Lifetime inventory, checkout and payment totals per film across stores.
    columns:
      - name: film_id
        data_tests: [unique, not_null]
      - name: copy_count
        description: Number of DVDs stocked across all stores.
      - name: rental_count
        description: Number of checkouts, not receipts.
      - name: payment_count
        description: Number of receipts, including zero-value payments.
      - name: revenue_cents
        description: Total collected for this film in whole cents.
        data_tests: [not_null]
"""),
    ("tests/valid_row_count.sql", """\
select count(*) as failing_count
from {{ ref('pagila_analytics_row_count') }}
having count(*) <> 1
    or count(row_count) <> 1
    or min(row_count) <> (select count(*) from {{ source('raw_input', 'records') }})
"""),
    ("tests/valid_input_key.sql", """\
select staged."film_id" as failing_key
from {{ ref('stg_film') }} as staged
group by staged."film_id"
having staged."film_id" is null or count(*) > 1
"""),
    ("tests/valid_rental_dates.sql", """\
select rental_id, rented_at, returned_at
from {{ ref('stg_rental') }}
where returned_at < rented_at
"""),
    ("tests/valid_payment_amounts.sql", """\
select payment_id, amount_cents
from {{ ref('stg_payment') }}
where amount_cents < 0
"""),
    ("tests/valid_inventory_status.sql", """\
-- A rented copy must have exactly one open checkout; an available copy has none.
select i.inventory_id, i.stock_status, count(r.rental_id) as open_rentals
from {{ ref('fct_inventory') }} as i
left join {{ ref('stg_rental') }} as r
    on r.inventory_id = i.inventory_id and r.returned_at is null
group by i.inventory_id, i.stock_status
having count(r.rental_id) <> case when i.stock_status = 'rented' then 1 else 0 end
"""),
    ("tests/reconcile_film_performance.sql", """\
-- Check for rows lost or counted more than once along either join path.
with totals as (
    select
        count(*) as films,
        sum(copy_count) as copies,
        sum(rental_count) as rentals,
        sum(payment_count) as payments,
        sum(revenue_cents) as revenue_cents
    from {{ ref('fct_film_performance') }}
)
select *
from totals
where films <> (select count(*) from {{ ref('stg_film') }})
   or copies <> (select count(*) from {{ ref('stg_inventory') }})
   or rentals <> (select count(*) from {{ ref('stg_rental') }})
   or payments <> (select count(*) from {{ ref('stg_payment') }})
   or revenue_cents <> (select sum(amount_cents) from {{ ref('stg_payment') }})
"""),
)
