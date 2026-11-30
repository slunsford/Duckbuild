-- Projects: one instance orchestrates several dbt repositories. Each environment belongs to one project.
create table projects (
    id              bigint generated always as identity primary key,
    slug            text not null unique check (slug ~ '^[a-z][a-z0-9_-]{0,39}$'),
    name            text not null,
    repo_url        text not null,
    -- Path of the dbt project inside the repository.
    dbt_project_dir text not null default '.',
    created_at      timestamptz not null default now()
);

-- Connections: a MotherDuck service account and its token, reused by any number of environments in any project.
-- Several can belong to one MotherDuck organization, and different ones to different organizations.
create table connections (
    id              bigint generated always as identity primary key,
    name            text not null unique,
    -- Which MotherDuck organization the account is in. A label for telling connections apart; MotherDuck decides
    -- the real one from the token.
    organization    text,
    service_account text not null,
    token_secret_id bigint references secrets on delete set null,
    created_at      timestamptz not null default now(),
    updated_at      timestamptz not null default now()
);

-- An installation that had a repository becomes one project, and every environment's service account and token
-- becomes a connection of its own.
insert into projects (slug, name, repo_url, dbt_project_dir)
select 'default', 'Default', coalesce(repo_url, ''), dbt_project_dir
from instance
where repo_url is not null or exists (select 1 from environments);

alter table environments
    add column project_id bigint references projects,
    add column connection_id bigint references connections,
    add column connection_name text;

update environments e
set connection_name = e.service_account || case when n.n > 1 then ' ' || n.n else '' end
from (select id, row_number() over (partition by service_account order by id) as n from environments) n
where n.id = e.id;

insert into connections (name, service_account, token_secret_id)
select connection_name, service_account, token_secret_id from environments order by id;

update environments e set connection_id = c.id from connections c where c.name = e.connection_name;
update environments set project_id = (select id from projects order by id limit 1);

alter table environments
    alter column project_id set not null,
    alter column connection_id set not null,
    drop column connection_name,
    drop column service_account,
    drop column token_secret_id;
create index environments_project on environments (project_id);
create index environments_connection on environments (connection_id);

alter table instance drop column repo_url, drop column dbt_project_dir;

-- Pull request numbers repeat across repositories, so a pull request is identified within its project.
alter table runs drop constraint runs_pr_number_fkey;
alter table pull_request_databases drop constraint pull_request_databases_pr_number_fkey;

alter table pull_requests add column project_id bigint references projects on delete cascade;
update pull_requests set project_id = (select id from projects order by id limit 1);
alter table pull_requests
    alter column project_id set not null,
    drop constraint pull_requests_pkey,
    add primary key (project_id, number);

alter table runs add column project_id bigint references projects on delete cascade;
update runs r set project_id = e.project_id from environments e where e.id = r.environment_id;
alter table runs
    alter column project_id set not null,
    add foreign key (project_id, pr_number) references pull_requests (project_id, number)
        on delete set null (pr_number);
drop index runs_pull_request;
create index runs_pull_request on runs (project_id, pr_number) where pr_number is not null;

alter table pull_request_databases add column project_id bigint references projects on delete cascade;
update pull_request_databases d set project_id = e.project_id from environments e where e.id = d.environment_id;
alter table pull_request_databases
    alter column project_id set not null,
    drop constraint pull_request_databases_pkey,
    add primary key (project_id, pr_number, environment_id, name),
    add foreign key (project_id, pr_number) references pull_requests (project_id, number) on delete cascade;
