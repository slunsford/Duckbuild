-- Runs are numbered per project (Run #1, #2, … in each), and their pages live under it. A project counts the runs it
-- has queued, so a number is never used twice, even once its run is deleted. Runs so far are numbered in the order
-- they were queued.
alter table projects add column run_count bigint not null default 0;
alter table runs add column number bigint;

update runs r set number = n.number
from (select id, row_number() over (partition by project_id order by id) as number from runs) n
where n.id = r.id;

update projects p set run_count = coalesce((select max(r.number) from runs r where r.project_id = p.id), 0);

alter table runs
    alter column number set not null,
    add constraint runs_number unique (project_id, number);

-- Each new run takes its project's next number. Counting locks the project's row until the transaction ends, so two
-- runs queued at once never share one.
create function number_run() returns trigger language plpgsql as $$
begin
    update projects set run_count = run_count + 1 where id = new.project_id returning run_count into new.number;
    return new;
end
$$;

create trigger runs_number before insert on runs for each row execute function number_run();

-- Run history in MotherDuck gets the number too: its runs are copied again to fill it in.
update runs set history_copied_to = null where history_copied_to is not null;

-- A pull request's flight report names the run that ran each flight; it names that run's number too.
update runs r set flights_report = jsonb_set(r.flights_report, '{flights}', (
    select jsonb_agg(
        case when f->'run' ? 'check_run'
            then jsonb_set(f, '{run,check_run_number}', coalesce(
                (select to_jsonb(c.number) from runs c where c.id = (f->'run'->>'check_run')::bigint), 'null'::jsonb))
            else f end
        order by i)
    from jsonb_array_elements(r.flights_report->'flights') with ordinality as t(f, i)))
where jsonb_typeof(r.flights_report->'flights') = 'array' and jsonb_array_length(r.flights_report->'flights') > 0;
