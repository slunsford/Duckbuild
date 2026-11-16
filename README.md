# Conducktor

Conducktor is a self-hosted, open-source replacement for dbt Cloud, built for teams that develop locally with dbt and DuckDB and deploy to MotherDuck.

It's in design. There's no code yet; [docs/design.md](docs/design.md) is the plan.

## What it does

- Runs dbt v2 (the Apache 2.0 open-source build) natively on DuckDB, so deployed jobs behave like local builds
- Manages environments, each with its own MotherDuck service account, git ref, databases, shares and grants
- Deploys, schedules and monitors MotherDuck flights from a repo subdirectory, and starts dbt builds for only the models downstream of the flights that just landed
- Runs CI with data diffs, merge jobs and release-driven deploys as a GitHub App
- Hosts a docs site for each environment, with previews for pull requests
- Publishes MotherDuck guides from a repo subdirectory
- Sends failure and recovery alerts through Resend
- Serves a MetricFlow semantic layer with an MCP server
- Takes a custom name, logo and accent color

## Stack

Python, Postgres, server-rendered Jinja and htmx with plain CSS, and the dbt v2 binary, shipped as one Docker Compose file.

## License

Not chosen yet; see the open questions in the design doc.
