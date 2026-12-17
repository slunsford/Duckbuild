# Writing Guides

MotherDuck guides are Markdown documents that agents read to answer an organization's data questions correctly: metric definitions, join and filter conventions, pitfalls. Duckbuild publishes them from the repository with a Publish Guides step, so they're reviewed in pull requests and change with the models they describe. This guide covers what Duckbuild reads from a guide.

## Files

Every `.md` file under the project's guides directory (`guides` unless the project sets another) is a guide, and its path there is its identity: `revenue/nrr.md`. Its folder is its MotherDuck topic (`revenue`, or `revenue/billing` nested; a file at the top has none), so folder names are lowercase kebab-case. Hidden files and folders, symbolic links and a `README.md` at the top of the directory are skipped. A rename is a new guide.

```markdown
---
title: Net Revenue Retention
description: How NRR is calculated and which customers it counts.
access: organization
references:
  - type: catalog
    url: md:analytics_prod
    schema: marts
    table: fct_revenue
---

# Net Revenue Retention

NRR compares this month's recurring revenue from customers with …
```

The front matter is optional:

- `id`: the MotherDuck guide it is, which it updates whoever made it. Use it to take over a guide published before, by a script or by hand.
- `title`: otherwise the first `#` heading, otherwise the file's name.
- `description`: the one-line summary in MotherDuck's index.
- `access`: `organization` (the default for a new guide) or `user`.
- `references`: the objects it's about: `type: catalog` with a `url` (`md:<database>` or a share URL) and optionally a `schema`, a `table`, `view` or `macro`, and a `column`; or a dive, flight or guide by its `uuid`.

A field the front matter leaves out (description, access, references) keeps whatever MotherDuck has. The title and topic always follow the file.

A folder holding both `guide.md` and `guide.metadata.json`, the layout the `motherduck guide` CLI writes, is one guide instead, and the folder's path is its identity. The JSON sets `id`, `title`, `topic`, `description`, `access` and `references` as front matter does, and its `topic` wins over the folder's path.

## Text

- HTML comments are removed before publishing, outside fenced code blocks.
- `[[Guide title]]` names another guide: it's published as the title in bold, and that guide is added to the references, since MotherDuck opens a guide's references but no link in its text. A mention that matches no guide's title, or two, is a problem.
- Name tables as agents should query them, in the database production builds: `analytics_prod.marts.fct_revenue`.

## Publishing

Production's release job publishes guides after it builds, so a guide never describes a model that isn't there yet. Before publishing, every guide is checked, and any problem publishes nothing: front matter that can't be read, an invalid topic or access, a malformed reference or id, a mention that names no guide, or two guides with the same id. Only what differs from MotherDuck is sent, as a new version named for the commit.

A CI job with a Publish Guides step publishes the pull request's guides as private previews titled `PR #42 · Net Revenue Retention`, shared with whoever can read the environment's data, and lists what merging would change. `list_guides` shows what an environment publishes.

A file removed from the repository leaves its guide in MotherDuck until an admin deletes it from the environment's page.
