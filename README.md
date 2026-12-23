# Duckbuild

Duckbuild is a self-hosted, open-source replacement for dbt Cloud, built for teams that develop locally with dbt and DuckDB and deploy to MotherDuck. [docs/design.md](docs/design.md) is the full spec.

## What it does

- Runs dbt v2 (the Apache 2.0 open-source build) natively on DuckDB, so deployed jobs behave like local builds
- Orchestrates several projects (one dbt repository each) from one instance, with a project picker in the nav
- Manages environments, each with its own git ref, databases, shares and grants, running as a shared connection: a MotherDuck service account and token that any environment in any project can reuse, across one organization or several
- Runs whole pipelines as jobs: deploy MotherDuck flights from a repo subdirectory, run them, build only the models downstream of what they loaded, and publish guides and dives, in one run from one commit
- Runs CI with data diffs, merge jobs and release-driven deploys as a GitHub App
- Hosts a docs site for each environment, with previews for pull requests
- Publishes MotherDuck guides from a repo subdirectory
- Sends failure and recovery alerts, and invites, through Resend
- Serves a MetricFlow semantic layer with an MCP server
- Takes a custom name, icon, link preview image and accent color

## Stack

Python, Postgres, server-rendered Jinja and htmx with plain CSS, and the dbt v2 binary, shipped as one Docker Compose file.

## Running it

On a host with Docker, at least 4 GB of RAM, a DNS name pointing at it, and ports 80 and 443 open. The services take about 1 GB on their own, and dbt needs the rest: on a smaller host the kernel kills a large build partway through, and its log says so. Copy `.env.example` to `.env` and fill it in, then add the keys, once, and start it:

```sh
docker run --rm ghcr.io/slunsford/duckbuild:stable duckbuild keygen >> .env
docker compose up -d
docker compose exec web duckbuild setup-code    # prints a one-time setup code
```

Caddy serves the app over HTTPS at `DOMAIN` and gets its certificate on its own. Open `https://DOMAIN/setup`, enter the code and register the first admin's passkey. To move to another host name later, point its DNS here, keep the old name's, change `DOMAIN` and restart: everyone gets a link to add a passkey for the new name, and Settings lists anything left to do. The worker installs dbt itself, from the release channel chosen under Settings › Updates, and keeps it current; an environment can pin a version instead. To have people sign in through an OIDC provider such as Entra ID instead, set it up and test it under Settings › Sign-in; if it ever stops working, `docker compose exec web duckbuild use-passkeys` switches back. If no admin has a passkey for the current host name, it prints a one-time link for each admin to add one, good for an hour.

Back up two things: the Postgres volume (`docker compose exec postgres pg_dump -U duckbuild duckbuild`), which holds all config and every sealed token, and the secrets key pair, which is the only way to open them. Keep `DUCKBUILD_SIGN_IN_KEY` with it if people use single sign-on.

An install that set up single sign-on before that key existed adds it on the host with `docker compose run --rm web duckbuild keygen sign-in >> .env`, then `docker compose up -d`. Earlier backups still hold the unencrypted key, so then make a new certificate under Settings › Sign-in, test it, and delete the old one at the provider.

### Setting up a host

On a fresh Ubuntu 26.04 Droplet (4 GB of RAM or more, created with your SSH key):

1. Point a DNS A record for your domain at it, and attach a firewall that allows inbound TCP 22, 80 and 443 only. DigitalOcean's Cloud Firewall (**Networking → Firewalls**) works; `ufw` doesn't, because Docker bypasses it.
2. Paste `deploy/cloud-init.yaml` into the **Startup scripts** box when you create the Droplet. DigitalOcean installs your key for `root`; on first boot the script copies it to a new `deploy` user, installs Docker and creates `~/duckbuild`. It takes a minute or two; `/var/log/cloud-init-output.log` shows progress. Without the box, run the same steps by hand as root: `adduser --disabled-password --gecos "" deploy`, copy `~/.ssh/authorized_keys` to `/home/deploy/.ssh/` and `chown` it, then `curl -fsSL https://get.docker.com | sh` and `usermod -aG docker deploy`.
3. As `deploy`, in `~/duckbuild`, take the files the host needs from the latest release's image:

   ```sh
   cd ~/duckbuild && docker run --rm ghcr.io/slunsford/duckbuild:stable tar -C /app/deploy -c . | tar -x
   ```

