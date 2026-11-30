-- A person's profile photo, re-encoded as a small square. The users row keeps a version (a hash of the photo)
-- so pages can link to it with a cache-busting URL without loading it.
create table user_photos (
    user_id      bigint primary key references users on delete cascade,
    content_type text not null,
    data         bytea not null,
    updated_at   timestamptz not null default now()
);
alter table users add column photo_version text;
