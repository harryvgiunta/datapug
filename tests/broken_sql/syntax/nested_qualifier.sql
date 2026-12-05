SELECT label FROM items
WHERE id = (SELECT MAX(i.) FROM items AS i);
