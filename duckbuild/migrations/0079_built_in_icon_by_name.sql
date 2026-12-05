-- A picked built-in icon is kept by name, not as a copy, so it follows the app's own picture of that duck. A copy of
-- any built-in picture so far becomes its name, and the retired blue duck becomes the default.
alter table instance add column built_in_icon text;
with copies (version, name) as (
    values ('bb2afa6031', null), ('fff7b3f1d2', null), ('a1fbcbbaa5', 'mallard'), ('1941a090c9', 'mallard'),
           ('a0853c40c5', 'white'), ('6c35682f68', 'black'), ('942a5dc82d', 'black')
), picked as (
    update instance set built_in_icon = copies.name, icon_version = null
    from copies where instance.icon_version = copies.version
    returning 1
)
delete from brand_images where kind = 'icon' and exists (select from picked);