4. `cp .env.example .env` and set `DOMAIN` and `POSTGRES_PASSWORD`. To start on other images, such as your fork's, set `DUCKBUILD_IMAGE` too (all lowercase), and take the files from that image instead. If it's private, run `docker login ghcr.io` first, with a token that can read packages.
5. Run `docker run --rm ghcr.io/slunsford/duckbuild:stable duckbuild keygen >> .env` once, which adds the keys, and keep a copy of them off the host. It's `docker run`, not `docker compose run`, because Compose won't start anything until the keys are set. Run `docker compose up -d`.

### Updates

`.github/workflows/publish.yml` builds the image and publishes it to `ghcr.io/<owner>/<repo>` (lowercased): as `:main` on every push to `main`, and as `:stable` and its version when a release is published. Until the repository has a release, every push to `main` is `:stable` too.

The `updater` service checks for a newer image every five minutes, in the repository the running image was published to: each image records it, so a fork's images follow the fork. Under **Settings › Updates**, choose the track (releases, or every push to `main`; at first, the one the services were started on), whether it sends an alert or installs updates on its own, when it may, and which admins get the alerts (at first, whoever set up the instance). To follow another repository, set `DUCKBUILD_IMAGE` in `.env` and run `docker compose up -d`, so only someone with the host can change what it runs. The updater keeps `DUCKBUILD_IMAGE` in `.env` in step, so a `docker compose up -d` by hand starts the same image. It never installs an image that doesn't know all the database's migrations, such as a release behind the `main` build that migrated it; that waits for a newer one. Before installing, it waits for running runs to finish (new ones wait in the queue) and backs up Postgres to `backups/` beside `.env`, keeping the last five. It replaces `compose.yaml` and `Caddyfile` with the new version's, so put changes of your own in `compose.override.yaml`. If the new version's web app isn't healthy within five minutes, it goes back to the old one, unless a migration already ran; then it stops and sends an alert, and going back means restoring that backup.

The updater is the only service with the Docker socket, which amounts to root on the host. If the image is private, set `DUCKBUILD_REGISTRY_USER` and `DUCKBUILD_REGISTRY_TOKEN` in `.env` so it can pull. To update by hand instead, run `docker compose pull` and `docker compose up -d`. That doesn't back up Postgres, so do that yourself first.

## Connecting GitHub

