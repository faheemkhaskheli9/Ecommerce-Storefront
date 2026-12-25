-- One line per table: name and exact row count. Compare the live database with a restored copy:
--   psql "$URL" -X -A -t -f scripts/table_counts.sql
SELECT table_name, (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I.%I', table_schema, table_name), false, true, '')))[1]
FROM information_schema.tables
WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
ORDER BY table_name;
