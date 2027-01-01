"""Long-running scheduler and local control socket (never published to the network)."""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import socketserver
import threading
import time
from typing import Any

from .browser import ParamountBrowser
from .config import Config, load_config
from .db import connect, init_db, pause_reason, last_completed_poll
from .pipeline import run_poll
from .report import format_poll_report
from .util import iso_now, parse_iso

LOG = logging.getLogger("watchbridge.daemon")


class PollBusy(RuntimeError):
    pass


class Daemon:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.poll_lock = threading.Lock()
        self.stop_event = threading.Event()
        self.browser = ParamountBrowser(cfg)
        self.server: socketserver.UnixStreamServer | None = None
        self.server_thread: threading.Thread | None = None
        self.scheduler_thread: threading.Thread | None = None

    def run_poll(self, trigger: str) -> dict[str, Any]:
        if not self.poll_lock.acquire(blocking=False):
            raise PollBusy("a poll is already running")
        try:
            report = run_poll(self.cfg, self.browser, trigger=trigger)
            if report.get("important"):
                text = format_poll_report(report)
                if report.get("outcome") in {
                    "session_expired",
                    "profile_mismatch",
                    "extraction_failed",
                    "error",
                    "write_error",
                }:
                    LOG.error("\n%s", text)
                else:
                    LOG.info("\n%s", text)
            return report
        finally:
            self.poll_lock.release()

    def _handle_control(self, request: dict[str, Any]) -> dict[str, Any]:
        command = request.get("command")
        if command == "ping":
            return {"ok": True, "time": iso_now()}
        if command == "poll":
            try:
                report = self.run_poll("manual")
            except PollBusy as exc:
                return {"ok": False, "error": str(exc)}
            return {"ok": True, "report": report}
        return {"ok": False, "error": "unknown command"}

    def start_control(self) -> None:
        socket_path = self.cfg.socket_path
        if socket_path.exists():
            try:
                socket_path.unlink()
            except OSError:
                pass
        daemon = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                try:
                    line = self.rfile.readline(65536)
                    if not line:
                        return
                    request = json.loads(line.decode("utf-8"))
                    if not isinstance(request, dict):
                        raise ValueError("request must be an object")
                    response = daemon._handle_control(request)
                except Exception as exc:
                    response = {"ok": False, "error": f"bad request: {str(exc)[:200]}"}
                try:
                    self.wfile.write((json.dumps(response) + "\n").encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    pass

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True
            allow_reuse_address = True

        self.server = Server(str(socket_path), Handler)
        try:
            os.chmod(socket_path, 0o600)
        except OSError:
            pass
        self.server_thread = threading.Thread(target=self.server.serve_forever, name="control", daemon=True)
        self.server_thread.start()

    def _scheduler_loop(self) -> None:
        if self.cfg.remote_view:
            LOG.info("remote view is enabled: scheduled polls are paused until it is disabled")
            while not self.stop_event.wait(60):
                pass
            return

        conn = connect(self.cfg.db_path)
        try:
            while not self.stop_event.is_set():
                wait_seconds = 30.0
                if not pause_reason(conn):
                    last = last_completed_poll(conn)
                    now = time.time()
                    if last:
                        started = parse_iso(last.get("started_at"))
                        next_at = (started.timestamp() if started else now) + self.cfg.poll_interval_seconds
                    else:
                        next_at = now + self.cfg.poll_interval_seconds
                    remaining = next_at - now
                    if remaining <= 0:
                        try:
                            self.run_poll("schedule")
                        except PollBusy:
                            pass
                        except Exception as exc:
                            LOG.error("scheduled poll failed: %s", str(exc)[:300])
                        wait_seconds = min(30.0, float(self.cfg.poll_interval_seconds))
                    else:
                        wait_seconds = max(1.0, min(30.0, remaining))
                self.stop_event.wait(wait_seconds)
        finally:
            conn.close()

    def start_scheduler(self) -> None:
        self.scheduler_thread = threading.Thread(target=self._scheduler_loop, name="scheduler", daemon=True)
        self.scheduler_thread.start()

    def run(self) -> None:
        self.cfg.ensure_dirs()
        init_db(self.cfg.db_path)
        self.start_control()
        LOG.info("WatchBridge daemon started (mode=%s, profile=%s)", "dry-run" if self.cfg.dry_run else "live", self.cfg.profile_name)
        if self.cfg.remote_view:
            try:
                self.browser.start_remote()
                LOG.info(
                    "Remote browser is open on Xvfb display %s. Open noVNC through the loopback/Tailscale-only port, "
                    "sign in as %s, then disable remote view and recreate the container.",
                    os.environ.get("DISPLAY", ":99"),
                    self.cfg.profile_name,
                )
            except Exception as exc:
                LOG.error("could not start remote browser: %s", str(exc)[:300])
        self.start_scheduler()
        try:
            while not self.stop_event.wait(1.0):
                pass
        finally:
            self.stop()
            LOG.info("WatchBridge daemon stopped")

    def stop(self) -> None:
        if self.stop_event.is_set() and self.server is None:
            return
        self.stop_event.set()
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        try:
            if self.cfg.socket_path.exists():
                self.cfg.socket_path.unlink()
        except OSError:
            pass
        self.browser.close()


def ping_socket(socket_path: Any, timeout: float = 3.0) -> dict[str, Any]:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(timeout)
    try:
        client.connect(str(socket_path))
        client.sendall(b'{"command":"ping"}\n')
        data = b""
        while not data.endswith(b"\n"):
            chunk = client.recv(65536)
            if not chunk:
                break
            data += chunk
        if not data:
            return {"ok": False, "error": "empty response"}
        return json.loads(data.decode("utf-8"))
    finally:
        client.close()


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)sZ %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    logging.Formatter.converter = time.gmtime
    cfg = load_config()
    daemon = Daemon(cfg)

    def request_stop(signum: int, frame: Any) -> None:
        LOG.info("received signal %s, stopping", signum)
        daemon.stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        daemon.run()
    except Exception as exc:
        LOG.error("daemon failed: %s", str(exc)[:500])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
