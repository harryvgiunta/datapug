INSERT INTO items (id, label, LABEL)
SELECT id, note, item_id
FROM batches;
