"""Command line: `conducktor web`, `conducktor migrate`, `conducktor keygen`."""

import argparse
import logging

from conducktor import db, sealing
from conducktor.settings import get_settings


def main() -> None:
    parser = argparse.ArgumentParser(prog="conducktor")
    commands = parser.add_subparsers(dest="command", required=True)
    web = commands.add_parser("web", help="Serve the web app")
    web.add_argument("--host", default="0.0.0.0")
    web.add_argument("--port", type=int, default=8000)
    web.add_argument("--reload", action="store_true", help="Restart on code changes (development)")
    commands.add_parser("worker", help="Run queued dbt runs")
    commands.add_parser("scheduler", help="Start jobs on their schedules")
    commands.add_parser("migrate", help="Apply database migrations")
    commands.add_parser("keygen", help="Print a new key pair for sealing secrets")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    match args.command:
        case "web":
            import uvicorn

            uvicorn.run(
                "conducktor.web.app:create_app",
                factory=True,
                host=args.host,
                port=args.port,
                reload=args.reload,
                proxy_headers=True,
            )
        case "worker":
            from conducktor.worker.main import main as worker_main

            worker_main(get_settings())
        case "scheduler":
            from conducktor.scheduler import main as scheduler_main

            scheduler_main(get_settings())
        case "migrate":
            applied = db.migrate(get_settings().database_url)
            print("\n".join(applied) if applied else "Nothing to apply.")
        case "keygen":
            keys = sealing.generate_keypair()
            print("# Give the public key to every service and the private key only to the worker.")
            print(f"CONDUCKTOR_SECRETS_PUBLIC_KEY={keys.public}")
            print(f"CONDUCKTOR_SECRETS_PRIVATE_KEY={keys.private}")


if __name__ == "__main__":
    main()
