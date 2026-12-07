-- A flight a deploy created: its environment's page reminds people to schedule it until it gets a schedule or
-- someone dismisses the reminder, and the deploy's recipients are told when it's created.
alter table flights add column remind_to_schedule boolean not null default false;

alter table alerts drop constraint alerts_kind_check;
alter table alerts add constraint alerts_kind_check check (kind in ('failure', 'recovery', 'test', 'update', 'reminder'));
