SELECT i.label, b.note
FROM items AS i JOIN batches AS b USING (item_id);
