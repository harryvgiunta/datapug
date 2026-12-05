SELECT id, qty FROM items
EXCEPT
SELECT item_id FROM batches;
