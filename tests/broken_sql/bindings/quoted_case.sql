SELECT pick."Lot name" FROM (
    SELECT note AS "Lot Name" FROM batches
) AS pick;
