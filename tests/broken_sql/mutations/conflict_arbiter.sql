INSERT INTO items (id, label)
SELECT item_id, note FROM batches
ON CONFLICT (record_id) DO NOTHING;
