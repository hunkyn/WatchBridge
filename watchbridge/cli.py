"""WatchBridge command line: status, poll, review, bind, ack, health, backup."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

from .config import Config, load_config
from .daemon import ping_socket
from .db import connect, get_meta, init_db, list_reviews, status_snapshot
from .pipeline import ack_review, bind_review
from .report import format_poll_report, format_status
from .util import iso_now, parse_iso


def _control(cfg: Config, command: str, timeout: float = 600.0) -> dict[str, Any]:
    if not cfg.socket_path.exists():
        return {"ok": False, "error": f"daemon control socket not found at {cfg.socket_path}"}
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(cfg.socket_path))
        client.sendall((json.dumps({"command": command}) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        if not data:
            return {"ok": False, "error": "daemon returned an empty response"}
        response = json.loads(data.decode("utf-8"))
        if not isinstance(response, dict):
            return {"ok": False, "error": "daemon returned an unexpected response"}
        return response
    except socket.timeout as exc:
        return {"ok": False, "error": f"timed out waiting for the daemon: {exc}"}
    except (OSError, json.JSONDecodeError) as exc:
        return {"ok": False, "error": f"cannot reach the daemon: {exc}"}
    finally:
        client.close()


def cmd_poll(cfg: Config, args: argparse.Namespace) -> int:
    response = _control(cfg, "poll")
    if not response.get("ok"):
        print(f"WatchBridge poll failed: {response.get('error') or 'unknown error'}", file=sys.stderr)
        return 2
    report = response.get("report") or {}
    print(format_poll_report(report))
    if report.get("outcome") == "paused":
        return 0
    if report.get("outcome") in {
        "session_expired",
        "profile_mismatch",
        "extraction_failed",
        "write_error",
        "error",
    }:
        return 1
    return 0


def cmd_status(cfg: Config, args: argparse.Namespace) -> int:
    if not cfg.db_path.exists():
        print("WatchBridge status: database not initialized yet. Start the stack and run a poll.")
        return 1
    conn = connect(cfg.db_path)
    try:
        status = status_snapshot(conn)
    finally:
        conn.close()
    print(format_status(status, cfg))
    return 0


def cmd_review(cfg: Config, args: argparse.Namespace) -> int:
    if not cfg.db_path.exists():
        print("No state database yet.")
        return 1
    conn = connect(cfg.db_path)
    try:
        reviews = list_reviews(conn, include_resolved=args.all)
    finally:
        conn.close()
    if not reviews:
        print("Review queue is empty.")
        return 0
    for item in reviews:
        marker = "" if item.get("status") == "open" else " [resolved]"
        print(f"[#{item['id']}]{marker} {item['kind']}: {item['message']}")
    hints = [item for item in reviews if item.get("status") == "open" and item.get("kind") in {"tmdb_ambiguous", "tmdb_unmatched"}]
    if hints:
        print("\nTo bind a TMDB match: watchbridge bind <review-id> <tmdb-id>")
        print("To clear review items you do not need to act on: watchbridge ack <review-id|all>")
    return 0


def cmd_bind(cfg: Config, args: argparse.Namespace) -> int:
    try:
        result = bind_review(cfg, args.review_id, args.tmdb_id)
    except Exception as exc:
        print(f"Bind failed: {exc}", file=sys.stderr)
        return 1
    print(
        f"Bound {result['title']} to {result['tmdb_title']}"
        + (f" ({result['tmdb_year']})" if result.get("tmdb_year") else "")
        + f" [TMDB {result['tmdb_id']}]."
    )
    print(result["message"])
    return 0


def cmd_ack(cfg: Config, args: argparse.Namespace) -> int:
    review_id: int | None
    if str(args.review_id).lower() == "all":
        review_id = None
    else:
        try:
            review_id = int(args.review_id)
        except ValueError:
            print("review-id must be an integer or 'all'", file=sys.stderr)
            return 2
    changed = ack_review(cfg, review_id)
    print(f"Marked {changed} review item(s) resolved.")
    return 0


def cmd_health(cfg: Config, args: argparse.Namespace) -> int:
    if not cfg.socket_path.exists():
        print("unhealthy: control socket is missing")
        return 1
    try:
        response = ping_socket(cfg.socket_path, timeout=3.0)
    except Exception as exc:
        print(f"unhealthy: {exc}")
        return 1
    if response.get("ok"):
        print("healthy")
        return 0
    print(f"unhealthy: {response.get('error') or 'unknown error'}")
    return 1


def cmd_backup(cfg: Config, args: argparse.Namespace) -> int:
    if not cfg.db_path.exists():
        print("No state database to back up.", file=sys.stderr)
        return 1
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    stamp = parse_iso(iso_now()).strftime("%Y%m%dT%H%M%SZ")  # type: ignore[union-attr]
    output = Path(args.output) if args.output else cfg.data_dir / "backups" / f"watchbridge-{stamp}.tar.gz"
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_output = output.with_suffix(output.suffix + ".tmp")
    with tempfile.TemporaryDirectory(prefix="watchbridge-backup-") as temp_dir:
        backup_db = Path(temp_dir) / "watchbridge.db"
        source = sqlite3.connect(str(cfg.db_path), timeout=30.0)
        target = sqlite3.connect(str(backup_db))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
        with tarfile.open(temp_output, "w:gz") as archive:
            archive.add(backup_db, arcname="watchbridge.db")
            if cfg.snapshot_dir.exists():
                archive.add(cfg.snapshot_dir, arcname="snapshots")
    os.replace(temp_output, output)
    try:
        os.chmod(output, 0o600)
    except OSError:
        pass
    print(f"Backup written: {output}")
    print("Contains watchbridge.db (consistent SQLite backup) and snapshots/. It does not contain the browser profile or API keys.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="watchbridge", description="WatchBridge CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    poll = sub.add_parser("poll", help="trigger a poll through the running daemon")
    poll.set_defaults(func=cmd_poll)

    status = sub.add_parser("status", help="show mode, last poll, queue and review counts")
    status.set_defaults(func=cmd_status)

    review = sub.add_parser("review", help="list review-queue items")
    review.add_argument("--all", action="store_true", help="include resolved items")
    review.set_defaults(func=cmd_review)

    bind = sub.add_parser("bind", help="bind a TMDB review item to a TMDB id")
    bind.add_argument("review_id", type=int)
    bind.add_argument("tmdb_id", type=int)
    bind.set_defaults(func=cmd_bind)

    ack = sub.add_parser("ack", help="mark review item(s) resolved")
    ack.add_argument("review_id", help="review id or 'all'")
    ack.set_defaults(func=cmd_ack)

    health = sub.add_parser("health", help="check daemon control socket")
    health.set_defaults(func=cmd_health)

    backup = sub.add_parser("backup", help="write a consistent state/snapshots backup archive")
    backup.add_argument("--output", help="archive path (default: /data/backups/watchbridge-<utc>.tar.gz)")
    backup.set_defaults(func=cmd_backup)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    return int(args.func(cfg, args))


if __name__ == "__main__":
    raise SystemExit(main())
