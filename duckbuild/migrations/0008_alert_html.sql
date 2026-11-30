-- Alerts carry an HTML version alongside the plain text; both are rendered from the same message.
alter table alerts add column html text;
