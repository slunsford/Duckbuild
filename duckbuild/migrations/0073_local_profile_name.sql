-- The name a local environment's profile goes by. It can be set before a run has read dbt_project.yml; each read
-- then replaces it with the name the file gives.
alter table environments add column profile_name text;

update environments e set profile_name = p.dbt_profile from projects p where p.id = e.project_id and e.kind = 'local';
