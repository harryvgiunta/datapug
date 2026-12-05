SELECT (SELECT id, qty + 1 FROM items LIMIT 1) AS first_item;
