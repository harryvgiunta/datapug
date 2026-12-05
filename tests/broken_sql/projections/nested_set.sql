SELECT * FROM (
    (SELECT id FROM items INTERSECT SELECT item_id FROM batches)
    UNION SELECT id, qty FROM items
) AS eligible;
