-- Named for what a person sees: a job that runs on merges and releases, not on a git ref moving.
alter table jobs rename column on_ref_move to on_merges_and_releases;
