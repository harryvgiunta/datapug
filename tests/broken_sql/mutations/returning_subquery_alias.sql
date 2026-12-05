DELETE FROM items AS i
WHERE EXISTS (
    SELECT 1 FROM batches AS b WHERE b.item_id = i.id
)
RETURNING b.note;
