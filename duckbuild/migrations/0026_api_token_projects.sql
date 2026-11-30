-- The projects a token is limited to. A token with none listed reaches every project, as people do; one with any
-- sees and acts on nothing outside them. Deleting a project removes it from every token's list, so a token limited
-- to only that project would then reach none, which is why it's marked rather than left to widen.
create table api_token_projects (
    token_id   bigint not null references api_tokens on delete cascade,
    project_id bigint not null references projects on delete cascade,
    primary key (token_id, project_id)
);

alter table api_tokens add column limited boolean not null default false;
