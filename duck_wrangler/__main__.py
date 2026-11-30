"""Command line: `duck-wrangler web`, `migrate`, `keygen`, `use-passkeys` and the long-running services."""

import argparse
import contextlib
import logging
import signal

from duck_wrangler import db, sealing
from duck_wrangler.settings import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="duck-wrangler")
    commands = parser.add_subparsers(dest="command", required=True)
    web = commands.add_parser("web", help="Serve the web app")
    web.add_argument("--host", default="0.0.0.0")
    web.add_argument("--port", type=int, default=8000)
    web.add_argument("--reload", action="store_true", help="Restart on code changes (development)")
    for name, help_text in (
        ("worker", "Run queued dbt runs"),
        ("scheduler", "Start jobs on their schedules"),
    ):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--reload", action="store_true", help="Restart on code changes (development)")
    commands.add_parser("migrate", help="Apply database migrations")
    keygen = commands.add_parser("keygen", help="Print new key pairs for a fresh install's .env")
    keygen.add_argument(
        "pair",
        nargs="?",
        choices=["semantic"],
        help="Print only the semantic layer's pair, to add to an existing .env without replacing its secrets keys",
    )
    commands.add_parser(
        "use-passkeys", help="Switch sign-in back to passkeys, if single sign-on stops working"
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    match args.command:
        case "web":
            import uvicorn

            uvicorn.run(
                "duck_wrangler.web.app:create_app",
                factory=True,
                host=args.host,
                port=args.port,
                reload=args.reload,
                proxy_headers=True,
            )
        case "worker":
            _long_running("duck_wrangler.__main__._worker", reload=args.reload)
        case "scheduler":
            _long_running("duck_wrangler.__main__._scheduler", reload=args.reload)
        case "migrate":
            applied = db.migrate(get_settings().database_url)
            print("\n".join(applied) if applied else "Nothing to apply.")
        case "use-passkeys":
            from psycopg.rows import dict_row

            from duck_wrangler import auth

            settings = get_settings()
            with db.Conn.connect(settings.database_url, row_factory=dict_row) as conn:
                links = auth.use_passkeys(conn, settings.base_url)
            if not links:
                print(
                    "People sign in with passkeys again."
                    " Anyone without a passkey can't sign in until single sign-on is back."
                )
            else:
                print("People sign in with passkeys again, but no admin has one. Each admin can add one with")
                print("their own link below, within the next hour. Each link works once.\n")
                for email, url in links:
                    print(f"  {email}\n  {url}\n")
        case "keygen":
            if args.pair is None:
                keys = sealing.generate_keypair()
                print("# Give the public key to every service and the private key only to the worker.")
                print(f"DUCK_WRANGLER_SECRETS_PUBLIC_KEY={keys.public}")
                print(f"DUCK_WRANGLER_SECRETS_PRIVATE_KEY={keys.private}")
            semantic = sealing.generate_keypair()
            print("# Read-only query tokens: the worker seals them to the public key, and only the semantic")
            print("# service gets the private key.")
            print(f"DUCK_WRANGLER_SEMANTIC_PUBLIC_KEY={semantic.public}")
            print(f"DUCK_WRANGLER_SEMANTIC_PRIVATE_KEY={semantic.private}")


if __name__ == "__main__":
    main()


def _stop_on_signals() -> None:
    """Turn SIGINT and SIGTERM into KeyboardInterrupt.

    A process started in the background by a non-interactive shell inherits SIGINT as ignored,
    and Python keeps that, so set both explicitly: Ctrl-C, a code reload and
    `docker compose stop` all stop it the same way.
    """
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGTERM, signal.default_int_handler)


def _worker() -> None:
    from duck_wrangler.worker.main import main as worker_main

    _until_stopped(lambda: worker_main(get_settings()))


def _scheduler() -> None:
    from duck_wrangler.scheduler import main as scheduler_main

    _until_stopped(lambda: scheduler_main(get_settings()))


def _until_stopped(run) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _stop_on_signals()
    try:
        run()
    except KeyboardInterrupt:
        logging.getLogger("duck_wrangler").info("Stopped")


def _long_running(target: str, *, reload: bool) -> None:
    """Run the worker or scheduler; with reload, in a child process restarted on code changes."""
    module, name = target.rsplit(".", 1)
    if not reload:
        getattr(__import__(module, fromlist=[name]), name)()
        return
    from pathlib import Path

    import watchfiles

    _stop_on_signals()
    with contextlib.suppress(KeyboardInterrupt):  # Stopped: run_process has already stopped the child.
        watchfiles.run_process(
            Path(__file__).parent,
            target=target,
            target_type="function",
            watch_filter=watchfiles.PythonFilter(),
            callback=lambda changes: logging.getLogger("duck_wrangler").info("Code changed; restarting"),
        )
