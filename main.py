import asyncio
import glob
import pwd
import hashlib
import io
import http.client
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import decky


PLUGIN_ID = "lumine-decky"
PLUGIN_VERSION = "0.1.22"
# The mirror (EdgeOne) can serve a stale cached manifest from one URL
# while another URL is already fresh, and cache-busting query strings /
# no-cache headers do not bypass it. So check several manifest sources
# and take the highest version seen; one stale cache must not mask a
# newer release.
UPDATE_MANIFEST_URLS = (
    "https://gh.anglesya.win/anglesgirl/LumineDecky/releases/latest/download/version.json",
    "https://gh.anglesya.win/anglesgirl/LumineDecky/raw/main/version.json",
    "https://github.com/anglesgirl/LumineDecky/releases/latest/download/version.json",
)
DEFAULT_CONFIG_URL = "https://gh.anglesya.win/anglesgirl/config/raw/main/config.json"
UPSTREAM_CONFIG_URL = "https://raw.githubusercontent.com/anglesgirl/config/main/config.json"
CONFIG_SOURCE_URLS = (DEFAULT_CONFIG_URL, UPSTREAM_CONFIG_URL)
DIAG_UPLOAD_URL = "https://diag.anglesgirl.eu.org/v1/diag"
# Upload-only key: lets the plugin post diagnostics, cannot read them back.
DIAG_UPLOAD_KEY = "dda7b0d3d8db99dabcf967c41ea7d37f"

CONFIG_NAME = "config.json"
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

_PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
# Decky Loader's embedded Python often has no usable CA bundle:
# ssl.create_default_context() finds zero roots there, so every HTTPS
# request fails CERTIFICATE_VERIFY_FAILED even for valid certificates.
# Ship a Mozilla CA bundle with the plugin and also try system bundles.
_CA_BUNDLE_CANDIDATES = (
    os.path.join(_PLUGIN_DIR, "cacert.pem"),
    os.path.join(_PLUGIN_DIR, "defaults", "cacert.pem"),
    os.path.join(_PLUGIN_DIR, "py_modules", "certifi", "cacert.pem"),
    os.path.join(os.path.dirname(_PLUGIN_DIR), "cacert.pem"),
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ca-certificates/extracted/tls-ca-bundle.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
    "/usr/share/ca-certificates/ca-certificates.crt",
)


def _ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    candidates = list(_CA_BUNDLE_CANDIDATES)
    env_cafile = os.environ.get("SSL_CERT_FILE")
    if env_cafile:
        candidates.append(env_cafile)
    try:
        import certifi

        candidates.append(certifi.where())
    except Exception:
        pass
    for cafile in candidates:
        try:
            if cafile and os.path.isfile(cafile) and os.path.getsize(cafile) > 0:
                context.load_verify_locations(cafile=cafile)
        except Exception:
            continue
    return context



