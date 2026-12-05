UPDATE items
SET qty = qty + 1, QTY = id
WHERE label = 'backorder';
