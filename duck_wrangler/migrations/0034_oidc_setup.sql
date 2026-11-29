-- First-install setup can make the first admin through single sign-on, with no passkey.
alter table oidc_logins drop constraint oidc_logins_purpose_check;
alter table oidc_logins add constraint oidc_logins_purpose_check check (purpose in ('login', 'test', 'setup'));
