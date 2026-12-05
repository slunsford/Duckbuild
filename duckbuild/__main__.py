"""Command line: `duckbuild web`, `migrate`, `keygen`, `setup-code`, `use-passkeys`, the long-running services and the updater's helper."""

import argparse
import contextlib
import logging
import signal

from duckbuild import db, sealing
from duckbuild.settings import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="duckbuild")
    commands = parser.add_subparsers(dest="command", required=True)
    web = commands.add_parser("web", help="Serve the web app")
    web.add_argument("--host", default="0.0.0.0")
    web.add_argument("--port", type=int, default=8000)
    web.add_argument("--reload", action="store_true", help="Restart on code changes (development)")
    for name, help_text in (
        ("worker", "Run queued dbt runs"),
        ("scheduler", "Start jobs on their schedules"),
        ("updater", "Keep the instance on the newest image of its tag"),
    ):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--reload", action="store_true", help="Restart on code changes (development)")
    commands.add_parser("migrate", help="Apply database migrations")
    helper = commands.add_parser(
        "install-update",
        help="Back up and replace the services (the updater runs this in a container of its own)",
    )
    helper.add_argument("--image", required=True)
    helper.add_argument("--project", required=True)
    helper.add_argument("--file", action="append", default=[], dest="files")
    helper.add_argument("--backup")
    keygen = commands.add_parser("keygen", help="Print new key pairs for a fresh install's .env")
    keygen.add_argument(
        "pair",
        nargs="?",
        choices=["semantic", "sign-in"],
        help="Print only the semantic layer's pair or the sign-in key, to add to an existing .env without replacing its secrets keys",
    )
    commands.add_parser(
        "use-passkeys",
        help="Switch sign-in back to passkeys, if single sign-on stops working, with a link for each admin who has none",
    )
    commands.add_parser(
        "setup-code", help="Print a new one-time setup code, and only that (the one in the log stops working)"
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    match args.command:
        case "web":
            import uvicorn

            uvicorn.run(
                "duckbuild.web.app:create_app",
                factory=True,
                host=args.host,
                port=args.port,
                reload=args.reload,
                proxy_headers=True,
            )
        case "worker":
            _long_running("duckbuild.__main__._worker", reload=args.reload)
        case "scheduler":
            _long_running("duckbuild.__main__._scheduler", reload=args.reload)
        case "updater":
            _long_running("duckbuild.__main__._updater", reload=args.reload)
        case "install-update":
            from pathlib import Path

            from duckbuild import updater

            updater.install(
                updater.Docker(),
                image=args.image,
                project=args.project,
                workdir=Path.cwd(),
                files=args.files,
                backup=args.backup,
            )
        case "migrate":
            applied = db.migrate(get_settings().database_url)
            print("\n".join(applied) if applied else "Nothing to apply.")
        case "use-passkeys":
            from psycopg.rows import dict_row

            from duckbuild import auth

            settings = get_settings()
            with db.Conn.connect(settings.database_url, row_factory=dict_row) as conn:
                links = auth.use_passkeys(conn, settings.base_url, settings.rp_id)
            if not links:
                print(
                    "People sign in with passkeys again."
                    " Anyone without a passkey can't sign in until single sign-on is back."
                )
            else:
                print(
                    f"People sign in with passkeys, but no admin has one for {settings.rp_id}. Each admin can add one"
                )
                print("with their own link below, within the next hour. Each link works once.\n")
                for email, url in links:
                    print(f"  {email}\n  {url}\n")
        case "setup-code":
            import sys

            from psycopg.rows import dict_row

            from duckbuild import auth

            with db.Conn.connect(get_settings().database_url, row_factory=dict_row) as conn:
                code = auth.ensure_setup_code(conn)
            if code is None:
                sys.exit("Setup is already done, so there's no setup code.")
            print(code)
        case "keygen":
            print()  # Appended to an .env that doesn't end in a newline, the first line would join its last.
            if args.pair is None:
                keys = sealing.generate_keypair()
                print("# Give the public key to every service and the private key only to the worker.")
                print(f"DUCKBUILD_SECRETS_PUBLIC_KEY={keys.public}")
                print(f"DUCKBUILD_SECRETS_PRIVATE_KEY={keys.private}")
            if args.pair in (None, "semantic"):
                semantic = sealing.generate_keypair()
                print(
                    "# Read-only query tokens: the worker seals them to the public key, and only the semantic"
                )
                print("# service gets the private key.")
                print(f"DUCKBUILD_SEMANTIC_PUBLIC_KEY={semantic.public}")
                print(f"DUCKBUILD_SEMANTIC_PRIVATE_KEY={semantic.private}")
            if args.pair in (None, "sign-in"):
                print("# Encrypts the web app's key for single sign-on. Only the web app gets it.")
                print(f"DUCKBUILD_SIGN_IN_KEY={sealing.generate_key()}")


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
    from duckbuild.worker.main import main as worker_main

    _until_stopped(lambda: worker_main(get_settings()))


def _scheduler() -> None:
    from duckbuild.scheduler import main as scheduler_main

    _until_stopped(lambda: scheduler_main(get_settings()))


def _updater() -> None:
    from duckbuild.updater import main as updater_main

    _until_stopped(lambda: updater_main(get_settings()))


def _until_stopped(run) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _stop_on_signals()
    try:
        run()
    except KeyboardInterrupt:
        logging.getLogger("duckbuild").info("Stopped")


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
            callback=lambda changes: logging.getLogger("duckbuild").info("Code changed; restarting"),
        )
