SELECT id, row_number() OVER (ORDER BY) AS place
FROM items;
