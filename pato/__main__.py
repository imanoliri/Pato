"""CLI entrypoint for the standalone Pato service."""

from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

from .auth import ALL_SCOPES, AuthManager
from .server import create_server
from .storage import PrivateStore


def _cmd_serve(args: argparse.Namespace) -> int:
    server = create_server(
        host=args.host,
        port=args.port,
        data_dir=args.data_dir,
        target=args.target,
        sim_endpoint=args.sim_endpoint,
        sim_backend=args.sim_backend,
    )
    host, port = server.server_address[:2]
    print(f"Pato service listening on http://{host}:{port} (target={args.target}, sim_backend={args.sim_backend})", flush=True)

    def _shutdown(_signum: int, _frame: object) -> None:
        server.app.shutdown_event.set()
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _shutdown)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        close_fn = getattr(server.app.adapter, "close", None)
        if callable(close_fn):
            close_fn()
        server.server_close()
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    store = PrivateStore(data_dir=args.data_dir)
    result = store.create_backup(Path(args.output))
    print(json.dumps(result, indent=2))
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    store = PrivateStore(data_dir=args.data_dir)
    result = store.restore_backup(Path(args.input))
    print(json.dumps(result, indent=2))
    return 0


def _cmd_tokens_list(args: argparse.Namespace) -> int:
    store = PrivateStore(data_dir=args.data_dir)
    auth = AuthManager(store)
    print(json.dumps({"clients": auth.list_clients()}, indent=2))
    return 0


def _cmd_tokens_create(args: argparse.Namespace) -> int:
    store = PrivateStore(data_dir=args.data_dir)
    auth = AuthManager(store)
    scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
    created = auth.create_token(args.client_id, scopes)
    print(json.dumps(created, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pato", description="Standalone local Pato service")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="Run the local HTTP + SSE Pato service")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--data-dir", default=None)
    serve.add_argument("--target", default="virtual", choices=("virtual", "simulator", "physical"))
    serve.add_argument(
        "--sim-endpoint",
        default=None,
        help="TCP host:port for upstream Microduck MuJoCo duck-body server (or PATO_SIM_ENDPOINT)",
    )
    serve.add_argument(
        "--sim-backend",
        default=None,
        choices=("auto", "duck-body", "microduck-mcp"),
        help="Simulator backend when --target simulator is active (or PATO_SIM_BACKEND)",
    )
    serve.set_defaults(func=_cmd_serve)

    backup = sub.add_parser("backup", help="Create a verified tar.gz backup of PATO_DATA_DIR")
    backup.add_argument("output")
    backup.add_argument("--data-dir", default=None)
    backup.set_defaults(func=_cmd_backup)

    restore = sub.add_parser("restore", help="Verify and restore a tar.gz backup into PATO_DATA_DIR")
    restore.add_argument("input")
    restore.add_argument("--data-dir", default=None)
    restore.set_defaults(func=_cmd_restore)

    tokens = sub.add_parser("tokens", help="Manage scoped client API tokens")
    tsub = tokens.add_subparsers(dest="tokens_command", required=True)

    tlist = tsub.add_parser("list", help="List client IDs and scopes (no raw tokens)")
    tlist.add_argument("--data-dir", default=None)
    tlist.set_defaults(func=_cmd_tokens_list)

    tcreate = tsub.add_parser("create", help="Create or rotate a client token")
    tcreate.add_argument("--client-id", required=True)
    tcreate.add_argument("--scopes", default=",".join(s for s in ALL_SCOPES if s != "admin"))
    tcreate.add_argument("--data-dir", default=None)
    tcreate.set_defaults(func=_cmd_tokens_create)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
