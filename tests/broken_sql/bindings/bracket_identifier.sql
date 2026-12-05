SELECT b.[notes] AS memo
FROM batches AS b
WHERE b.item_id IS NOT NULL;
