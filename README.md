# Duck Wrangler

Duck Wrangler is a self-hosted, open-source replacement for dbt Cloud, built for teams that develop locally with dbt and DuckDB and deploy to MotherDuck.

It's early. [docs/design.md](docs/design.md) is the plan; so far the web app has first-install setup, passkey sign-in, invites and roles, branding, environments with sealed tokens, and an audit log.

## What it does

- Runs dbt v2 (the Apache 2.0 open-source build) natively on DuckDB, so deployed jobs behave like local builds
- Orchestrates several projects (one dbt repository each) from one instance, with a project picker in the nav
- Manages environments, each with its own git ref, databases, shares and grants, running as a shared connection: a MotherDuck service account and token that any environment in any project can reuse, across one organization or several
- Deploys, schedules and monitors MotherDuck flights from a repo subdirectory, and starts dbt builds for only the models downstream of the flights that just landed
- Runs CI with data diffs, merge jobs and release-driven deploys as a GitHub App
- Hosts a docs site for each environment, with previews for pull requests
- Publishes MotherDuck guides from a repo subdirectory
- Sends failure and recovery alerts through Resend
- Serves a MetricFlow semantic layer with an MCP server
- Takes a custom name, logo and accent color

## Stack

Python, Postgres, server-rendered Jinja and htmx with plain CSS, and the dbt v2 binary, shipped as one Docker Compose file.

## Running it

On a host with Docker, a DNS name pointing at it, and ports 80 and 443 open. Copy `.env.example` to `.env` and fill it in, then:

```sh
docker compose run --rm web duck-wrangler keygen   # paste all four keys into .env
bin/install-dbt 2.0.11                          # a dbt v2 binary, into ./dbt
docker compose up -d
docker compose logs web                         # shows the one-time setup code
```

Caddy serves the app over HTTPS at `DOMAIN` and gets its certificate on its own. Open `DUCK_WRANGLER_BASE_URL/setup`, enter the code and register the first admin's passkey. `DUCK_WRANGLER_BASE_URL` can't change afterward without losing every passkey, so choose the final host name first. Add more dbt versions with `bin/install-dbt <version>`. To have people sign in through an OIDC provider such as Entra ID instead, set it up and test it under Settings › Sign-in; if it ever stops working, `docker compose exec web duck-wrangler use-passkeys` switches back. If no admin has a passkey, it prints a one-time link for each admin to add one, good for an hour.

Back up two things: the Postgres volume (`docker compose exec postgres pg_dump -U duck_wrangler duck_wrangler`), which holds all config and every sealed token, and the secrets key pair, which is the only way to open them.

### Setting up a host

On a fresh Ubuntu 24.04 Droplet (2 GB of RAM or more, created with an SSH key):

