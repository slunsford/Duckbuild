-- A local environment no longer names a dbt version: developers install the one production uses.
update environments set dbt_version = null where kind = 'local';
