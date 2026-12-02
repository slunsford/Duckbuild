-- A project's production environment: at most one, and a dbt environment. Its docs are the site Docs opens and its
-- title is the project's alone ("Atlas Docs"); it's listed first and is the default where an environment is chosen.
alter table environments add column production boolean not null default false;
alter table environments add constraint environments_production_dbt check (not production or kind = 'dbt');
create unique index environments_one_production on environments (project_id) where production;

-- A project's production is the one dbt environment marked for viewers, or failing that the one whose slug says so.
-- Otherwise it's left for an admin to choose.
update environments e set production = true
where e.id = (
    select coalesce(
        (select min(v.id) from environments v
         where v.project_id = e.project_id and v.kind = 'dbt' and v.for_viewers
         having count(*) = 1),
        (select min(s.id) from environments s
         where s.project_id = e.project_id and s.kind = 'dbt' and s.slug in ('prod', 'production')
         having count(*) = 1)
    )
);
