-- A person's MotherDuck token can be for some projects only, such as those in one MotherDuck organization.
alter table motherduck_tokens add column limited boolean not null default false;
create table motherduck_token_projects (
    token_id   bigint not null references motherduck_tokens on delete cascade,
    project_id bigint not null references projects on delete cascade,
    primary key (token_id, project_id)
);
-- The local environment whose databases it creates, since two can build into databases of the same name. Null when it
-- only signs in.
alter table motherduck_token_requests add column environment_id bigint references environments on delete cascade;
