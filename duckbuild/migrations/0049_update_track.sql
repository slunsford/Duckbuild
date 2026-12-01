-- The track the updater follows, set on Settings › Updates: :stable (releases, or main until the first one) or
-- :main, in the repository the running image was published from. Null until the updater first reports, when it
-- takes it from the image the services were started on.
alter table instance
    add column update_track text check (update_track in ('stable', 'main')),
    -- What the updater checks: <repository>:<track>.
    add column update_target text,
    -- The available image is a build of main published as :stable, because the repository has no release yet.
    add column update_stable_is_main boolean not null default false,
    -- Why the available image can't be installed: the database has migrations it doesn't know.
    add column update_blocked text;

-- The reference the services ran before, to put back on a rollback.
alter table updates add column from_image text;
