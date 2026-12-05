UPDATE items AS i
SET label = b.note
FROM batches AS b
WHERE b.item_id = i.id
RETURNING b.note;
