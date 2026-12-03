-- A flight that's no longer in the repository can be deleted from MotherDuck here. The worker does it, since only it
-- holds the token; if MotherDuck refuses, the request is cleared and delete_error says why.
alter table flights
    add column delete_requested_by bigint references users on delete set null,
    add column delete_error text;
