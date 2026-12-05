WITH "order" AS (
    SELECT id FROM items WHERE qty IN () OR id IN (
        SELECT item_id FROM batches WHERE
    )
)
SELECT id FROM "order";
