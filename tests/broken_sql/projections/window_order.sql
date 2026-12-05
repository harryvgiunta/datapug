SELECT row_number() OVER (ORDER BY id) AS seq, qty
FROM items
ORDER BY ((4));
