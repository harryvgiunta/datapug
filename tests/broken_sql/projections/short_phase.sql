WITH phases(name, step) AS (
    VALUES ('open', 1), ('held'), ('done', 3)
)
SELECT name FROM phases ORDER BY step;
