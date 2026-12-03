-- The logo gives way to an OG image, for link previews, and the favicon is now the icon. Only an icon's source is
-- kept; the sizes each platform asks for are made from it as they're served.
alter table brand_images drop constraint brand_images_kind_check;
delete from brand_images where kind not in ('favicon');
update brand_images set kind = 'icon';
alter table brand_images add constraint brand_images_kind_check check (kind in ('icon', 'og_image'));

-- Each live image's version, for its URL. Null when there isn't one.
alter table instance add column icon_version text, add column og_image_version text;
update instance set icon_version = substring(favicon_url from '^/brand/.*v=(.+)$');
alter table instance drop column logo_url, drop column favicon_url;
