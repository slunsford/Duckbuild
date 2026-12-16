-- Whether a project's GitHub repository is public, which the worker asks GitHub without signing in: a private one
-- can't be read without the GitHub App installed on it, so its jobs don't run until it is. Null until it's checked,
-- and when GitHub didn't say. Every repository on github.com over HTTPS is checked once now.
alter table projects
  add column repo_public boolean,
  add column repo_checked_at timestamptz,
  add column repo_check_requested_at timestamptz;

update projects set repo_check_requested_at = now() where repo_url like 'https://github.com/%';
