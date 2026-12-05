SELECT i.label
FROM items AS i
WHERE EXISTS (
    SELECT 1 FROM batches AS shipment
    WHERE shipment.item_id = i.item_id
);
