SELECT ((SELECT id, label FROM items
         INTERSECT
         SELECT item_id, note FROM batches)) AS has_match;
