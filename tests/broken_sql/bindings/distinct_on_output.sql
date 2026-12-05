SELECT DISTINCT ON (id + 0) i.qty AS id
FROM items AS i JOIN batches AS b ON b.item_id = i.id;
