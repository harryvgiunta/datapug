WITH totals AS (
    SELECT qty, COUNT(*) AS n FROM items GROUP BY (3)
)
SELECT n FROM totals;
