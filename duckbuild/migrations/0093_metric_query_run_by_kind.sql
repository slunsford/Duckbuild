-- Metric queries copied to run history now say whether the token's owner is a person or a service account: copy
-- every one again so the rows already there get it.
update semantic_queries set history_copied_to = null;
