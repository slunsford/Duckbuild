-- An environment's slug is unique within its project, and its URL is /<project>/<environment>.
alter table environments drop constraint environments_slug_key;
alter table environments add constraint environments_project_slug_key unique (project_id, slug);
