-- The web app's sign-in keys are encrypted with DUCKBUILD_SIGN_IN_KEY, which only it holds. A key from before that
-- stays as it was until the web app starts with one set.
alter table oidc_keys
    alter column private_key_pem drop not null,
    add column private_key_sealed bytea,
    add constraint oidc_keys_private_key check (num_nonnulls(private_key_pem, private_key_sealed) = 1);
