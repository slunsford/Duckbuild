-- The project was renamed Duckbuild. An instance still carrying the old default name takes the new one; a name
-- someone chose is left alone.
update instance set name = 'Duckbuild' where name in ('Duck Wrangler', 'Conducktor');
