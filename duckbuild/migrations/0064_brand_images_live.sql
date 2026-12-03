-- A branding image is live as soon as it's uploaded, like a profile photo, so there are no uploads waiting for review.
delete from brand_images where state = 'pending';
alter table brand_images drop column state;
alter table brand_images drop column filename;
alter table brand_images add primary key (kind);
