-- Uploaded branding images. `pending` rows are uploads waiting for an admin to review and apply them; `active`
-- rows are what the site serves. A favicon upload keeps its derived sizes as their own kinds.
create table brand_images (
    kind         text not null check (kind in ('logo', 'favicon', 'favicon_png', 'favicon_ico', 'touch_icon')),
    state        text not null check (state in ('pending', 'active')),
    content_type text not null,
    data         bytea not null,
    width        integer,
    height       integer,
    filename     text,
    created_at   timestamptz not null default now(),
    primary key (kind, state)
);
