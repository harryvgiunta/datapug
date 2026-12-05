WITH inventory(sku, on_hand) AS (
    SELECT id, qty FROM items
)
SELECT inventory.on_stock
FROM inventory
WHERE sku > 0;
