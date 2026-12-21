import concurrent.futures
import json
import os
import secrets
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from server import IPRateLimiter, MAX_BODY  # noqa: E402

WRITE_KEY = secrets.token_urlsafe(32)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(method, path, headers=None, body=None, port=None, timeout=4):
    actual_port = port if port is not None else ReceiverTests.port
    url = "http://127.0.0.1:" + str(actual_port) + path
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers


def start_process(env, port):
    proc = subprocess.Popen([sys.executable, str(ROOT / "server.py")], cwd=ROOT,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    deadline = time.time() + 8
    while time.time() < deadline:
        if proc.poll() is not None:
            output = proc.stdout.read() if proc.stdout else ""
            raise AssertionError("receiver exited during startup: " + output)
        try:
            request("GET", "/ready", port=port)
            return proc
        except Exception:
            time.sleep(0.05)
    proc.terminate()
    raise AssertionError("receiver did not become ready")


def stop_process(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if proc and proc.stdout:
        proc.stdout.close()


def test_env(data_dir, port, **overrides):
    env = os.environ.copy()
    for key in ("DIAG_READ_KEY", "DIAG_READ_KEY_FILE", "PORT", "HOST", "DATA_DIR", "CLEANUP_INTERVAL_SECONDS",
                "MAX_CONCURRENT_REQUESTS", "REQUEST_TIMEOUT_SECONDS", "RATE_LIMIT_REQUESTS", "RATE_LIMIT_WINDOW_SECONDS"):
        env.pop(key, None)
    env.update({"DIAG_KEY": WRITE_KEY, "DATA_DIR": str(data_dir), "PORT": str(port),
                "HOST": "127.0.0.1", "CLEANUP_INTERVAL_SECONDS": "10",
                "MAX_CONCURRENT_REQUESTS": "16", "REQUEST_TIMEOUT_SECONDS": "4",
                "RATE_LIMIT_REQUESTS": "500", "RATE_LIMIT_WINDOW_SECONDS": "60",
                "PYTHONDONTWRITEBYTECODE": "1"})
    env.update({key: str(value) for key, value in overrides.items()})
    return env


class ReceiverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix=".test-data-", dir=ROOT)
        cls.data_dir = Path(cls.temp.name) / "store"
        cls.port = free_port()
        cls.env = test_env(cls.data_dir, cls.port)
        cls.proc = start_process(cls.env, cls.port)
        cls.key_path = cls.data_dir / "read-key"
        cls.read_key = cls.key_path.read_text(encoding="ascii").strip()

    @classmethod
    def tearDownClass(cls):
        stop_process(cls.proc)
        cls.temp.cleanup()

    @classmethod
    def start_server(cls):
        cls.proc = start_process(cls.env, cls.port)
        cls.read_key = cls.key_path.read_text(encoding="ascii").strip()

    @classmethod
    def stop_server(cls):
        stop_process(cls.proc)
        cls.proc = None

    def upload(self, data=None, key=WRITE_KEY, raw=None):
        body = raw if raw is not None else json.dumps(data or {"app": "LumineDecky", "version": "1.2", "message": "diagnostic"}).encode()
        headers = {"X-Diag-Key": key, "Content-Type": "application/json"}
        return request("POST", "/v1/diag", headers=headers, body=body)

    def read(self, path, key=None):
        token = key if key is not None else self.read_key
        return request("GET", path, headers={"Authorization": "Bearer " + token})

    def test_successful_upload_and_compatible_read_with_correct_key(self):
        status, payload, headers = self.upload()
        self.assertEqual(status, 200)
        result = json.loads(payload)
        self.assertIs(result["ok"], True)
        self.assertRegex(result["id"], r"^\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-\d{3}Z-[a-z0-9]{1,16}$")
        self.assertEqual(headers.get("Cache-Control"), "private, no-store, max-age=0")
        read_status, data, _ = self.read("/v1/diag/" + result["id"])
        self.assertEqual(read_status, 200)
        record = json.loads(data)
        self.assertEqual(set(record), {"id", "received_at", "app", "version", "message"})
        self.assertEqual(record["id"], result["id"])
        self.assertEqual(record["app"], "LumineDecky")
        self.assertEqual(self.read("/v1/diag/latest")[0], 200)

    def test_wrong_write_and_read_keys_are_rejected(self):
        self.assertEqual(self.upload(key="wrong-key")[0], 401)
        self.assertEqual(self.read("/v1/diag/latest", "wrong-key")[0], 401)
        self.assertEqual(request("GET", "/v1/diag/latest")[0], 401)

    def test_id_validation(self):
        self.assertEqual(self.read("/v1/diag/not-an-id")[0], 404)
        self.assertEqual(self.read("/v1/diag/../latest")[0], 404)

    def test_expiration_is_enforced_and_latest_skips_expired(self):
        _, payload, _ = self.upload({"app": "expiry", "message": "test"})
        record_id = json.loads(payload)["id"]
        with sqlite3.connect(self.data_dir / "diagnostics.sqlite3") as db:
            db.execute("UPDATE diagnostics SET expires_at=? WHERE id=?", (int(time.time()) - 1, record_id))
        self.assertEqual(self.read("/v1/diag/" + record_id)[0], 404)
        self.assertEqual(self.read("/v1/diag/latest")[0], 404)

    def test_restart_persistence_and_read_secret_persistence(self):
        _, payload, _ = self.upload({"app": "persist", "version": "v", "message": "survives restart"})
        record_id = json.loads(payload)["id"]
        first_key = self.read_key
        mode_before = stat.S_IMODE(self.key_path.stat().st_mode)
        self.assertEqual(mode_before, 0o600)
        self.stop_server()
        self.start_server()
        self.assertEqual(self.read_key, first_key)
        self.assertEqual(stat.S_IMODE(self.key_path.stat().st_mode), 0o600)
        status, data, _ = self.read("/v1/diag/" + record_id)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data)["message"], "survives restart")

    def test_legacy_overlong_fields_are_truncated_and_extra_fields_ignored(self):
        app = "a" * 65
        version = "v" * 40
        message = "m" * 60020
        status, payload, _ = self.upload({"app": app, "version": version, "message": message, "other": "ignored"})
        self.assertEqual(status, 200)
        record_id = json.loads(payload)["id"]
        status, payload, _ = self.read("/v1/diag/" + record_id)
        self.assertEqual(status, 200)
        record = json.loads(payload)
        self.assertEqual(record["app"], app[:64])
        self.assertEqual(record["version"], version[:32])
        self.assertEqual(record["message"], message[:60000])

        # A field at the documented character limit still fits the byte cap even
        # when the plugin payload contains four-byte UTF-8 characters.
        unicode_message = "🌌" * 60000
        unicode_body = json.dumps({"message": unicode_message}, ensure_ascii=False).encode("utf-8")
        status, payload, _ = self.upload(raw=unicode_body)
        self.assertEqual(status, 200)
        record_id = json.loads(payload)["id"]
        self.assertEqual(json.loads(self.read("/v1/diag/" + record_id)[1])["message"], unicode_message)

    def test_null_and_missing_fields_use_legacy_defaults(self):
        status, payload, _ = self.upload({"app": None, "version": None})
        self.assertEqual(status, 200)
        record_id = json.loads(payload)["id"]
        record = json.loads(self.read("/v1/diag/" + record_id)[1])
        self.assertEqual((record["app"], record["version"], record["message"]), ("unknown", "", ""))

    def test_body_boundary_and_invalid_parameters(self):
        self.assertEqual(self.upload(raw=b"x" * (MAX_BODY + 1))[0], 413)
        valid_large_json = json.dumps({"message": "x" * MAX_BODY}).encode()
        self.assertGreater(len(valid_large_json), MAX_BODY)
        self.assertEqual(self.upload(raw=valid_large_json)[0], 413)
        self.assertEqual(self.upload({"app": 12})[0], 400)
        self.assertEqual(self.upload(raw=b"not json")[0], 400)
        self.assertEqual(self.upload(raw=b"[]")[0], 400)

    def test_missing_content_length_and_transfer_encoding_rejected(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as sock:
            sock.sendall(b"POST /v1/diag HTTP/1.1\r\nHost: localhost\r\nX-Diag-Key: " + WRITE_KEY.encode() + b"\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
            response = sock.recv(2048)
        self.assertIn(b"400 Bad Request", response)

    def test_concurrent_uploads_have_unique_ids(self):
        def send(n):
            status, body, _ = self.upload({"app": "parallel", "message": str(n)})
            self.assertEqual(status, 200)
            return json.loads(body)["id"]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(send, range(16)))
        self.assertEqual(len(set(ids)), len(ids))
        for record_id in ids:
            self.assertEqual(self.read("/v1/diag/" + record_id)[0], 200)

    def test_read_key_is_high_entropy_and_private(self):
        self.assertRegex(self.read_key, r"^[A-Za-z0-9_-]{43}$")
        self.assertNotEqual(self.read_key, WRITE_KEY)
        self.assertEqual(stat.S_IMODE(self.key_path.stat().st_mode), 0o600)

    def test_startup_rejects_missing_or_invalid_keys_without_printing_them(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp_dir:
            for config in ({"DIAG_KEY": None}, {"DIAG_READ_KEY": "short-secret-value"}):
                env = test_env(Path(temp_dir) / secrets.token_hex(4), free_port())
                env.pop("DIAG_READ_KEY_FILE", None)
                if config.get("DIAG_KEY") is None:
                    env.pop("DIAG_KEY", None)
                else:
                    env["DIAG_READ_KEY"] = config["DIAG_READ_KEY"]
                result = subprocess.run([sys.executable, str(ROOT / "server.py")], cwd=ROOT, env=env,
                                        capture_output=True, text=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn(WRITE_KEY, result.stdout + result.stderr)
                self.assertNotIn("short-secret-value", result.stdout + result.stderr)

    def test_rate_limit_http_429_is_configurable(self):
        port = free_port()
        proc = start_process(test_env(self.data_dir, port, RATE_LIMIT_REQUESTS=1, RATE_LIMIT_WINDOW_SECONDS=60), port)
        try:
            headers = {"X-Diag-Key": WRITE_KEY, "Content-Type": "application/json",
                       "CF-Connecting-IP": "198.51.100.10"}
            self.assertEqual(request("POST", "/v1/diag", headers=headers, body=b"{}", port=port)[0], 200)
            spoofed_headers = dict(headers, **{"CF-Connecting-IP": "198.51.100.11", "X-Forwarded-For": "198.51.100.11"})
            status, _, response_headers = request("POST", "/v1/diag", headers=spoofed_headers, body=b"{}", port=port)
            self.assertEqual(status, 429)
            self.assertEqual(response_headers.get("Retry-After"), "60")
        finally:
            stop_process(proc)

    def test_direct_read_secret_environment_override(self):
        port = free_port()
        key = secrets.token_urlsafe(32)
        other_dir = self.data_dir / "direct-env"
        env = test_env(other_dir, port, DIAG_READ_KEY=key)
        proc = start_process(env, port)
        try:
            self.assertEqual(request("GET", "/v1/diag/latest", port=port)[0], 401)
            self.assertEqual(request("GET", "/v1/diag/latest", headers={"Authorization": "Bearer " + key}, port=port)[0], 404)
            self.assertFalse((other_dir / "read-key").exists())
        finally:
            stop_process(proc)


class LimiterUnitTests(unittest.TestCase):
    def test_thread_safe_fixed_window_and_expiration(self):
        limiter = IPRateLimiter(5, 10)
        barrier = threading.Barrier(20)
        def check(_):
            barrier.wait()
            return limiter.allow("203.0.113.7", now=100.0)[0]
        with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
            allowed = list(pool.map(check, range(20)))
        self.assertEqual(sum(allowed), 5)
        self.assertEqual(limiter.allow("203.0.113.7", now=111.0)[0], True)

    def test_forwarded_headers_are_not_used(self):
        # The HTTP limiter test keys on the actual socket peer; injected forwarding
        # headers cannot create a new bucket or bypass the configured per-peer limit.
        limiter = IPRateLimiter(1, 60)
        self.assertEqual(limiter.allow("127.0.0.1", now=1)[0], True)
        self.assertEqual(limiter.allow("127.0.0.1", now=2)[0], False)


class BoundedServerTests(unittest.TestCase):
    def test_concurrency_cap_returns_503_and_timeout_releases_slot(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp_dir:
            data_dir = Path(temp_dir) / "data"
            port = free_port()
            env = test_env(data_dir, port, MAX_CONCURRENT_REQUESTS=1, REQUEST_TIMEOUT_SECONDS=2)
            proc = start_process(env, port)
            slow = socket.create_connection(("127.0.0.1", port), timeout=2)
            slow.sendall(b"POST /v1/diag HTTP/1.1\r\nHost: localhost\r\n")
            try:
                time.sleep(0.15)
                status, _, _ = request("GET", "/ready", port=port)
                self.assertEqual(status, 503)
                slow.settimeout(4)
                try:
                    slow.recv(2048)
                except OSError:
                    pass
                slow.close()
                time.sleep(0.2)
                self.assertEqual(request("GET", "/ready", port=port)[0], 200)
            finally:
                try:
                    slow.close()
                except OSError:
                    pass
                stop_process(proc)


if __name__ == "__main__":
    unittest.main(verbosity=2)
