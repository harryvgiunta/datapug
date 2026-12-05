INSERT INTO batches (id, note)
VALUES (17, 'restock')
ON CONFLICT (id) DO UPDATE
SET note = upper(excluded.memo);
