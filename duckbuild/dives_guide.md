# Writing Dives

Dives are MotherDuck's React data apps: one `.tsx` file whose default export is the dive's component, reading live data with `useSQLQuery`. Duckbuild publishes them from the repository with a Publish Dives step, instead of `motherduck dive push`, so a dive is reviewed in a pull request and changes with the models it reads. This guide covers what Duckbuild reads from a dive. MotherDuck's own guide covers writing the component.

## Files

A dive is a folder under the project's dives directory (`dives` unless the project sets another) holding both `index.tsx` and `dive.metadata.json`, the layout `motherduck dive init` writes. Its path there is its identity: `sales/pipeline`. A dive's folder isn't searched for more dives, a folder holding only one of the two files is a problem, and hidden files and folders and symbolic links are skipped. A rename is a new dive.

```text
dives/
  sales/
    pipeline/
      index.tsx
      dive.metadata.json
```

`dive.metadata.json` sets:

- `id`: the MotherDuck dive it is, which it updates whoever made it. Use it to take over a dive pushed with the CLI.
- `title`: otherwise the folder's name.
- `description`.
- `status`: `draft`, `ready`, `endorsed` or `archived`. Endorsing needs an organization admin.
- `access`: `organization` (the default for a new dive) or `owner`.

A field it leaves out (description, status, access) keeps whatever MotherDuck has. The title and source always follow the repository. Nothing is written back: a new dive's id is kept in Duckbuild.

## Required Databases

`index.tsx` must export the databases it reads, exactly as `dive push` reads them:

```tsx
export const REQUIRED_DATABASES = [
  { type: "share", path: "md:_share/analytics_prod/0b9c…", alias: "analytics" },
];
```

It must be an `export const` set to an array literal of object literals whose `type` (`database` or `share`), `path` and `alias` are plain quoted strings: no template literal, variable, spread or `as const`. A database path is `md:<database>`, a share's `md:_share/<name>/<id>`, and aliases are unique. Paths are published as written in every environment.

Read the data through a share, since only the account that owns a database can query it. A dive that reads a `database` is noted, and an admin can share it from the Dives tab, which then gives the `REQUIRED_DATABASES` line to commit.

## Queries

Name every table in full, under a declared alias: `"analytics"."marts"."fct_orders"`. A table named in full under an alias the dive doesn't declare is a problem. Statements written out in the `useSQLQuery` call, or in a `const` holding a string or template literal, are checked; a template's `${…}` stands for a value.

## Publishing

Production's release job publishes dives last, once the models they read are built. Any problem in any dive publishes nothing. Only what differs from MotherDuck is sent, as a new version named for the commit.

A CI job with a Publish Dives step publishes the pull request's dives as private previews titled after the pull request, shared with whoever can read the environment's data, and lists what merging would change. A preview reads what its `REQUIRED_DATABASES` names, not the pull request's build. `list_dives` shows what an environment publishes.

A folder removed from the repository leaves its dive in MotherDuck until an admin deletes it from the environment's page.
