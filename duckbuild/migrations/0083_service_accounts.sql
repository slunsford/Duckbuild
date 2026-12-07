-- Service accounts: accounts for apps and automation that an admin makes. They never sign in, and act only through
-- their API tokens, capped by their role as a person's are. They're users, so what they do (a run started, a plan
-- applied, an entry in the audit log) is credited to them by name, as a person's is. They have no email address.
alter table users
    add column kind text not null default 'person' check (kind in ('person', 'service')),
    alter column email drop not null,
    add constraint users_email_by_kind check ((kind = 'person') = (email is not null));
create unique index users_service_account_name on users (lower(display_name)) where kind = 'service';

-- A connection's MotherDuck account is its username, so "service account" means only the accounts above.
alter table connections rename column service_account to username;
