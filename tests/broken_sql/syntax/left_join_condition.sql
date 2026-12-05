SELECT b.note FROM batches AS b
LEFT JOIN items AS i ON b.item_id =
WHERE b.note IS NOT NULL;
