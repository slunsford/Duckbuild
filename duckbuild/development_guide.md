# Developing a Project

Duckbuild runs a dbt project on MotherDuck: it deploys and runs the project's flights, builds its models, publishes its guides and dives, and serves its docs. This guide covers how a repository and its work fit Duckbuild. `get_development_guide` returns it with the project's own settings and anything in them that needs fixing.

## Settings and Code

The repository holds code only: the dbt project, flights, guides, dives and docs pages. Everything else is set in Duckbuild, by an admin in the UI or with the admin tools: environments, their databases and connections, jobs and their steps, schedules, local development targets and secrets. There's no Duckbuild config file in the repository, so don't add one, and don't put database names or tokens in code.

## The Repository

```text
dbt_project.yml        the dbt project, at the root or in the project's dbt directory
models/ …
flights/               MotherDuck flights: get_flights_guide
guides/                MotherDuck guides: get_guides_guide
dives/                 MotherDuck dives: get_dives_guide
pages/                 hand-written docs pages: get_pages_guide
```

The four directories are paths from the repository's root, set per project, and every environment deploys from the same ones. `get_development_guide` gives this project's paths.

## Environments

An environment is one MotherDuck account following one git ref, usually production following releases and staging following the default branch. Each has up to two databases of its own:

- **Raw database:** where its flights write. dbt reads it under the environment's source name.
- **Target database:** where dbt builds.

An environment with no raw database reads another environment's raw data, attached under that one's source name. One with no target database only ingests.

## Sources

Every source that reads raw data names its database by the source name, never by a real database name:

```yaml
sources:
  - name: shop
    database: ingest # the source name, not ingest_prod or ingest_dev
    schema: main
    tables:
      - name: orders
```

Each place dbt runs attaches its raw database under that name: production's raw database in production, a clone in a pull request, a developer's own on their machine. The same source then reads the right data everywhere, so every environment in a project needs the same source name. A model reads raw data only through `{{ source() }}`, never by a three-part name or an `md:` path, or a pull request can't swap in its clone and the build can't tell which sources a flight loaded.

Other source databases an environment reads, such as a share from another account or the project's run history (`duckbuild`), are attached under their own aliases, which `get_environment` lists. Sources use those aliases the same way.

## On Your Machine

`get_local_profile` gives the project's `profiles.yml`, and the steps to set it up: where it goes, the `MOTHERDUCK_TOKEN` it reads, the database to create for the MotherDuck target, and the dbt version to install. Its targets attach the same source databases under the same names, so models run unchanged. Build into your own target, never into an environment's target database:

```sh
dbt build --select orders+
```

A flight under development writes to your own database: set its database config key (usually `TARGET_DATABASE`) to it when you run it by hand.

## Job Steps

A job is a list of steps that all work from one checkout of one commit: dbt commands, typed as they would be after `dbt`, and `check flights`, `deploy flights`, `run flights`, `publish guides` and `publish dives`. Duckbuild sets the project directory, profile, target, log and target paths, and `--state` and `--defer`, so a step never sets them. A project with `packages.yml` or `dependencies.yml` gets `dbt deps` first on its own.

## Pull Requests

A CI job belongs to the environment pull requests merge into, usually staging, and runs on each push to a pull request from the repository (never a fork). It usually has these steps:

1. **check flights:** what deploying the pull request's flights would change, such as a manifest's database moving or a secret the account lacks. It deploys nothing.
2. **run flights --changed:** runs each flight the pull request changes against a zero-copy clone of the raw database, `<raw database>_pr_<number>`, with `DUCKBUILD_PULL_REQUEST` set to its number. The build then reads the clone under the source name. It needs the environment's database config key.
3. **build --select state:modified+:** builds what changed, and what's downstream of the tables the flights loaded, into the pull request's own database (`<target database>_pr_<number>`) or schema (`ci_pr_<number>`). Everything else is read from the environment's last successful build.

The run then compares each model it built with the environment's own build. The check run and the pull request's comment give the results and a docs preview, and `publish guides` and `publish dives` steps add previews of the pull request's guides and dives. Read them with `get_ci_report`, and the row-level comparison with `get_data_diff`. `rerun_run` runs the latest commit again without a push. Closing the pull request drops everything its runs made.

## Merge and Release

A merge job, in an environment that follows a branch, or a release job, in one that follows releases or tags, ships the whole pipeline from that commit: `deploy flights`, `run flights --changed`, `build --select state:modified+`, and in production `publish guides` and `publish dives`. A flight's change and the models that expect it arrive together, and guides and dives never describe a model that isn't built yet. Guides and dives are published from production only.

## Scheduled Runs

A scheduled job usually runs the environment's flights and then builds. With *build only what landed*, each scheduled run builds only the sources flights loaded rows into since the last successful run, and what's downstream. That depends on each flight saying what it loaded: see `get_flights_guide`.

## When a Run Fails

`list_runs` and `get_run` find it, `get_run_results` gives each failure with its SQL and file, and `get_run_log` the log. A run that ends *Blocked* couldn't reach something it reads, and its page says what an operator can apply to fix it.
