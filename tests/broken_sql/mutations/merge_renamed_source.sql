MERGE INTO items AS i
USING (SELECT item_id AS sku, note FROM batches) AS pending
ON pending.item_id = i.id
WHEN MATCHED THEN UPDATE SET label = pending.note;
