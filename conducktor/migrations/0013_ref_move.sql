-- A job that runs when the git ref its environment follows moves: a merge or push to its branch, a pushed tag,
-- or a published release or prerelease.
alter table jobs add column on_ref_move boolean not null default false;
