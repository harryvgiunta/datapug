SELECT i.id,
       (SELECT b.note, b.id FROM batches AS b
        WHERE b.item_id = i.id LIMIT 1) AS first_note
FROM items AS i;
