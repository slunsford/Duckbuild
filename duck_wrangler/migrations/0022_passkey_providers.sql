-- A passkey keeps the AAGUID its authenticator reported, which names what made it (Apple Passwords, 1Password,
-- a YubiKey 5). Passkeys added before this have none; their label stays as it was.
alter table passkeys add column aaguid uuid;
