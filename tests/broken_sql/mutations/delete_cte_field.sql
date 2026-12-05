WITH wanted AS (SELECT item_id FROM batches WHERE note IS NOT NULL)
DELETE FROM items
USING wanted
WHERE items.id = wanted.batch_id;
