SELECT page.display_title
FROM (
    SELECT label AS display_name, qty FROM items ORDER BY qty DESC LIMIT 3
) AS page;
