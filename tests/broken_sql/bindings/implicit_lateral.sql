SELECT stock.label, allocation.remaining
FROM items AS stock,
     (SELECT stock.quantity - 1 AS remaining) AS allocation;
