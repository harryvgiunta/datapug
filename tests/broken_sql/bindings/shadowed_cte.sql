WITH tally AS (SELECT qty AS amount FROM items)
SELECT (WITH tally AS (SELECT note AS memo FROM batches)
        SELECT tally.method FROM tally)
FROM tally;
