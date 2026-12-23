-- The meta keys a project's docs show on its models, sources, metrics and their columns, separated by commas.
alter table projects add column docs_meta_keys text not null default '';