CI runs as a GitHub App. In **Settings → GitHub**, make a webhook secret, then [create the app](https://github.com/settings/apps/new) with the page's webhook URL, that secret, these repository permissions (Checks: read and write, Contents: read-only, Deployments: read and write, Metadata: read-only, which is already set, Pull requests: read and write), and the Pull request, Push and Release events. Install it on each project's repository, then enter the app ID and its private key on the same page. Mark a job *Run on pull requests* in the environment whose build it should check. It builds each pull request into a database of its own and defers to that environment, so only what changed is built. Mark a job *Run on merges and releases* to run it after a merge to the environment's branch, a pushed tag, or a published release. Runs that ship code, and flight deploys, show on the repository as deployments to each environment; an environment's form can turn that off.

## Building what flights loaded

A job can run flights and then build from them, with a *Run Flights* step before its dbt steps. A scheduled job whose environment reads raw data that flights write can tick *Build only sources that landed*, which is on once it runs flights itself. Each scheduled run then builds only the dbt sources that read the tables the flights loaded rows into since the job's last successful run, and what's downstream of them, plus every source that doesn't come from flights unless *Always build sources that don't come from flights* is unticked. To know which tables those are, a flight prints MotherDuck's `@flight-run` progress lines with `effect=table:…` and `rows=…`. Without them it builds everything the job builds. Each run's page lists the flights that landed for it, the sources it built and the tables that got no rows.

[Writing flights](duckbuild/flights_guide.md) explains what Duckbuild reads from a flight. Agents get the same guide from `get_flights_guide`.

## Serving metrics

The semantic layer needs a MotherDuck Business or Enterprise plan, since every query runs with a read-scaling token, which only those plans can make. On a project's **Edit** page, choose the environment its semantic layer serves (usually production) and the connection queries run as. The environment's own connection reads its database directly. Another reads through a share Duckbuild keeps, which the project's reconcile plan creates and grants. That share can also hold only the tables and columns the semantic models read. Queries always run with a short-lived, read-only token the worker mints. Agents and apps then list metrics and run metric queries with a token that can query metrics, which viewers can make too.

An install from before the semantic layer needs its key pair. On the host, run `docker compose run --rm web duckbuild keygen semantic >> .env`, which adds only that pair and leaves the secrets keys alone, then `docker compose up -d`.

The semantic service runs MetricFlow on Python 3.14 in its own virtualenv (`semantic/`). Its tests run there: `cd semantic && uv run pytest`.

## Connecting an agent

Agents and apps use Duckbuild through its MCP server at `/mcp` or the same tools as a JSON API under `/api/v1`. Make a token on your **Account** page: name it, choose what it can do (read, operate, or for admins, admin; your role caps it) and when it expires. It's shown once, with the command that adds Duckbuild to Claude Code:

```sh
claude mcp add --transport http duckbuild https://<your host>/mcp --header "Authorization: Bearer <token>"
```

The JSON API names resources by path: `GET /api/v1/projects`, `GET /api/v1/projects/<project>/runs?status=failed`, `POST /api/v1/jobs/<id>/runs` and so on, with the token in an `Authorization: Bearer` header. `GET /api/v1` lists the routes a token may call, and the **API Reference** page in the app documents each one.

An agent working in a project's repository starts with `get_development_guide`: how the repository fits Duckbuild, the project's own settings, and any that need fixing, each with the call an admin would make. [Writing guides](duckbuild/guides_guide.md) and [writing dives](duckbuild/dives_guide.md) are also served as `get_guides_guide` and `get_dives_guide`.

## Development

Needs [uv](https://docs.astral.sh/uv/) and Postgres 18 (`brew install postgresql@18` on macOS; tests start their own throwaway server).

```sh
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run ty check
```

To run the app locally:

```sh
bin/dev               # web, worker, scheduler and semantic layer; or name some, e.g. bin/dev web
```

On first use it starts Postgres 18 with Homebrew, creates the `duckbuild` database and writes a `.env` with a new key pair. Open http://localhost:8000/setup and enter the code printed in the output; use `localhost`, not `127.0.0.1`, because passkeys are tied to the host name. The worker downloads dbt for your machine into `.dev/dbt` the first time a run needs it. All three restart when the code changes, so they never run older code than the database's schema. Ctrl-C stops everything.

To reach it from your other devices over Tailscale, run `bin/dev --tailscale`. It uses `tailscale serve` to publish the app to your tailnet only, over HTTPS (which passkeys need anywhere but `localhost`), at `https://<machine>.<tailnet>.ts.net:8000`: the same port, on the tailnet address. The app itself still listens on `localhost` only. While it runs, use only that address, from every device; a passkey made there won't work at `localhost`, nor one made at `localhost` there. Set `DUCKBUILD_DEV_TAILSCALE_PORT` to use another port. Ctrl-C removes the mapping again. Your tailnet needs MagicDNS and HTTPS certificates turned on.

## License

Apache License 2.0; see [LICENSE](LICENSE). [NOTICE](NOTICE) credits the third-party material Duckbuild includes.
