#!/usr/bin/env python3
"""Standalone, private-by-default LumineDecky diagnostic receiver."""
from __future__ import annotations

import datetime as dt
import hmac
import json
import os
import re
import secrets
import socket
import socketserver
import sqlite3
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

MAX_BODY = 256 * 1024
MAX_APP = 64
MAX_VERSION = 32
MAX_MESSAGE = 60_000
RETENTION_SECONDS = 90 * 24 * 60 * 60
ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-\d{3}Z-[a-z0-9]{1,16}$")
READ_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
PRIVATE_HEADERS = {
    "Cache-Control": "private, no-store, max-age=0",
    "Pragma": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
}


@dataclass(frozen=True)
class Config:
    write_key: bytes
    read_key: bytes
    data_dir: Path
    port: int
    request_timeout: float
    max_concurrent_requests: int
    rate_limit_requests: int
    rate_limit_window: int
    cleanup_interval: int


def _positive_int(name: str, default: str, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, default)
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


def _validate_read_key(value: str) -> bytes:
    if not READ_KEY_RE.fullmatch(value):
        raise RuntimeError("read key must be a 32-byte-or-stronger base64url secret")
    return value.encode("ascii")


def _read_key_file(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
                raise RuntimeError("read key file must be a private regular file (mode 0600 or stricter)")
            if info.st_size > 256:
                raise RuntimeError("read key file is invalid")
            raw = stream.read(257)
    except OSError as exc:
        raise RuntimeError("read key file is unavailable or unsafe") from exc
    try:
        value = raw.decode("ascii").rstrip("\r\n")
    except UnicodeDecodeError as exc:
        raise RuntimeError("read key file is invalid") from exc
    if "\n" in value or "\r" in value:
        raise RuntimeError("read key file is invalid")
    return _validate_read_key(value)


def _create_read_key_file(path: Path) -> bytes:
    value = secrets.token_urlsafe(32)
    raw = (value + "\n").encode("ascii")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_key_file(path)
    except OSError as exc:
        raise RuntimeError("cannot securely create persistent read key") from exc
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o600)
    except OSError as exc:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise RuntimeError("cannot securely persist read key") from exc
    return value.encode("ascii")


def load_config() -> Config:
    write_key = os.environ.get("DIAG_KEY", "")
    if not write_key or not write_key.isascii() or "\r" in write_key or "\n" in write_key:
        raise RuntimeError("DIAG_KEY must be set to a non-empty ASCII secret")

    data_dir = Path(os.environ.get("DATA_DIR", "/data"))
    try:
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(data_dir, 0o700)
    except OSError as exc:
        raise RuntimeError("DATA_DIR must be writable and private") from exc

    direct_read_key = os.environ.get("DIAG_READ_KEY")
    configured_key_file = os.environ.get("DIAG_READ_KEY_FILE")
    if direct_read_key is not None and configured_key_file:
        raise RuntimeError("set only one of DIAG_READ_KEY and DIAG_READ_KEY_FILE")
    if direct_read_key is not None:
        read_key = _validate_read_key(direct_read_key)
    else:
        key_path = Path(configured_key_file) if configured_key_file else data_dir / "read-key"
        if key_path.exists():
            read_key = _read_key_file(key_path)
        elif configured_key_file:
            raise RuntimeError("configured read key file does not exist")
        else:
            read_key = _create_read_key_file(key_path)
    if hmac.compare_digest(write_key.encode("ascii"), read_key):
        raise RuntimeError("read key must differ from DIAG_KEY")

    port = _positive_int("PORT", "8080", 1, 65535)
    timeout = _positive_int("REQUEST_TIMEOUT_SECONDS", "10", 1, 120)
    max_concurrent = _positive_int("MAX_CONCURRENT_REQUESTS", "16", 1, 256)
    rate_requests = _positive_int("RATE_LIMIT_REQUESTS", "60", 1, 100000)
    rate_window = _positive_int("RATE_LIMIT_WINDOW_SECONDS", "60", 1, 86400)
    cleanup_interval = _positive_int("CLEANUP_INTERVAL_SECONDS", "300", 10, 86400)
    return Config(
        write_key=write_key.encode("ascii"),
        read_key=read_key,
        data_dir=data_dir,
        port=port,
        request_timeout=float(timeout),
        max_concurrent_requests=max_concurrent,
        rate_limit_requests=rate_requests,
        rate_limit_window=rate_window,
        cleanup_interval=cleanup_interval,
    )


