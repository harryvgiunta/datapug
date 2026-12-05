SELECT label AS title, qty AS units FROM items
UNION ALL
SELECT note, 0 FROM batches
ORDER BY 3 DESC;
