-- A CI job's Check Flights step says what deploying a pull request's flights would change, in place of the flights
-- check each environment that deploys flights used to queue by itself. A preview of an environment's deploy is still a
-- flights_check run of its own.
alter table run_steps
    drop constraint run_steps_kind_check,
    add constraint run_steps_kind_check
        check (kind in ('dbt', 'check_flights', 'deploy_flights', 'run_flights', 'publish_guides', 'publish_dives'));

-- What deploying a pull request's flights would change, kept apart from what its Run Flights step ran.
alter table runs add column deploy_report jsonb;

delete from runs where kind = 'flights_check' and pr_number is not null;

-- A CI job in a project that deploys flights on a merge or release checks them first, as the old checks did.
update jobs j set steps = jsonb_build_array(jsonb_build_object('kind', 'check_flights')) || j.steps
where j.on_pull_request
  and not j.steps @> jsonb_build_array(jsonb_build_object('kind', 'check_flights'))
  and exists (
    select 1 from jobs d join environments de on de.id = d.environment_id
    join environments je on je.id = j.environment_id
    where de.project_id = je.project_id and d.enabled and d.on_merges_and_releases
      and d.steps @> jsonb_build_array(jsonb_build_object('kind', 'deploy_flights'))
  );
