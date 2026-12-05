SELECT t.name
FROM (VALUES ('ready', 10), ('sent', 20), ('retry', 30, 99)) AS t(name, priority)
ORDER BY t.priority;
