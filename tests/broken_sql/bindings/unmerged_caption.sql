SELECT caption AS display_text
FROM (SELECT id, label AS caption FROM items) AS stock
JOIN (SELECT id, note AS caption FROM batches) AS run USING (id);