class Store:
    def __init__(self, data_dir: Path):
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(data_dir, 0o700)
        self.path = data_dir / "diagnostics.sqlite3"
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS diagnostics (
                    id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    app TEXT NOT NULL,
                    version TEXT NOT NULL,
                    message TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS diagnostics_expiry_idx ON diagnostics(expires_at);
                CREATE TABLE IF NOT EXISTS metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
            """)
        os.chmod(self.path, 0o600)

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.path), timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def insert(self, record: dict, expires_at: float) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO diagnostics(id, received_at, expires_at, app, version, message) VALUES(?,?,?,?,?,?)",
                (record["id"], record["received_at"], expires_at, record["app"], record["version"], record["message"]),
            )
            db.execute("INSERT INTO metadata(key,value) VALUES('latest',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (record["id"],))
            db.commit()

    def get(self, record_id: str | None = None) -> dict | None:
        now = time.time()
        with self.connect() as db:
            if record_id is None:
                row = db.execute("SELECT d.* FROM metadata m JOIN diagnostics d ON d.id=m.value WHERE m.key='latest' AND d.expires_at>?", (now,)).fetchone()
            else:
                row = db.execute("SELECT * FROM diagnostics WHERE id=? AND expires_at>?", (record_id, now)).fetchone()
            if row is None:
                if record_id is None:
                    db.execute("DELETE FROM metadata WHERE key='latest' AND value NOT IN (SELECT id FROM diagnostics WHERE expires_at>?)", (now,))
                else:
                    db.execute("DELETE FROM diagnostics WHERE id=? AND expires_at<=?", (record_id, now))
                    db.execute("DELETE FROM metadata WHERE key='latest' AND value=?", (record_id,))
                return None
            return {key: row[key] for key in ("id", "received_at", "app", "version", "message")}

    def cleanup(self) -> None:
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM diagnostics WHERE expires_at<=?", (now,))
            db.execute("DELETE FROM metadata WHERE key='latest' AND value NOT IN (SELECT id FROM diagnostics)")
            db.commit()


class IPRateLimiter:
    """A bounded, thread-safe fixed-window limiter keyed only by the socket peer IP."""

    def __init__(self, limit: int, window_seconds: int, max_entries: int = 4096):
        self.limit = limit
        self.window_seconds = window_seconds
        self.max_entries = max_entries
        self._entries: dict[str, tuple[float, int]] = {}
        self._lock = threading.Lock()
        self._checks = 0

    def allow(self, peer_ip: str, now: float | None = None) -> tuple[bool, int]:
        current = time.monotonic() if now is None else now
        with self._lock:
            self._checks += 1
            if self._checks % 256 == 0:
                cutoff = current - self.window_seconds
                self._entries = {ip: entry for ip, entry in self._entries.items() if entry[0] > cutoff}
            entry = self._entries.get(peer_ip)
            if entry is None or current - entry[0] >= self.window_seconds:
                if len(self._entries) >= self.max_entries:
                    oldest_ip = min(self._entries, key=lambda ip: self._entries[ip][0])
                    del self._entries[oldest_ip]
                self._entries[peer_ip] = (current, 1)
                return True, 0
            started, count = entry
            if count >= self.limit:
                retry_after = max(1, int(self.window_seconds - (current - started) + 0.999))
                return False, retry_after
            self._entries[peer_ip] = (started, count + 1)
            return True, 0


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, server_address, handler_class, *, max_concurrent: int, request_timeout: float, limiter: IPRateLimiter):
        self._capacity = threading.BoundedSemaphore(max_concurrent)
        self.request_timeout = request_timeout
        self.rate_limiter = limiter
        super().__init__(server_address, handler_class)

    def process_request(self, request, client_address):
        if not self._capacity.acquire(blocking=False):
            try:
                request.settimeout(1.0)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\n"
                    b"Cache-Control: no-store\r\nContent-Length: 0\r\n\r\n"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._capacity.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._capacity.release()

    def handle_error(self, request, client_address):
        # Socket timeouts and malformed clients must not emit request data or tracebacks.
        return


def cleanup_loop(store: Store, interval: int) -> None:
    while True:
        time.sleep(interval)
        try:
            store.cleanup()
        except Exception:
            # Never emit database contents, request data, or secrets to logs.
            continue


class Handler(BaseHTTPRequestHandler):
    server_version = "LumineDecky-Diag"
    sys_version = ""

    def setup(self) -> None:
        self.request.settimeout(self.server.request_timeout)  # type: ignore[attr-defined]
        super().setup()

    @property
    def store(self) -> Store:
        return self.server.store  # type: ignore[attr-defined]

    @property
    def write_key(self) -> bytes:
        return self.server.write_key  # type: ignore[attr-defined]

    @property
    def read_key(self) -> bytes:
        return self.server.read_key  # type: ignore[attr-defined]

    def log_message(self, _format: str, *args) -> None:
        return

    def log_error(self, _format: str, *args) -> None:
        return

    def reply(self, status: int, body: bytes, content_type: str = "text/plain; charset=utf-8", extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in PRIVATE_HEADERS.items():
            self.send_header(name, value)
        if extra_headers:
            for name, value in extra_headers.items():
                self.send_header(name, value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def text(self, status: int, message: str, extra_headers: dict[str, str] | None = None) -> None:
        self.reply(status, message.encode("utf-8"), extra_headers=extra_headers)

    def json_reply(self, status: int, value: dict) -> None:
        body = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.reply(status, body, "application/json; charset=utf-8")

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/ready":
            self.text(200, "ok")
            return
        if path != "/v1/diag/latest" and not path.startswith("/v1/diag/"):
            self.text(404, "not found")
            return
        if not self.authorized_read():
            self.text(401, "unauthorized")
            return
        if path == "/v1/diag/latest":
            record = self.store.get()
        else:
            record_id = path[len("/v1/diag/"):]
            if not ID_RE.fullmatch(record_id):
                self.text(404, "not found")
                return
            record = self.store.get(record_id)
        if record is None:
            self.text(404, "not found")
        else:
            self.json_reply(200, record)

    def authorized_read(self) -> bool:
        header = self.headers.get("Authorization", "")
        match = re.fullmatch(r"(?i:Bearer) +([^\s]+)", header)
        if not match:
            return False
        try:
            candidate_bytes = match.group(1).encode("ascii")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(candidate_bytes, self.read_key)

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/v1/diag":
            self.text(404, "not found")
            return
        candidate = self.headers.get("X-Diag-Key", "")
        try:
            authenticated = hmac.compare_digest(candidate.encode("ascii"), self.write_key)
        except UnicodeEncodeError:
            authenticated = False
        if not authenticated:
            self.text(401, "unauthorized")
            return

        # Use only the TCP peer address. Forwarded headers are intentionally ignored:
        # behind a proxy, enforce client-IP controls at that trusted proxy if needed.
        allowed, retry_after = self.server.rate_limiter.allow(self.client_address[0])  # type: ignore[attr-defined]
        if not allowed:
            self.text(429, "rate limit exceeded", {"Retry-After": str(retry_after)})
            return

        if self.headers.get("Transfer-Encoding") is not None:
            self.text(400, "invalid content length")
            return
        raw_length = self.headers.get("Content-Length")
        if raw_length is None or not raw_length.isascii() or not raw_length.isdecimal():
            self.text(400, "invalid content length")
            return
        if len(raw_length) > 10:
            self.text(413, "too large")
            return
        length = int(raw_length)
        if length > MAX_BODY:
            self.text(413, "too large")
            return
        try:
            raw = self.rfile.read(length)
        except (OSError, socket.timeout):
            return
        if len(raw) != length:
            self.text(400, "incomplete body")
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self.text(400, "bad json")
            return
        if not isinstance(data, dict):
            self.text(400, "bad parameters")
            return
        limits = {"app": MAX_APP, "version": MAX_VERSION, "message": MAX_MESSAGE}
        defaults = {"app": "unknown", "version": "", "message": ""}
        values = {}
        for name, limit in limits.items():
            value = data.get(name, defaults[name])
            if value is None:
                value = defaults[name]
            if not isinstance(value, str):
                self.text(400, "bad parameters")
                return
            # The original worker bounded fields by truncation rather than rejecting.
            values[name] = (value[:limit] if value else defaults[name])

        now = dt.datetime.now(dt.timezone.utc)
        received_at = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        timestamp = now.strftime("%Y-%m-%dT%H-%M-%S-") + f"{now.microsecond // 1000:03d}Z"
        record = {"id": f"{timestamp}-{uuid.uuid4().hex[:12]}", "received_at": received_at, **values}
        try:
            self.store.insert(record, now.timestamp() + RETENTION_SECONDS)
        except sqlite3.Error:
            self.text(503, "storage unavailable")
            return
        self.json_reply(200, {"ok": True, "id": record["id"]})

    def do_HEAD(self) -> None:
        self.text(404, "not found")

    def do_PUT(self) -> None:
        self.text(404, "not found")

    def do_DELETE(self) -> None:
        self.text(404, "not found")

    def do_PATCH(self) -> None:
        self.text(404, "not found")


def main() -> None:
    os.umask(0o077)
    config = load_config()
    store = Store(config.data_dir)
    threading.Thread(target=cleanup_loop, args=(store, config.cleanup_interval), daemon=True, name="expiry-cleaner").start()
    limiter = IPRateLimiter(config.rate_limit_requests, config.rate_limit_window)
    server = BoundedThreadingHTTPServer(
        (os.environ.get("HOST", "0.0.0.0"), config.port),
        Handler,
        max_concurrent=config.max_concurrent_requests,
        request_timeout=config.request_timeout,
        limiter=limiter,
    )
    server.store = store  # type: ignore[attr-defined]
    server.write_key = config.write_key  # type: ignore[attr-defined]
    server.read_key = config.read_key  # type: ignore[attr-defined]
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError) as exc:
        # Configuration errors are intentionally generic and never include secret values.
        print(str(exc), flush=True)
        raise SystemExit(2)
