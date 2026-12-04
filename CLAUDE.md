# Duckbuild

A self-hosted, open-source replacement for dbt Cloud on MotherDuck. The spec and source of truth is [docs/design.md](docs/design.md). When a decision changes, update it in the same piece of work, and move a settled open question out of its list.

The spec records what is to be built. Keep it free of any one deployment's details (company names, database names, service accounts, contracts, timelines); examples use generic names like `analytics_prod`.

## Decisions that hold

- **MotherDuck and DuckDB only.** Use DuckDB SQL everywhere. Never use MotherDuck's Postgres endpoint, dbt v1 or another warehouse.
- **dbt v2, open-source build only.** Drive the binary through its CLI and artifacts. Nothing may depend on `dbt login`, hosted State or other proprietary features.
- **Config lives in Postgres, set in the UI.** There is no `duckbuild.yml`. A repo provides code (dbt project, `flights/`, `guides/`, curated docs pages), never instance config.
- **Python** for the service, MetricFlow and the DuckDB client. The semantic service (`semantic/`) is its own package on Python 3.14, since MetricFlow doesn't support 3.15 yet. **Jinja + htmx** for server-rendered pages, with no front-end build step.
- **Plain CSS:** no Tailwind or utility classes. Use semantic class names, nested CSS, and one main stylesheet that imports a stylesheet per area. Branding (name, icon, accent color) goes through CSS custom properties.
- **Title case for labels:** headings, buttons, field labels, column headers, select options, badges, and menu and action links ("Add a Schedule", with dbt always lowercase). Radio and checkbox labels, hints, messages, descriptions and links inside a sentence are in sentence case.
- **Deployment:** one Docker Compose file on a long-running host, not a serverless platform.
- **Sign-in:** passkeys, with first-install admin setup gated by a one-time code from the container log, or OIDC single sign-on.
- **Secrets:** tokens are encrypted in Postgres, decrypted only in the worker, and passed to dbt as environment variables. They never appear in a profile file, a log or the browser. The one exception: the semantic service opens the short-lived, read-only tokens the worker mints and seals to the semantic key pair.
- **Reconcile never drops** a database or share without a person confirming it.
