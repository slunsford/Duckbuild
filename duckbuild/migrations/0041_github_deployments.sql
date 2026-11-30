-- Job runs and flight deploys reported to GitHub as deployments, so the repository shows what each environment
-- runs. On by default for the environments that deploy code: dbt and flights.
alter table environments add column github_deployments boolean not null default true;

-- The deployment a run reported, so its finish updates the same one.
alter table runs add column github_deployment_id bigint;
