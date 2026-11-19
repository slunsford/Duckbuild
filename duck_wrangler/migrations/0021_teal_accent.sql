-- The default accent is now teal. An instance still on the old default blue never chose a color, so it moves too.
alter table instance alter column accent_color set default '#0d7f7a';
update instance set accent_color = '#0d7f7a' where accent_color = '#3b6fd8';
