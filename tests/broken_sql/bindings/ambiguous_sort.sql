SELECT i.id AS inventory_key, b.note
FROM items AS i
JOIN batches AS b ON b.item_id = i.id
ORDER BY id DESC;