class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to a resolved IP while keeping the original hostname for SNI and TLS checks."""

    def __init__(self, hostname: str, address: str, timeout: int = 8) -> None:
        super().__init__(hostname, port=443, timeout=timeout, context=_ssl_context())
        self.address = address

    def connect(self) -> None:
        sock = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class Plugin:
    def __init__(self) -> None:
        self.plugin_dir = getattr(decky, "DECKY_PLUGIN_DIR", os.path.dirname(os.path.abspath(__file__)))
        self.settings_dir = getattr(
            decky,
            "DECKY_PLUGIN_SETTINGS_DIR",
            os.path.join(os.path.expanduser("~"), ".config", PLUGIN_ID),
        )
        self.runtime_dir = getattr(
            decky,
            "DECKY_PLUGIN_RUNTIME_DIR",
            os.path.join(os.path.expanduser("~"), ".local", "share", PLUGIN_ID),
        )
        self.log_dir = getattr(
            decky,
            "DECKY_PLUGIN_LOG_DIR",
            os.path.join(os.path.expanduser("~"), ".local", "state", PLUGIN_ID),
        )
        self.config_path = os.path.join(self.settings_dir, CONFIG_NAME)
        self.binary_path = os.path.join(self.plugin_dir, "bin", "snishaper")
        self.snishaper_home = os.path.join(self.settings_dir, "snishaper-home")
        self.process: Optional[subprocess.Popen] = None
        self.version = "unknown"
        self.last_error = ""
        self.plugin_settings_path = os.path.join(self.settings_dir, "plugin-settings.json")
        self._service_lock = threading.Lock()
        self._autostart_task: Optional[asyncio.Task] = None
        self._unloading = False
        self.autostart_note = ""
        self.upgrade_progress: Dict[str, Any] = {"active": False, "percent": 0, "phase": "", "detail": ""}
        self._ensure_layout()

    def _ensure_layout(self) -> None:
        os.makedirs(self.settings_dir, exist_ok=True)
        os.makedirs(self.runtime_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)
        bundled_config = os.path.join(self.plugin_dir, CONFIG_NAME)
        # Old versions stored a sing-box config here; Android Lumine config
        # is enimul format. Replace anything that is not enimul format.
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, encoding="utf-8") as _h:
                    _old = json.load(_h)
                if not (isinstance(_old, dict) and "domain_policies" in _old):
                    os.unlink(self.config_path)
            except Exception:
                os.unlink(self.config_path)
        if not os.path.exists(self.config_path):
            if not os.path.isfile(bundled_config):
                raise RuntimeError("缺少随插件提供的 config.json")
            shutil.copy2(bundled_config, self.config_path)
        if not os.path.isfile(self.binary_path):
            self._download_core()
        if not os.access(self.binary_path, os.X_OK):
            os.chmod(self.binary_path, 0o755)

    def _download_core(self) -> None:
        # Store installs build from source without the bundled binary:
        # fetch the pinned upstream SniShaper CLI release and verify sha256.
        import hashlib, io, tarfile, urllib.request
        url = "https://github.com/SnishaperTeam/SniShaper/releases/download/v1.31.0-beta.2/snishaper-cli-linux-amd64.tar.gz"
        expect = "85350753760831d897ffdceda66b95eea03a98b01c9d7277ebe6f8162e71f009"
        with urllib.request.urlopen(url, timeout=120) as r:
            data = r.read()
        if hashlib.sha256(data).hexdigest() != expect:
            raise RuntimeError("snishaper core sha256 mismatch")
        os.makedirs(os.path.dirname(self.binary_path), exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            member = next(m for m in tf.getmembers() if m.isfile() and os.path.basename(m.name) == "snishaper")
            src = tf.extractfile(member)
            tmp_path = self.binary_path + f".tmp-{os.getpid()}"
            with open(tmp_path, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(tmp_path, 0o755)
            # Rename over the target: replacing a running executable by
            # truncating it in place raises ETXTBSY (Errno 26); rename
            # swaps the directory entry and the old inode keeps running.
            os.replace(tmp_path, self.binary_path)

    def _load_plugin_settings(self) -> Dict[str, Any]:
        try:
            with open(self.plugin_settings_path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return {"autostart": bool(data.get("autostart")),
                        "last_running": bool(data.get("last_running"))}
        except Exception:
            pass
        return {"autostart": False, "last_running": False}

    def _save_plugin_settings(self, **updates: Any) -> Dict[str, Any]:
        settings = self._load_plugin_settings()
        settings.update(updates)
        self._atomic_write_json(self.plugin_settings_path, settings)
        return settings

    def _record_service_state(self, running: bool) -> None:
        # Only explicit user start/stop (and toggling autostart) records
        # state. Internal stops (plugin unload, config update, upgrade)
        # must not overwrite it, or boot restore would never fire.
        try:
            self._save_plugin_settings(last_running=bool(running))
        except Exception as exc:
            decky.logger.error("Could not record service state: %s", exc)

    def _maybe_autostart_sync(self) -> None:
        # Boot / plugin-load restore: only when the toggle is on and the
        # service was running last time. Retries cover network not being
        # up yet right after boot; a manual stop in between (which flips
        # last_running) cancels further attempts. Failure keeps
        # last_running=True so the next boot tries again, and is visible
        # via autostart_note/last_error instead of failing silently.
        for attempt in range(1, 4):
            if self._unloading:
                return
            settings = self._load_plugin_settings()
            if not (settings["autostart"] and settings["last_running"]):
                self.autostart_note = "开机自启：未恢复（开关关或上次已停止）"
                return
            if self._is_running():
                self.autostart_note = "开机自启：服务已在运行"
                return
            self.autostart_note = f"开机自启：正在恢复启动（第{attempt}次）…"
            decky.logger.info("Autostart: restoring Lumine (attempt %s)", attempt)
            try:
                result = self._start_sync()
            except Exception as exc:
                result = {"ok": False, "error": str(exc)}
            if result.get("ok"):
                self.autostart_note = "开机自启：已自动恢复启动"
                decky.logger.info("Autostart: Lumine restored")
                return
            self.last_error = str(result.get("error") or "自动启动失败")
            self.autostart_note = f"开机自启：第{attempt}次恢复失败：{self.last_error}"
            decky.logger.error("Autostart attempt %s failed: %s", attempt, self.last_error)
            if attempt < 3:
                time.sleep(10)
        self.autostart_note += "（下次开机再试，也可手动启动）"

    async def _main(self) -> None:
        self._ensure_layout()
        try:
            self.version = self._get_version()
            self._normalize_current_config()
            self._check_config(self.config_path)
            decky.logger.info("Lumine Decky ready; SniShaper %s", self.version)
        except Exception as exc:
            self.last_error = str(exc)
            decky.logger.error("Lumine Decky initialization failed: %s", exc)
        settings = self._load_plugin_settings()
        if settings["autostart"] and settings["last_running"]:
            self.autostart_note = "开机自启：正在恢复启动…"
            self._autostart_task = asyncio.create_task(
                asyncio.to_thread(self._maybe_autostart_sync))
        elif settings["autostart"]:
            self.autostart_note = "开机自启：开，上次已停止，本次不自动启动"

    async def _unload(self) -> None:
        self._unloading = True
        if self._autostart_task and not self._autostart_task.done():
            self._autostart_task.cancel()
        try:
            await asyncio.to_thread(self._stop_sync)
        except Exception as exc:
            decky.logger.error("Could not stop SniShaper during plugin unload: %s", exc)

    async def _uninstall(self) -> None:
        await self._unload()

    def _get_version(self) -> str:
        result = subprocess.run(
            [self.binary_path, "version"],
            cwd=self.plugin_dir,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "snishaper version check failed").strip())
        return (result.stdout.strip().splitlines() or ["unknown"])[0]

    def _normalize_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        # Android Lumine (enimul) config is authoritative: pass through
        # verbatim, only pin local listen ports. No invented rules.
        if isinstance(config, dict) and "domain_policies" in config and "default_policy" in config:
            result = json.loads(json.dumps(config))
            result["socks5_address"] = "127.0.0.1:14514"
            result["http_address"] = "127.0.0.1:14515"
            return result
        raise ValueError("配置不是安卓 Lumine (enimul) 格式，拒绝使用自创规则")

    def _normalize_current_config(self) -> None:
        with open(self.config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        normalized = self._normalize_config(config)
        self._atomic_write_json(self.config_path, normalized)

    @staticmethod
    def _atomic_write_json(path: str, data: Dict[str, Any]) -> None:
        directory = os.path.dirname(path)
        os.makedirs(directory, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".lumine-", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    def _snishaper_env(self) -> Dict[str, str]:
        env = dict(os.environ)
        env["HOME"] = self.snishaper_home
        return env

    def _snishaper(self, *args: str, timeout: int = 30) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.binary_path, *args], cwd=self.plugin_dir,
            env=self._snishaper_env(), capture_output=True, text=True,
            timeout=timeout, check=False)

    def _prepare_snishaper(self) -> None:
        # SniShaper Linux core: native rules (site_groups) + TUN gateway.
        # Android config is not same format; only its Gateway DoH is
        # carried over as the DNS node, rules stay SniShaper's own.
        base = os.path.join(self.snishaper_home, ".config", "snishaper")
        settings_path = os.path.join(base, "config", "settings.json")
        rules_path = os.path.join(base, "rules", "config.json")
        for cand in (os.path.join(self.plugin_dir, "defaults", "snishaper-settings.json"),
                     os.path.join(self.plugin_dir, "snishaper-settings.json")):
            if os.path.isfile(cand):
                with open(cand, encoding="utf-8") as h:
                    settings = json.load(h)
                break
        else:
            settings = {}
        settings["listen_port"] = "14514"
        settings["auto_enable_sysproxy_on_auto_start"] = False
        settings["auto_enable_proxy_on_auto_start"] = False
        tun = settings.setdefault("tun", {})
        tun.update({"mtu": 9000, "dns_hijack": True, "auto_route": True})
        self._atomic_write_json(settings_path, settings)
        for cand in (os.path.join(self.plugin_dir, "defaults", "snishaper-rules.json"),
                     os.path.join(self.plugin_dir, "snishaper-rules.json")):
            if os.path.isfile(cand):
                with open(cand, encoding="utf-8") as h:
                    rules = json.load(h)
                break
        else:
            raise RuntimeError("缺少随插件提供的 SniShaper 规则")
        try:
            with open(self.config_path, encoding="utf-8") as h:
                android = json.load(h)
            doh = str(android.get("dns", {}).get("addr", "")).strip()
        except Exception:
            doh = ""
        if doh.startswith("https://") and "dns.google" not in doh:
            nodes = rules.setdefault("dns_nodes", [])
            node = {"id": "user-gateway", "name": "Gateway DoH", "url": doh,
                    "ech_enabled": False, "ech_auto_update": False,
                    "quic": False, "enabled": True,
                    "cert_verify": {"mode": "strict_real"}}
            rules["dns_nodes"] = [node] + [n for n in nodes if n.get("id") != "cf-gateway"]
        self._atomic_write_json(rules_path, rules)
        # Core 1.31 portable layout: config/rules live beside the binary
        # (bin/config, bin/rules); write there too or it migrates stale
        # HOME copies / generates upstream defaults (mitm youtube etc).
        bin_dir = os.path.dirname(self.binary_path)
        self._atomic_write_json(os.path.join(bin_dir, "config", "settings.json"), settings)
        self._atomic_write_json(os.path.join(bin_dir, "rules", "config.json"), rules)

    def _check_config(self, path: str) -> None:
        with open(path, encoding="utf-8") as handle:
            cfg = json.load(handle)
        if not (isinstance(cfg, dict) and "domain_policies" in cfg):
            raise ValueError("配置不是安卓 Lumine (enimul) 格式")
        self._prepare_snishaper()

    def _diag(self) -> Dict[str, Any]:
        try:
            r = self._snishaper("diag", timeout=10)
            return json.loads(r.stdout)
        except Exception:
            return {}

    def _is_running(self) -> bool:
        d = self._diag()
        return bool(d.get("service_running") and d.get("tun", {}).get("running"))

    @staticmethod
    def _cap_net_admin_available() -> Optional[bool]:
        try:
            with open("/proc/self/status", "r", encoding="ascii") as handle:
                for line in handle:
                    if line.startswith("CapEff:"):
                        effective = int(line.split()[1], 16)
                        return bool(effective & (1 << 12))
        except (OSError, ValueError, IndexError):
            return None
        return None

    def _check_startup_environment(self) -> None:
        effective_uid = os.geteuid() if hasattr(os, "geteuid") else -1
        if effective_uid != 0:
            raise RuntimeError(
                f"Decky 后端未以 root 运行（EUID={effective_uid}）；请确认 plugin.json 的 flags 包含 root，并重启 Decky Loader。")
        if not os.path.exists("/dev/net/tun"):
            raise RuntimeError("找不到 /dev/net/tun；系统未提供 TUN 设备，无法启动 SniShaper TUN。")
        if self._cap_net_admin_available() is False:
            raise RuntimeError("Decky 后端缺少 CAP_NET_ADMIN，无法创建 TUN 接口。")


    def _ensure_ca_trusted(self) -> str:
        """SniShaper mitm groups (google/wikipedia/...) terminate TLS with
        its own CA; clients reject it until the CA is trusted. Install to
        the system store (core `ca install`, Arch anchors+extract-compat)
        and into browser NSS DBs (Chrome/Chromium/Brave/Firefox, native
        and Flatpak), which do not read the system store. Best-effort:
        failures are reported, never block TUN start."""
        notes = []
        try:
            r = self._snishaper("ca", "install", timeout=60)
            out = (r.stdout + r.stderr).strip()
            notes.append("系统CA:" + ("已装" if r.returncode == 0 else out[-120:]))
        except Exception as exc:
            notes.append(f"系统CA失败:{exc}")
        ca_pem = os.path.join(self.snishaper_home, ".config", "snishaper",
                              "cert", "ca.crt")
        certutil = shutil.which("certutil")
        if not certutil or not os.path.isfile(ca_pem):
            notes.append("浏览器CA:无certutil或CA文件,跳过")
            return "; ".join(notes)
        imported = 0
        for home in sorted(glob.glob("/home/*")):
            if not os.path.isdir(home):
                continue
            try:
                owner = pwd.getpwuid(os.stat(home).st_uid)
            except Exception:
                continue
            db_dirs = [os.path.join(home, ".pki", "nssdb")]
            for app in ("com.google.Chrome", "org.chromium.Chromium",
                        "com.brave.Browser", "com.microsoft.Edge"):
                db_dirs.append(os.path.join(home, ".var", "app", app,
                                            ".pki", "nssdb"))
            for prof_root in (os.path.join(home, ".mozilla", "firefox"),
                              os.path.join(home, ".var", "app",
                                           "org.mozilla.firefox",
                                           ".mozilla", "firefox")):
                db_dirs += [d for d in glob.glob(os.path.join(prof_root, "*"))
                            if os.path.isfile(os.path.join(d, "cert9.db"))]
            for db in db_dirs:
                parent = os.path.dirname(db)
                # Only touch browsers that exist: native ~/.pki always ok
                # to create, Flatpak/Firefox dirs must already be there.
                if ".var" in db and ".pki" in db:
                    if not os.path.isdir(os.path.dirname(parent)):
                        continue
                try:
                    os.makedirs(db, exist_ok=True)
                    if not os.path.isfile(os.path.join(db, "cert9.db")):
                        subprocess.run([certutil, "-N", "-d", f"sql:{db}",
                                        "--empty-password"],
                                       capture_output=True, timeout=15)
                    listed = subprocess.run(
                        [certutil, "-L", "-d", f"sql:{db}", "-n",
                         "SniShaper CA"], capture_output=True, text=True,
                        timeout=15)
                    if listed.returncode != 0:
                        add = subprocess.run(
                            [certutil, "-A", "-d", f"sql:{db}", "-n",
                             "SniShaper CA", "-t", "C,,", "-i", ca_pem],
                            capture_output=True, text=True, timeout=15)
                        if add.returncode == 0:
                            imported += 1
                    for root, dirs, files in os.walk(db):
                        for name in dirs + files:
                            try:
                                os.chown(os.path.join(root, name),
                                         owner.pw_uid, owner.pw_gid)
                            except OSError:
                                pass
                    try:
                        os.chown(db, owner.pw_uid, owner.pw_gid)
                        os.chown(parent, owner.pw_uid, owner.pw_gid)
                    except OSError:
                        pass
                except Exception:
                    continue
        notes.append(f"浏览器CA:新导入{imported}个证书库")
        return "; ".join(notes)

    def _start_sync(self) -> Dict[str, Any]:
        with self._service_lock:
            return self._start_sync_locked()

    def _start_sync_locked(self) -> Dict[str, Any]:
        self._ensure_layout()
        if self._is_running():
            return {"ok": True, "running": True, "message": "Lumine 已在运行"}
        self._check_startup_environment()
        self._normalize_current_config()
        self._check_config(self.config_path)
        ca_note = self._ensure_ca_trusted()
        for args in (("start",), ("proxy", "on"), ("tun", "on")):
            r = self._snishaper(*args, timeout=45)
            out = (r.stdout + r.stderr).strip()
            if "失败" in out or r.returncode != 0:
                self._snishaper("stop", timeout=15)
                self.last_error = out[-1000:] or f"snishaper {' '.join(args)} 失败"
                return {"ok": False, "running": False, "error": self.last_error}
        for _ in range(25):
            if self._is_running():
                break
            time.sleep(0.4)
        if not self._is_running():
            tail = self._read_log_tail()
            self.last_error = tail or "SniShaper TUN 未起来"
            return {"ok": False, "running": False, "error": self.last_error}
        self.last_error = ""
        return {"ok": True, "running": True, "message": f"Lumine 已启动（SniShaper TUN）；{ca_note}"}

    def _stop_sync(self) -> Dict[str, Any]:
        with self._service_lock:
            return self._stop_sync_locked()

    def _core_pids(self) -> List[int]:
        """PIDs still executing our snishaper binary (incl. orphans whose
        daemon outlived `snishaper stop` -- those held bin/snishaper and
        made upgrade fail with Errno 26 Text file busy)."""
        pids: List[int] = []
        try:
            entries = os.listdir("/proc")
        except OSError:
            return pids
        for entry in entries:
            if not entry.isdigit() or int(entry) == os.getpid():
                continue
            try:
                exe = os.readlink(f"/proc/{entry}/exe")
            except OSError:
                continue
            if exe == self.binary_path or exe == self.binary_path + " (deleted)":
                pids.append(int(entry))
        return pids

    def _kill_core_residual(self, timeout: float = 8.0) -> List[int]:
        """SIGTERM then SIGKILL any core process left after `stop`, and
        wait until they are really gone. Returns remaining PIDs."""
        for sig, wait in ((signal.SIGTERM, timeout / 2), (signal.SIGKILL, timeout / 2)):
            pids = self._core_pids()
            if not pids:
                return []
            for pid in pids:
                try:
                    os.kill(pid, sig)
                except OSError:
                    pass
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline:
                if not self._core_pids():
                    return []
                time.sleep(0.2)
        return self._core_pids()

    def _stop_sync_locked(self) -> Dict[str, Any]:
        try:
            self._snishaper("tun", "off", timeout=30)
        except Exception:
            pass
        try:
            self._snishaper("stop", timeout=30)
        except Exception:
            pass
        remaining = self._kill_core_residual()
        if remaining:
            self.last_error = f"SniShaper 进程未停干净（PID {remaining}）"
            return {"ok": False, "running": True, "error": self.last_error}
        return {"ok": True, "running": False, "message": "Lumine 已停止"}

    def _read_log_tail(self, limit: int = 18) -> str:
        try:
            r = self._snishaper("logs", str(limit), timeout=10)
            text = ANSI_ESCAPE_RE.sub("", r.stdout + r.stderr)
            lines = [l for l in text.splitlines() if l.strip()]
            return chr(10).join(lines[-limit:])
        except Exception:
            return ""

    async def get_status(self) -> Dict[str, Any]:
        try:
            self._ensure_layout()
            running = await asyncio.to_thread(self._is_running)
            return {
                "ok": True,
                "running": running,
                "version": self.version or "SniShaper",
                "plugin_version": PLUGIN_VERSION,
                "config_updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(self.config_path))),
                "backend_uid": os.geteuid() if hasattr(os, "geteuid") else None,
                "tun_device_available": os.path.exists("/dev/net/tun"),
                "cap_net_admin": self._cap_net_admin_available(),
                "error": self.last_error,
                "autostart": self._load_plugin_settings()["autostart"],
                "last_running": self._load_plugin_settings()["last_running"],
                "autostart_note": self.autostart_note,
                "upgrade_progress": dict(self.upgrade_progress),
                "log_tail": await asyncio.to_thread(self._read_log_tail),
            }
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "running": False, "version": self.version, "error": self.last_error}

    async def start_vpn(self) -> Dict[str, Any]:
        try:
            result = await asyncio.to_thread(self._start_sync)
            if not result.get("ok"):
                self.last_error = result.get("error", "启动失败")
            self._record_service_state(bool(result.get("ok") and result.get("running")))
            return result
        except Exception as exc:
            self.last_error = str(exc)
            self._record_service_state(False)
            return {"ok": False, "running": False, "error": self.last_error}

    async def stop_vpn(self) -> Dict[str, Any]:
        try:
            result = await asyncio.to_thread(self._stop_sync)
            self.last_error = ""
            self._record_service_state(bool(result.get("running")))
            return result
        except Exception as exc:
            self.last_error = str(exc)
            running = self._is_running()
            self._record_service_state(running)
            return {"ok": False, "running": running, "error": self.last_error}

    async def set_autostart(self, enabled: bool) -> Dict[str, Any]:
        try:
            running = await asyncio.to_thread(self._is_running)
            # Snapshot current state too: enabling while running means
            # next boot restores; enabling while stopped waits for the
            # next manual start to be remembered.
            self._save_plugin_settings(autostart=bool(enabled), last_running=running)
            if enabled:
                message = ("开机自启已开：当前运行中，下次开机自动恢复"
                           if running else
                           "开机自启已开：当前已停止，手动启动后下次开机自动恢复")
            else:
                message = "开机自启已关：开机不再自动启动"
            self.autostart_note = message
            return {"ok": True, "running": running, "message": message}
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "running": self._is_running(), "error": self.last_error}

    @staticmethod
    def _download(url: str, limit: int = 8_000_000, timeout: int = 25,
                  progress=None) -> bytes:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": f"Lumine-Decky/{PLUGIN_VERSION}", "Accept": "application/json, application/octet-stream, */*"},
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout, context=_ssl_context()
            ) as response:
                total = int(response.headers.get("Content-Length") or 0)
                chunks: List[bytes] = []
                done = 0
                while True:
                    chunk = response.read(262144)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    done += len(chunk)
                    if done > limit:
                        raise RuntimeError("下载文件超过大小限制")
                    if progress:
                        progress(done, total)
                data = b"".join(chunks)
        except RuntimeError:
            raise
        except Exception as exc:
            raise RuntimeError(f"HTTPS 请求失败 [{url}]：{exc}") from exc
        return data

    def _set_progress(self, percent: int, phase: str, detail: str = "",
                      active: bool = True) -> None:
        self.upgrade_progress = {"active": active,
                                 "percent": max(0, min(100, int(percent))),
                                 "phase": phase, "detail": detail}

    async def get_upgrade_progress(self) -> Dict[str, Any]:
        return dict(self.upgrade_progress)

    def _download_config_source(self) -> Tuple[bytes, str, List[str]]:
        errors: List[str] = []
        for url in CONFIG_SOURCE_URLS:
            try:
                return self._download(url), url, errors
            except Exception as exc:
                errors.append(f"{url}: {exc}")
        raise RuntimeError(
            "所有 Lumine 配置源均下载失败；HTTPS 证书校验保持开启。\n" + "\n".join(errors)
        )

    @staticmethod
    def _tun_counters() -> Optional[Dict[str, int]]:
        base = "/sys/class/net/tun0/statistics"
        try:
            counters: Dict[str, int] = {}
            for name in ("rx", "tx"):
                with open(os.path.join(base, f"{name}_bytes"), "r", encoding="ascii") as handle:
                    counters[name] = int(handle.read().strip())
            return counters
        except (OSError, ValueError):
            return None

    @staticmethod
    def _verified_probe(url: str, timeout: int = 8) -> str:
        started = time.monotonic()
        request = urllib.request.Request(
            url,
            headers={"User-Agent": f"Lumine-Decky/{PLUGIN_VERSION}"},
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout, context=_ssl_context()
            ) as response:
                response.read(1024)
                return f"HTTP {response.status}；TLS 证书校验通过；{time.monotonic() - started:.1f}s"
        except urllib.error.HTTPError as exc:
            return f"HTTP {exc.code}；TLS 证书校验通过；{time.monotonic() - started:.1f}s"
        except Exception as exc:
            return f"失败：{type(exc).__name__}: {exc}"

    @staticmethod
    def _route_for_ip(address: str) -> str:
        ip_tool = shutil.which("ip")
        if not ip_tool:
            return "ip 命令不可用"
        family = "-6" if ":" in address else "-4"
        try:
            result = subprocess.run(
                [ip_tool, family, "route", "get", address],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            detail = (result.stdout or result.stderr).strip().replace("\n", " ")
            return detail[:220] if detail else f"route get 退出码 {result.returncode}"
        except Exception as exc:
            return f"路由查询失败：{exc}"

    def _query_configured_doh(self, domain: str, record_type: str) -> Tuple[List[str], int]:
        with open(self.config_path, encoding="utf-8") as handle:
            config = json.load(handle)
        addr = str(config.get("dns", {}).get("addr", "")).strip()
        if not addr.startswith("https://"):
            raise RuntimeError("安卓配置中没有 Gateway DoH 地址")
        query = urllib.parse.urlencode({"name": domain, "type": record_type})
        sep = "&" if "?" in addr else "?"
        request = urllib.request.Request(f"{addr}{sep}{query}", headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(request, timeout=8, context=_ssl_context()) as response:
            result = json.loads(response.read(64_000).decode("utf-8"))
        answers = result.get("Answer") or []
        return [str(a.get("data","")) for a in answers if a.get("data")], int(result.get("Status", -1))

    def _predefined_dns_records(self, domain: str) -> List[str]:
        return []

    @staticmethod
    def _probe_https_address(host: str, address: str, path: str, timeout: int = 8) -> str:
        connection = PinnedHTTPSConnection(host, address, timeout=timeout)
        try:
            connection.request(
                "GET",
                path,
                headers={"User-Agent": f"Lumine-Decky/{PLUGIN_VERSION}", "Connection": "close"},
            )
            response = connection.getresponse()
            response.read(512)
            alt_svc = (response.getheader("Alt-Svc") or "none").strip()
            return f"HTTP {response.status}；TLS 证书和主机名校验通过；Alt-Svc={alt_svc[:160]}"
        except Exception as exc:
            return f"失败：{type(exc).__name__}: {exc}"
        finally:
            connection.close()

    def _diagnose_network_sync(self) -> Dict[str, Any]:
        if not self._is_running():
            return {"ok": False, "running": False, "error": "请先启动 Lumine，再运行连接诊断。"}

        lines = ["站点连接对照（HTTPS 证书与主机名校验开启）", f"SniShaper diag：{self._diag()}"]
        tun_state = "未知"
        try:
            with open("/sys/class/net/tun0/operstate", "r", encoding="ascii") as handle:
                tun_state = handle.read().strip()
        except OSError:
            tun_state = "tun0 不存在"
        lines.append(f"tun0：{tun_state}")
        before = self._tun_counters()

        targets = (
            ("Steam 社区", "steamcommunity.com", "/app/850170"),
            ("Steam 静态资源", "community.akamai.steamstatic.com", "/"),
            ("GitHub", "github.com", "/"),
            ("YouTube", "www.youtube.com", "/"),
            ("Wikipedia", "wikipedia.org", "/"),
            ("itdog", "www.itdog.cn", "/"),
        )
        family_specs = (
            ("A / IPv4", "A", socket.AF_INET, 4),
            ("AAAA / IPv6", "AAAA", socket.AF_INET6, 6),
        )
        for label, domain, path in targets:
            lines.append(f"\n[{label}] {domain}")
            predefined = self._predefined_dns_records(domain)
            if predefined:
                lines.append("Lumine 固定 DNS 记录：" + "; ".join(predefined))

            for family_label, record_type, family, ip_version in family_specs:
                system_addresses: List[str] = []
                system_error = ""
                try:
                    system_addresses = sorted(
                        {
                            item[4][0]
                            for item in socket.getaddrinfo(
                                domain, 443, family=family, type=socket.SOCK_STREAM
                            )
                        }
                    )
                except Exception as exc:
                    system_error = f"{type(exc).__name__}: {exc}"
                lines.append(
                    f"{family_label} 系统 DNS：{', '.join(system_addresses) if system_addresses else '无地址'}"
                    + (f"（{system_error}）" if system_error else "")
                )

                gateway_addresses: List[str] = []
                gateway_status = -1
                try:
                    gateway_addresses, gateway_status = self._query_configured_doh(domain, record_type)
                    gateway_text = ", ".join(gateway_addresses) or f"无记录（DNS 状态 {gateway_status}）"
                except Exception as exc:
                    gateway_text = f"查询失败：{type(exc).__name__}: {exc}"
                lines.append(f"{family_label} Gateway DoH：{gateway_text}")

                candidates: Dict[str, List[str]] = {}
                for source, addresses in (("系统", system_addresses), ("Gateway", gateway_addresses)):
                    for address in addresses:
                        try:
                            if ipaddress.ip_address(address.split("%", 1)[0]).version == ip_version:
                                candidates.setdefault(address, []).append(source)
                        except ValueError:
                            continue
                for record in predefined:
                    fields = record.split()
                    if len(fields) >= 5 and fields[-2].upper() == record_type:
                        address = fields[-1]
                        try:
                            if ipaddress.ip_address(address).version == ip_version:
                                candidates.setdefault(address, []).append("Lumine固定规则")
                        except ValueError:
                            pass

                if not candidates:
                    lines.append(f"{family_label} 路由/HTTPS：无可测试地址")
                for address, sources in candidates.items():
                    source_note = "/".join(dict.fromkeys(sources))
                    lines.append(f"{address}（{source_note}）路由：{self._route_for_ip(address)}")
                    lines.append(
                        f"{address}（{source_note}）HTTPS：{self._probe_https_address(domain, address, path)}"
                    )

            try:
                https_answers, https_status = self._query_configured_doh(domain, "HTTPS")
                https_text = "; ".join(https_answers) or f"无记录（DNS 状态 {https_status}）"
                lower_https = https_text.lower()
                ech = "有" if re.search(r"(?:^|\s)ech=", lower_https) else "无"
                h3 = "有" if "h3" in lower_https else "无"
                lines.append(f"HTTPS/SVCB：{https_text}；ECH={ech}，H3={h3}")
            except Exception as exc:
                lines.append(f"HTTPS/SVCB 查询失败：{type(exc).__name__}: {exc}")

        after = self._tun_counters()
        if before and after:
            lines.append(
                f"诊断期间 tun0 流量：TX +{max(0, after['tx'] - before['tx'])} B；"
                f"RX +{max(0, after['rx'] - before['rx'])} B"
            )
        return {"ok": True, "running": True, "message": "\n".join(lines)}

    def _update_sync(self) -> Dict[str, Any]:
        remote_json, config_source, source_errors = self._download_config_source()
        remote_config = json.loads(remote_json.decode("utf-8"))
        if not isinstance(remote_config, dict):
            raise ValueError("远端配置不是 JSON 对象")
        normalized = self._normalize_config(remote_config)
        with open(self.config_path, "rb") as handle:
            old_config = handle.read()
        was_running = self._is_running()
        try:
            if was_running:
                self._stop_sync()
            self._atomic_write_json(self.config_path, normalized)
            self._check_config(self.config_path)
            if was_running:
                r = self._start_sync()
                if not r.get("ok"):
                    raise RuntimeError(r.get("error", "新配置已通过检查，但重启失败"))
            self.last_error = ""
            note = f"；配置镜像失败，已回退到官方源 {config_source}" if source_errors else ""
            return {"ok": True, "running": self._is_running(),
                    "message": "安卓 Lumine 配置已更新（Gateway DoH 已注入 SniShaper）" + ("；服务已重启" if was_running else ""),
                    "note": note}
        except Exception:
            if was_running:
                try: self._stop_sync()
                except Exception: pass
            with open(self.config_path, "wb") as handle:
                handle.write(old_config)
            if was_running:
                try: self._start_sync()
                except Exception as e: self.last_error = f"更新失败，回滚启动也失败：{e}"
            raise


    async def update_config(self) -> Dict[str, Any]:
        try:
            result = await asyncio.to_thread(self._update_sync)
            return result
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "running": self._is_running(), "error": self.last_error}


    @staticmethod
    def _version_tuple(value: str) -> Tuple[int, ...]:
        parts = []
        for chunk in str(value).strip().lstrip("v").split("."):
            digits = "".join(ch for ch in chunk if ch.isdigit())
            parts.append(int(digits) if digits else 0)
        return tuple(parts)

    def _upgrade_plugin_sync(self) -> Dict[str, Any]:
        self._set_progress(5, "检查更新")
        manifest = None
        errors: List[str] = []
        for url in UPDATE_MANIFEST_URLS:
            try:
                candidate = json.loads(
                    self._download(url, limit=100_000, timeout=15).decode("utf-8"))
            except Exception as exc:
                errors.append(f"{url}: {exc}")
                continue
            if not isinstance(candidate, dict):
                errors.append(f"{url}: 清单不是 JSON 对象")
                continue
            if manifest is None or self._version_tuple(
                    str(candidate.get("version", ""))) > self._version_tuple(
                    str(manifest.get("version", ""))):
                manifest = candidate
            # A source already showing a newer release is enough; only
            # keep probing the remaining sources while every answer so
            # far is <= current (a stale mirror cache looks exactly
            # like "already latest").
            if self._version_tuple(str(manifest.get("version", ""))) > \
                    self._version_tuple(PLUGIN_VERSION):
                break
        if not isinstance(manifest, dict):
            raise RuntimeError("检查插件更新失败：\n" + "\n".join(errors))
        latest = str(manifest.get("version", "")).strip()
        if not latest or self._version_tuple(latest) <= self._version_tuple(PLUGIN_VERSION):
            self._set_progress(100, "已是最新版", active=False)
            return {"ok": True, "running": self._is_running(),
                    "message": f"插件已是最新版 v{PLUGIN_VERSION}（清单 v{latest or '?'}）"}
        zip_url = str(manifest.get("zip_url", "")).strip()
        parsed = urllib.parse.urlparse(zip_url)
        if parsed.scheme != "https" or parsed.hostname not in ("gh.anglesya.win", "github.com"):
            raise RuntimeError(f"更新包地址不可信：{zip_url}")
        self._set_progress(10, f"下载 v{latest}")
        def _dl_progress(done: int, total: int) -> None:
            if total > 0:
                self._set_progress(10 + int(60 * done / total), f"下载 v{latest}",
                                   f"{done / 1048576:.1f} / {total / 1048576:.1f} MB")
            else:
                self._set_progress(10, f"下载 v{latest}", f"{done / 1048576:.1f} MB")
        data = self._download(zip_url, limit=80_000_000, timeout=180,
                              progress=_dl_progress)
        self._set_progress(75, "校验并解压更新包")
        expected_sha = str(manifest.get("sha256", "")).strip().lower()
        if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
            raise RuntimeError("更新包 SHA256 校验失败，已放弃升级")
        stage = os.path.join(self.runtime_dir, f"update-stage-{int(time.time())}")
        os.makedirs(stage, exist_ok=True)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                name = info.filename
                if name.endswith("/") or "__pycache__" in name:
                    continue
                target = os.path.normpath(os.path.join(stage, name))
                if not target.startswith(os.path.normpath(stage) + os.sep):
                    raise RuntimeError(f"更新包含非法路径：{name}")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with archive.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                if (info.external_attr >> 16) & 0o111:
                    os.chmod(target, 0o755)
        root = None
        for candidate in (stage, os.path.join(stage, PLUGIN_ID)):
            if os.path.isfile(os.path.join(candidate, "main.py")) and os.path.isfile(
                os.path.join(candidate, "package.json")
            ):
                root = candidate
                break
        if root is None:
            raise RuntimeError("更新包结构不对：找不到 main.py/package.json")
        with open(os.path.join(root, "package.json"), encoding="utf-8") as handle:
            if str(json.load(handle).get("version", "")) != latest:
                raise RuntimeError("更新包版本号与清单不一致，已放弃升级")
        was_running = self._is_running()
        self._set_progress(85, "停止 Lumine 核心")
        # Always stop, even if status says stopped: an orphaned daemon
        # can outlive `snishaper stop` while _is_running() reads False,
        # and it keeps bin/snishaper busy (Errno 26 on upgrade).
        self._stop_sync()
        backup = os.path.join(self.runtime_dir, f"plugin-backup-{PLUGIN_VERSION}")
        if os.path.isdir(backup):
            shutil.rmtree(backup)
        shutil.copytree(self.plugin_dir, backup,
                        ignore=shutil.ignore_patterns("__pycache__"))
        install_files = []
        for dirpath, _dirnames, filenames in os.walk(root):
            rel = os.path.relpath(dirpath, root)
            dest_dir = self.plugin_dir if rel == "." else os.path.join(self.plugin_dir, rel)
            os.makedirs(dest_dir, exist_ok=True)
            for filename in filenames:
                install_files.append((os.path.join(dirpath, filename),
                                      os.path.join(dest_dir, filename)))
        for index, (src_file, dst_file) in enumerate(install_files):
            self._set_progress(90 + int(8 * index / max(1, len(install_files))),
                               "安装新版文件",
                               f"{index + 1}/{len(install_files)} {os.path.basename(dst_file)}")
            # Copy to a temp file in the same directory and rename over
            # the target. Truncating a running executable in place
            # (shutil.copy2) raises Errno 26 Text file busy; rename
            # replaces the directory entry even while the old binary
            # is still executing.
            tmp_file = dst_file + f".lumine-tmp-{os.getpid()}"
            shutil.copy2(src_file, tmp_file)
            if os.access(src_file, os.X_OK):
                os.chmod(tmp_file, 0o755)
            os.replace(tmp_file, dst_file)
        shutil.rmtree(stage, ignore_errors=True)
        self._set_progress(100, "升级完成，正在重启插件", active=False)
        # Restart Decky Loader so the new backend/frontend load; detached
        # because restarting the loader kills this very process.
        subprocess.Popen(
            ["sh", "-c",
             "sleep 2; systemctl restart plugin_loader || systemctl restart decky-loader || true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
        settings = self._load_plugin_settings()
        restore = was_running and settings["autostart"]
        return {"ok": True, "running": False,
                "message": f"已升级到 v{latest}，正在重启插件；"
                           + ("开机自启开着，重启后自动恢复 Lumine" if restore
                              else "重启后请重新启动 Lumine")}

    async def upgrade_plugin(self) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(self._upgrade_plugin_sync)
        except Exception as exc:
            self.last_error = str(exc)
            self._set_progress(self.upgrade_progress.get("percent", 0),
                               "升级失败", str(exc)[:200], active=False)
            return {"ok": False, "running": self._is_running(), "error": self.last_error}


    def _upload_diag(self, message: str) -> str:
        """Best-effort diagnostic upload; never blocks the diagnosis result."""
        redacted = re.sub(r"[A-Za-z0-9-]+\.cloudflare-gateway\.com",
                          "<gateway-redacted>", message)
        payload = json.dumps({"app": PLUGIN_ID, "version": PLUGIN_VERSION,
                              "message": redacted}).encode("utf-8")
        request = urllib.request.Request(
            DIAG_UPLOAD_URL, data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "x-diag-key": DIAG_UPLOAD_KEY,
                     "User-Agent": f"Lumine-Decky/{PLUGIN_VERSION}"})
        try:
            with urllib.request.urlopen(request, timeout=10,
                                        context=_ssl_context()) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
            return f"诊断已自动上传（id {body.get('id', '?')}）"
        except Exception as exc:
            return f"诊断上传失败（不影响上方结果）：{type(exc).__name__}: {exc}"

    async def diagnose_network(self) -> Dict[str, Any]:
        try:
            result = await asyncio.to_thread(self._diagnose_network_sync)
            if result.get("ok") and result.get("message"):
                note = await asyncio.to_thread(self._upload_diag, result["message"])
                result["message"] = result["message"] + "\n\n" + note
            return result
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "running": self._is_running(), "error": self.last_error}
