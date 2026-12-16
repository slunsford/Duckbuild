-- An environment can be switched off without deleting it. While it's inactive nothing starts its jobs, its flights'
-- schedules are cleared in MotherDuck (and kept here), and it's left out of the UI except the Environments tab.
-- Each job keeps its own enabled setting, so reactivating brings back what was on before. Production stays active.
alter table environments add column active boolean not null default true;
alter table environments add constraint environments_production_active check (not production or active);
