-- Which identity provider the settings form shows: a known one builds the issuer URL from a tenant ID or domain,
-- and Entra ID gets Microsoft's own sign-in button. 'other' is any provider, given by its issuer URL.
alter table instance
    add column oidc_provider text not null default 'other'
        check (oidc_provider in ('entra', 'okta', 'auth0', 'keycloak', 'other'));

update instance set oidc_provider = 'entra' where oidc_issuer like 'https://login.microsoftonline.com/%/v2.0';

-- When someone last signed in at the provider. Under single sign-on a passkey works only for a while after that,
-- so someone removed at the provider loses access here too.
alter table users add column oidc_signed_in_at timestamptz;

-- Where a photo came from. One the person uploaded always stays; one from the provider is refreshed each time they
-- sign in there, and fills in only while they have no upload of their own.
alter table user_photos
    add column source text not null default 'upload' check (source in ('upload', 'provider'));