1. Point a DNS A record for your domain at it, and attach a firewall that allows inbound TCP 22, 80 and 443 only. DigitalOcean's Cloud Firewall (**Networking → Firewalls**) works; `ufw` doesn't, because Docker bypasses it.
2. Paste `deploy/cloud-init.yaml` into the **Startup scripts** box when you create the Droplet, and select both your own SSH key and the deploy key from [Deploying on every push](#deploying-on-every-push). DigitalOcean installs the keys for `root`; on first boot the script copies them to a new `deploy` user, installs Docker and creates `~/duck-wrangler`. It takes a minute or two; `/var/log/cloud-init-output.log` shows progress. Without the box, run the same steps by hand as root: `adduser --disabled-password --gecos "" deploy`, copy `~/.ssh/authorized_keys` to `/home/deploy/.ssh/` and `chown` it, then `curl -fsSL https://get.docker.com | sh` and `usermod -aG docker deploy`.
3. From a checkout on your own machine, copy the files the host needs. Later deploys keep `compose.yaml` and `Caddyfile` current.

   ```sh
   scp compose.yaml Caddyfile bin/install-dbt .env.example deploy@<host>:duck-wrangler/
   ```

4. As `deploy`, in `~/duck-wrangler`: `cp .env.example .env` and set `DUCK_WRANGLER_BASE_URL`, `DOMAIN`, `POSTGRES_PASSWORD` and `DUCK_WRANGLER_IMAGE`, then `./install-dbt 2.0.11 ./dbt`.
5. Set up the deploy workflow below and push to `main`, so the image exists. Then on the host, run `docker login ghcr.io` if the package is private, `docker compose pull`, and `docker compose run --rm web duck-wrangler keygen`. Paste all four keys into `.env` and keep a copy off the host. Run `docker compose up -d`.

### Deploying on every push

`.github/workflows/deploy.yml` builds the image on each push to `main`, publishes it to `ghcr.io/<owner>/<repo>`, copies `compose.yaml` and `Caddyfile` to the host, then runs `docker compose pull` and `up -d`. Set up once:

1. Set `DUCK_WRANGLER_IMAGE=ghcr.io/<owner>/<repo>:latest` in the host's `.env`. If the package is private, the host needs `docker login ghcr.io` with a token that has `read:packages`.
2. Make an SSH key for deploys and add its public half to the deploy user's `authorized_keys`.
3. In the repository's **Settings → Secrets and variables → Actions**, add the private key as the secret `DEPLOY_SSH_KEY`, and these as variables: `DEPLOY_HOST`, `DEPLOY_USER`, `DEPLOY_KNOWN_HOSTS` (the output of `ssh-keyscan <host>`) and, if it isn't `~/duck-wrangler`, `DEPLOY_DIR`.

The first deploy fails at the restart step if the host has no `.env` yet, but the image is still published. The web app applies database migrations when it starts, so a deploy needs no other step.

## Connecting GitHub

CI runs as a GitHub App. In **Settings → GitHub**, make a webhook secret, then [create the app](https://github.com/settings/apps/new) with the page's webhook URL, that secret, these repository permissions (Checks: read and write, Contents: read-only, Deployments: read and write, Metadata: read-only, which is already set, Pull requests: read and write), and the Pull request, Push and Release events. Install it on each project's repository, then enter the app ID and its private key on the same page. Mark a job *Run on pull requests* in the environment whose build it should check. It builds each pull request into a database of its own and defers to that environment, so only what changed is built. Mark a job *Run on merges and releases* to run it after a merge to the environment's branch, a pushed tag, or a published release. Runs that ship code, and flight deploys, show on the repository as deployments to each environment; an environment's form can turn that off.

## Serving metrics

The semantic layer needs a MotherDuck Business or Enterprise plan, since every query runs with a read-scaling token, which only those plans can make. On a project's **Edit** page, choose the dbt environment its semantic layer serves (usually production) and the connection queries run as. The environment's own connection reads its database directly. Another reads through a share Duck Wrangler keeps, which the project's reconcile plan creates and grants. That share can also hold only the tables and columns the semantic models read. Queries always run with a short-lived, read-only token the worker mints. Agents and apps then list metrics and run metric queries with a token that can query metrics, which viewers can make too.

An install from before the semantic layer needs its key pair. On the host, run `docker compose run --rm web duck-wrangler keygen semantic >> .env`, which adds only that pair and leaves the secrets keys alone, then `docker compose up -d`.

The semantic service runs MetricFlow on Python 3.14 in its own virtualenv (`semantic/`). Its tests run there: `cd semantic && uv run pytest`.

## Connecting an agent

Agents and apps use Duck Wrangler through its MCP server at `/mcp` or the same tools as a JSON API under `/api/v1`. Make a token on your **Account** page: name it, choose what it can do (read, operate, or for admins, admin; your role caps it) and when it expires. It's shown once, with the command that adds Duck Wrangler to Claude Code:

```sh
claude mcp add --transport http duck-wrangler https://<your host>/mcp --header "Authorization: Bearer <token>"
```

The JSON API names resources by path: `GET /api/v1/projects`, `GET /api/v1/projects/<project>/runs?status=failed`, `POST /api/v1/jobs/<id>/runs` and so on, with the token in an `Authorization: Bearer` header. `GET /api/v1` lists the routes a token may call, and the **API reference** page in the app documents each one.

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

On first use it starts Postgres 18 with Homebrew, creates the `duck_wrangler` database and writes a `.env` with a new key pair. Open http://localhost:8000/setup and enter the code printed in the output; use `localhost`, not `127.0.0.1`, because passkeys are tied to the host name. Runs need a dbt binary at `.dev/dbt/<version>/dbt`. All three restart when the code changes, so they never run older code than the database's schema. Ctrl-C stops everything.

To reach it from your other devices over Tailscale, run `bin/dev --tailscale`. It uses `tailscale serve` to publish the app to your tailnet only, over HTTPS (which passkeys need anywhere but `localhost`), at `https://<machine>.<tailnet>.ts.net:8000`: the same port, on the tailnet address. The app itself still listens on `localhost` only. While it runs, use only that address, from every device; a passkey made there won't work at `localhost`, nor one made at `localhost` there. Set `DUCK_WRANGLER_DEV_TAILSCALE_PORT` to use another port. Ctrl-C removes the mapping again. Your tailnet needs MagicDNS and HTTPS certificates turned on.

## License

Not chosen yet; see the open questions in the design doc.
