-- The default accent is now a blue that suits the duck. An instance still on the old default teal never chose a color,
-- so it moves too.
alter table instance alter column accent_color set default '#0b6a94';
update instance set accent_color = '#0b6a94' where accent_color = '#0d7f7a';
