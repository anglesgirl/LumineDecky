import asyncio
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
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Dict, List, Optional, Tuple

import decky


PLUGIN_ID = "lumine-decky"
PLUGIN_VERSION = "0.1.16"
UPDATE_MANIFEST_URLS = (
    "https://gh.anglesya.win/anglesgirl/LumineDecky/releases/latest/download/version.json",
    "https://github.com/anglesgirl/LumineDecky/releases/latest/download/version.json",
)
# SNI-blocked names get a decoy ClientHello (tls_spoof) before the real
# one; plain label-boundary fragmentation is reassembled by some DPI.
SPOOF_DOMAIN_SUFFIXES = [
    "steamcommunity.com", "steampowered.com", "steamstatic.com",
    "wikipedia.org", "wikimedia.org",
]
SPOOF_DECOY_SNI = "www.microsoft.com"
DEFAULT_CONFIG_URL = "https://gh.anglesya.win/anglesgirl/config/raw/main/config.json"
UPSTREAM_CONFIG_URL = "https://raw.githubusercontent.com/anglesgirl/config/main/config.json"
CONFIG_SOURCE_URLS = (DEFAULT_CONFIG_URL, UPSTREAM_CONFIG_URL)
GEOIP_RULE_URL = "https://gh.anglesya.win/SagerNet/sing-geoip/raw/rule-set/geoip-cn.srs"
GEOIP_TAG = "lumine-geoip-cn"
DIAG_UPLOAD_URL = "https://diag.anglesgirl.eu.org/v1/diag"
# Upload-only key: lets the plugin post diagnostics, cannot read them back.
DIAG_UPLOAD_KEY = "dda7b0d3d8db99dabcf967c41ea7d37f"

CONFIG_NAME = "config.json"
GEOIP_NAME = "geoip-cn.srs"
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
        self.geoip_path = os.path.join(self.settings_dir, GEOIP_NAME)
        self.pid_path = os.path.join(self.runtime_dir, "sing-box.pid")
        self.log_path = os.path.join(self.log_dir, "sing-box.log")
        self.binary_path = os.path.join(self.plugin_dir, "bin", "sing-box")
        self.enimul_path = os.path.join(self.plugin_dir, "bin", "enimul")
        self.enimul_pid_path = os.path.join(self.runtime_dir, "enimul.pid")
        self.enimul_process: Optional[subprocess.Popen] = None
        self.tun_config_path = os.path.join(self.runtime_dir, "tun.json")
        self.process: Optional[subprocess.Popen] = None
        self.version = "unknown"
        self.last_error = ""
        self._ensure_layout()

    def _ensure_layout(self) -> None:
        os.makedirs(self.settings_dir, exist_ok=True)
        os.makedirs(self.runtime_dir, exist_ok=True)
        os.makedirs(self.log_dir, exist_ok=True)
        bundled_config = os.path.join(self.plugin_dir, CONFIG_NAME)
        bundled_geoip = next(
            (c for c in (os.path.join(self.plugin_dir, "defaults", GEOIP_NAME),
                         os.path.join(self.plugin_dir, GEOIP_NAME)) if os.path.isfile(c)),
            os.path.join(self.plugin_dir, "defaults", GEOIP_NAME),
        )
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
        if not os.path.exists(self.geoip_path) and os.path.isfile(bundled_geoip):
            shutil.copy2(bundled_geoip, self.geoip_path)
        if not os.path.isfile(self.binary_path):
            raise RuntimeError("找不到插件内的 sing-box 可执行文件")
        if not os.access(self.binary_path, os.X_OK):
            os.chmod(self.binary_path, 0o755)
        if os.path.isfile(self.enimul_path) and not os.access(self.enimul_path, os.X_OK):
            os.chmod(self.enimul_path, 0o755)

    async def _main(self) -> None:
        self._ensure_layout()
        try:
            self.version = self._get_version()
            self._normalize_current_config()
            self._check_config(self.config_path)
            decky.logger.info("Lumine Decky ready; sing-box %s", self.version)
        except Exception as exc:
            self.last_error = str(exc)
            decky.logger.error("Lumine Decky initialization failed: %s", exc)

    async def _unload(self) -> None:
        try:
            await asyncio.to_thread(self._stop_sync)
        except Exception as exc:
            decky.logger.error("Could not stop sing-box during plugin unload: %s", exc)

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
            raise RuntimeError((result.stderr or result.stdout or "sing-box version check failed").strip())
        return (result.stdout.strip().splitlines() or ["unknown"])[0]

    def _normalize_config(self, config: Dict[str, Any], geoip_path: Optional[str] = None) -> Dict[str, Any]:
        # Android Lumine (enimul) config is authoritative: pass through
        # verbatim, only pin local listen ports. No invented rules.
        if isinstance(config, dict) and "domain_policies" in config and "default_policy" in config:
            result = json.loads(json.dumps(config))
            result["socks5_address"] = "127.0.0.1:14514"
            result["http_address"] = "127.0.0.1:14515"
            return result
        raise ValueError("配置不是安卓 Lumine (enimul) 格式，拒绝使用自创规则")

        result = json.loads(json.dumps(config))
        dns = result.setdefault("dns", {})
        if not isinstance(dns, dict):
            raise ValueError("配置中的 dns 必须是对象")
        dns_rules = dns.setdefault("rules", [])
        if not isinstance(dns_rules, list):
            raise ValueError("配置中的 dns.rules 必须是数组")
        for dns_rule in dns_rules:
            if not isinstance(dns_rule, dict):
                continue
            # Migrate old server/strategy DNS rules to sing-box 1.14 route actions.
            # Legacy per-rule strategy is incompatible with query_type and is deprecated.
            if "strategy" in dns_rule:
                dns_rule.pop("strategy", None)
            if dns_rule.get("server") and not dns_rule.get("action"):
                dns_rule["action"] = "route"
            if dns_rule.get("action") == "predefined" and "query_type" not in dns_rule:
                answer_types = set()
                for record in dns_rule.get("answer", []):
                    fields = str(record).split()
                    if len(fields) >= 5:
                        answer_types.add(fields[-2].upper())
                # Static A overrides must not swallow AAAA requests; those fall through
                # to Gateway DoH and can use IPv6 when the domain publishes an AAAA.
                if answer_types == {"A"}:
                    dns_rule["query_type"] = ["A"]

        servers = dns.setdefault("servers", [])
        if isinstance(servers, list):
            if not any(isinstance(x, dict) and x.get("tag") == "bootstrap-doh" for x in servers):
                servers.append({
                    "type": "https", "tag": "bootstrap-doh", "server": "223.5.5.5",
                    "server_port": 443, "path": "/dns-query",
                    "tls": {"enabled": True, "server_name": "dns.alidns.com"},
                })
            for srv in servers:
                if isinstance(srv, dict) and srv.get("type") == "https" and srv.get("tag") != "bootstrap-doh":
                    srv["domain_resolver"] = "bootstrap-doh"
        route = result.setdefault("route", {})
        if not isinstance(route, dict):
            raise ValueError("配置中的 route 必须是对象")

        rule_sets = route.setdefault("rule_set", [])
        if not isinstance(rule_sets, list):
            raise ValueError("配置中的 route.rule_set 必须是数组")
        rule_sets[:] = [item for item in rule_sets if item.get("tag") != GEOIP_TAG]
        effective_geoip = geoip_path or self.geoip_path
        have_geoip = os.path.isfile(effective_geoip)
        if have_geoip:
            rule_sets.append(
                {
                    "type": "local",
                    "tag": GEOIP_TAG,
                    "format": "binary",
                    "path": effective_geoip,
                }
            )

        rules = route.setdefault("rules", [])
        if not isinstance(rules, list):
            raise ValueError("配置中的 route.rules 必须是数组")
        # A .cn name is not proof that its destination IP is in Mainland China.
        # Mainland direct routing is handled by the GeoIP rule-set below.
        for rule in rules:
            if (
                isinstance(rule, dict)
                and rule.get("action") == "route"
                and rule.get("outbound") == "direct"
                and isinstance(rule.get("domain_suffix"), list)
            ):
                rule["domain_suffix"] = [suffix for suffix in rule["domain_suffix"] if suffix != ".cn"]
                if not rule["domain_suffix"]:
                    rule.pop("domain_suffix", None)
        rules[:] = [
            rule
            for rule in rules
            if not (
                isinstance(rule, dict)
                and rule.get("rule_set") in ([GEOIP_TAG], GEOIP_TAG)
                and rule.get("action") == "route"
                and rule.get("outbound") == "direct"
            )
        ]
        # Reject rules remain first; Mainland-China destination IPs are direct
        # before either UDP/443 handling or the general TCP TLS fallback.
        insert_at = 0
        while insert_at < len(rules) and isinstance(rules[insert_at], dict) and rules[insert_at].get("action") == "reject":
            insert_at += 1

        geoip_rule = {"rule_set": [GEOIP_TAG], "action": "route", "outbound": "direct"}
        if have_geoip:
            rules.insert(insert_at, geoip_rule)

        # Replace any old domain-scoped fragment rules with one global fallback.
        # sing-box route rules cannot inspect HTTPS/SVCB ECH or negotiated ALPN;
        # this is therefore TCP-wide, while the TLS option itself only fragments
        # TLS handshakes. Applications still negotiate ECH and H3 themselves.
        rules[:] = [
            rule
            for rule in rules
            if not (
                isinstance(rule, dict)
                and (
                    "tls_fragment" in rule
                    or "tls_record_fragment" in rule
                    or "tls_spoof" in rule
                    or rule.get("action") == "sniff"
                )
            )
        ]
        # Sniff first so domain rules (and the spoof rule below) can see the
        # SNI even when the app connected to a bare IP. Without sniff the
        # geoip-cn final rule can also swallow a foreign CDN address that
        # the database classifies as CN, before fragmentation ever applies.
        rules.insert(insert_at, {"network": ["tcp"], "action": "sniff"})
        rules.insert(
            insert_at + 1,
            {
                "network": ["tcp"],
                "domain_suffix": list(SPOOF_DOMAIN_SUFFIXES),
                "action": "route-options",
                "tls_fragment": True,
                "tls_spoof": SPOOF_DECOY_SNI,
                "tls_spoof_method": "wrong-sequence",
            },
        )
        insert_at += 2

        quic_rule = next(
            (
                rule
                for rule in rules
                if isinstance(rule, dict)
                and rule.get("action") == "route"
                and rule.get("outbound") == "direct"
                and "udp" in (rule.get("network") if isinstance(rule.get("network"), list) else [rule.get("network")])
                and 443 in (rule.get("port") if isinstance(rule.get("port"), list) else [rule.get("port")])
            ),
            None,
        )
        if quic_rule is not None:
            rules.remove(quic_rule)
        else:
            quic_rule = {"network": ["udp"], "port": [443], "action": "route", "outbound": "direct"}

        geoip_index = rules.index(geoip_rule) if have_geoip else insert_at - 1
        rules.insert(geoip_index + 1, quic_rule)
        rules.insert(
            geoip_index + 2,
            {
                "network": ["tcp"],
                "action": "route-options",
                "tls_fragment": True,
            },
        )

        route.setdefault("final", "direct")
        route.setdefault("auto_detect_interface", True)
        return result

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

    def _tun_config(self) -> Dict[str, Any]:
        # sing-box only moves TUN traffic into enimul SOCKS; all policy
        # (DNS, fragmentation, domain/ip policies) is enimul/Android config.
        return {
            "log": {"level": "info"},
            "dns": {"servers": [{"type": "udp", "tag": "dns-out", "server": "223.5.5.5", "detour": "enimul"}],
                    "final": "dns-out", "strategy": "prefer_ipv4"},
            "inbounds": [{"type": "tun", "tag": "tun-in", "interface_name": "tun0",
                          "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
                          "auto_route": True, "strict_route": True, "stack": "mixed"}],
            "outbounds": [
                {"type": "socks", "tag": "enimul", "server": "127.0.0.1", "server_port": 14514, "version": "5"},
                {"type": "direct", "tag": "direct"},
            ],
            "route": {"rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "action": "route", "outbound": "direct"},
            ], "final": "enimul", "auto_detect_interface": True},
        }

    def _check_config(self, path: str) -> None:
        with open(path, encoding="utf-8") as handle:
            cfg = json.load(handle)
        if not (isinstance(cfg, dict) and "domain_policies" in cfg):
            raise ValueError("配置不是安卓 Lumine (enimul) 格式")
        self._atomic_write_json(self.tun_config_path, self._tun_config())
        path = self.tun_config_path
        result = subprocess.run(
            [self.binary_path, "check", "-c", path],
            cwd=self.plugin_dir,
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "sing-box config check failed").strip()
            raise RuntimeError(detail[-3000:])

    def _pid_is_ours(self, pid: int) -> bool:
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                command_line = handle.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            return self.binary_path in command_line and (self.config_path in command_line or self.tun_config_path in command_line)
        except (OSError, ValueError):
            return False

    def _active_pid(self) -> Optional[int]:
        if self.process is not None and self.process.poll() is None:
            return self.process.pid
        try:
            with open(self.pid_path, "r", encoding="ascii") as handle:
                pid = int(handle.read().strip())
            os.kill(pid, 0)
            if self._pid_is_ours(pid):
                return pid
        except (OSError, ValueError):
            pass
        try:
            os.unlink(self.pid_path)
        except OSError:
            pass
        return None

    def _is_running(self) -> bool:
        return self._active_pid() is not None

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
                f"Decky 后端未以 root 运行（EUID={effective_uid}）；请确认 plugin.json 的 flags 包含 root，并重启 Decky Loader。"
            )

        tun_device = "/dev/net/tun"
        if not os.path.exists(tun_device):
            raise RuntimeError("找不到 /dev/net/tun；系统未提供 TUN 设备，无法启动 sing-box。")
        if not os.access(tun_device, os.R_OK | os.W_OK):
            raise RuntimeError("Decky 后端无法读写 /dev/net/tun；检查设备权限。")

        cap_net_admin = self._cap_net_admin_available()
        if cap_net_admin is False:
            raise RuntimeError("Decky 后端缺少 CAP_NET_ADMIN，无法通过 TUNSETIFF 创建 TUN 接口。")

    def _start_sync(self) -> Dict[str, Any]:
        self._ensure_layout()
        if self._is_running():
            return {"ok": True, "running": True, "message": "Lumine 已在运行"}
        self._check_startup_environment()
        self._normalize_current_config()
        self._check_config(self.config_path)

        # Start enimul (Android Lumine core) first, wait for its SOCKS port.
        if not os.path.isfile(self.enimul_path):
            return {"ok": False, "running": False, "error": "找不到插件内的 enimul 可执行文件"}
        elog = open(os.path.join(self.log_dir, "enimul.log"), "ab", buffering=0)
        try:
            self.enimul_process = subprocess.Popen(
                [self.enimul_path, "-c", self.config_path],
                cwd=self.plugin_dir, stdin=subprocess.DEVNULL,
                stdout=elog, stderr=subprocess.STDOUT,
                start_new_session=True, close_fds=True)
        finally:
            elog.close()
        for _ in range(50):
            if self.enimul_process.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", 14514), 0.3):
                    break
            except OSError:
                time.sleep(0.2)
        if self.enimul_process.poll() is not None:
            self.enimul_process = None
            return {"ok": False, "running": False, "error": "enimul 启动后立即退出，查 enimul.log"}
        with open(self.enimul_pid_path, "w", encoding="ascii") as handle:
            handle.write(str(self.enimul_process.pid))
        log_handle = open(self.log_path, "ab", buffering=0)
        try:
            self.process = subprocess.Popen(
                [self.binary_path, "run", "-c", self.tun_config_path],
                cwd=self.plugin_dir,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        finally:
            log_handle.close()

        for _ in range(25):
            if self.process.poll() is not None:
                break
            if os.path.exists("/sys/class/net/tun0"):
                break
            time.sleep(0.2)
        if self.process.poll() is not None:
            tail = self._read_log_tail()
            self.process = None
            self.last_error = tail or "sing-box 启动后立即退出"
            return {"ok": False, "running": False, "error": self.last_error}

        with open(self.pid_path, "w", encoding="ascii") as handle:
            handle.write(str(self.process.pid))
        self.last_error = ""
        return {"ok": True, "running": True, "message": "Lumine 已启动"}

    def _stop_enimul(self) -> None:
        pid = None
        if self.enimul_process is not None and self.enimul_process.poll() is None:
            pid = self.enimul_process.pid
        else:
            try:
                with open(self.enimul_pid_path, encoding="ascii") as handle:
                    pid = int(handle.read().strip())
                with open(f"/proc/{pid}/cmdline", "rb") as handle:
                    if self.enimul_path not in handle.read().decode("utf-8", "replace"):
                        pid = None
            except (OSError, ValueError):
                pid = None
        if pid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                try: os.kill(pid, signal.SIGTERM)
                except ProcessLookupError: pass
        self.enimul_process = None
        try: os.unlink(self.enimul_pid_path)
        except OSError: pass

    def _stop_sync(self) -> Dict[str, Any]:
        pid = self._active_pid()
        if pid is None:
            self.process = None
            self._stop_enimul()
            return {"ok": True, "running": False, "message": "Lumine 已停止"}

        try:
            if self.process is not None and self.process.pid == pid:
                os.killpg(pid, signal.SIGTERM)
            else:
                os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

        deadline = time.time() + 10
        while time.time() < deadline:
            if self.process is not None and self.process.pid == pid:
                if self.process.poll() is not None:
                    break
            elif not self._pid_is_ours(pid):
                break
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.2)

        try:
            if self.process is not None and self.process.pid == pid:
                still_running = self.process.poll() is None
            else:
                os.kill(pid, 0)
                still_running = self._pid_is_ours(pid)
        except ProcessLookupError:
            still_running = False
        if still_running:
            try:
                if self.process is not None and self.process.pid == pid:
                    os.killpg(pid, signal.SIGKILL)
                elif self._pid_is_ours(pid):
                    os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        self.process = None
        self._stop_enimul()
        try:
            os.unlink(self.pid_path)
        except OSError:
            pass
        return {"ok": True, "running": False, "message": "Lumine 已停止"}

    def _read_log_tail(self, limit: int = 18) -> str:
        try:
            with open(self.log_path, "rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                handle.seek(max(0, size - 12_000))
                text = handle.read().decode("utf-8", "replace")
            text = ANSI_ESCAPE_RE.sub("", text)
            lines = [line for line in text.splitlines() if line.strip()]
            return "\n".join(lines[-limit:])
        except OSError:
            return ""

    async def get_status(self) -> Dict[str, Any]:
        try:
            self._ensure_layout()
            running = await asyncio.to_thread(self._is_running)
            return {
                "ok": True,
                "running": running,
                "version": self.version or "sing-box 1.14.10",
                "plugin_version": PLUGIN_VERSION,
                "config_updated": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(os.path.getmtime(self.config_path))),
                "backend_uid": os.geteuid() if hasattr(os, "geteuid") else None,
                "tun_device_available": os.path.exists("/dev/net/tun"),
                "cap_net_admin": self._cap_net_admin_available(),
                "error": self.last_error,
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
            return result
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "running": False, "error": self.last_error}

    async def stop_vpn(self) -> Dict[str, Any]:
        try:
            result = await asyncio.to_thread(self._stop_sync)
            self.last_error = ""
            return result
        except Exception as exc:
            self.last_error = str(exc)
            return {"ok": False, "running": self._is_running(), "error": self.last_error}

    @staticmethod
    def _download(url: str, limit: int = 8_000_000, timeout: int = 25) -> bytes:
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "Lumine-Decky/0.1.16", "Accept": "application/json, application/octet-stream, */*"},
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout, context=_ssl_context()
            ) as response:
                data = response.read(limit + 1)
        except Exception as exc:
            raise RuntimeError(f"HTTPS 请求失败 [{url}]：{exc}") from exc
        if len(data) > limit:
            raise RuntimeError("下载文件超过大小限制")
        return data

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
            headers={"User-Agent": "Lumine-Decky/0.1.16"},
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
        with open(self.config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        servers = config.get("dns", {}).get("servers", [])
        server = next(
            (item for item in servers if item.get("type") == "https" and item.get("tag") == "gateway-doh"),
            None,
        )
        if not server:
            raise RuntimeError("配置中没有 gateway-doh HTTPS DNS")
        host = server["server"]
        port = int(server.get("server_port", 443))
        path = server.get("path", "/dns-query")
        query = urllib.parse.urlencode({"name": domain, "type": record_type})
        url = f"https://{host}:{port}{path}?{query}"
        request = urllib.request.Request(url, headers={"Accept": "application/dns-json"})
        with urllib.request.urlopen(
            request, timeout=8, context=_ssl_context()
        ) as response:
            result = json.loads(response.read(64_000).decode("utf-8"))
        answers = result.get("Answer") or []
        values = [str(answer.get("data", "")) for answer in answers if answer.get("data")]
        return values, int(result.get("Status", -1))

    def _predefined_dns_records(self, domain: str) -> List[str]:
        with open(self.config_path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
        for rule in config.get("dns", {}).get("rules", []):
            if not isinstance(rule, dict) or rule.get("action") != "predefined":
                continue
            for suffix in rule.get("domain_suffix", []):
                suffix = str(suffix).lstrip(".").lower()
                candidate = domain.lower()
                if candidate == suffix or candidate.endswith("." + suffix):
                    return [str(record) for record in rule.get("answer", [])]
        return []

    @staticmethod
    def _probe_https_address(host: str, address: str, path: str, timeout: int = 8) -> str:
        connection = PinnedHTTPSConnection(host, address, timeout=timeout)
        try:
            connection.request(
                "GET",
                path,
                headers={"User-Agent": "Lumine-Decky/0.1.16", "Connection": "close"},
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

        lines = ["站点连接对照（HTTPS 证书与主机名校验开启）"]
        try:
            with open(self.config_path, "r", encoding="utf-8") as handle:
                config = json.load(handle)
            outbound_types = sorted({item.get("type", "unknown") for item in config.get("outbounds", [])})
            if outbound_types == ["direct"]:
                lines.append("出站：仅 direct；不经过代理。")
            else:
                lines.append("出站类型：" + (", ".join(outbound_types) or "未配置"))
        except Exception as exc:
            lines.append(f"配置读取失败：{exc}")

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

        geoip_data: Optional[bytes] = None
        geoip_note = ""
        try:
            geoip_data = self._download(GEOIP_RULE_URL, limit=2_000_000)
            if not geoip_data:
                raise RuntimeError("GeoIP 规则文件为空")
        except Exception as exc:
            geoip_note = f"；GeoIP 更新失败，继续使用已安装版本：{exc}"

        with open(self.config_path, "rb") as handle:
            old_config = handle.read()
        old_geoip = b""
        if os.path.exists(self.geoip_path):
            with open(self.geoip_path, "rb") as handle:
                old_geoip = handle.read()
        was_running = self._is_running()
        stage_geoip_path = self.geoip_path
        stage_geoip_temp: Optional[str] = None
        stage_config_temp: Optional[str] = None
        try:
            if geoip_data is not None:
                fd, stage_geoip_temp = tempfile.mkstemp(prefix=".lumine-geoip-", dir=self.settings_dir)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(geoip_data)
                    handle.flush()
                    os.fsync(handle.fileno())
                stage_geoip_path = stage_geoip_temp

            normalized = self._normalize_config(remote_config, stage_geoip_path)
            fd, stage_config_temp = tempfile.mkstemp(prefix=".lumine-config-", suffix=".json", dir=self.settings_dir)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(normalized, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            self._check_config(stage_config_temp)

            if was_running:
                self._stop_sync()
            if geoip_data is not None and stage_geoip_temp:
                os.replace(stage_geoip_temp, self.geoip_path)
                stage_geoip_temp = None

            final_config = self._normalize_config(remote_config, self.geoip_path)
            self._atomic_write_json(self.config_path, final_config)
            self._check_config(self.config_path)

            if was_running:
                start_result = self._start_sync()
                if not start_result.get("ok"):
                    raise RuntimeError(start_result.get("error", "新配置已通过检查，但重启失败"))

            self.last_error = ""
            source_note = ""
            if source_errors:
                source_note = f"；配置镜像失败，已回退到官方源 {config_source}（{source_errors[0]}）"
            return {
                "ok": True,
                "running": self._is_running(),
                "message": "安卓 Lumine 配置已更新" + ("；运行中的服务已重启" if was_running else ""),
                "geoip_updated": geoip_data is not None,
                "note": source_note + geoip_note,
            }
        except Exception:
            if was_running:
                try:
                    self._stop_sync()
                except Exception:
                    pass
            with open(self.config_path, "wb") as handle:
                handle.write(old_config)
            if old_geoip:
                with open(self.geoip_path, "wb") as handle:
                    handle.write(old_geoip)
            if was_running:
                try:
                    self._start_sync()
                except Exception as rollback_exc:
                    self.last_error = f"更新失败，回滚启动也失败：{rollback_exc}"
            raise
        finally:
            for path in (stage_geoip_temp, stage_config_temp):
                if path and os.path.exists(path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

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
        manifest = None
        errors: List[str] = []
        for url in UPDATE_MANIFEST_URLS:
            try:
                manifest = json.loads(self._download(url, limit=100_000, timeout=20).decode("utf-8"))
                break
            except Exception as exc:
                errors.append(f"{url}: {exc}")
        if not isinstance(manifest, dict):
            raise RuntimeError("检查插件更新失败：\n" + "\n".join(errors))
        latest = str(manifest.get("version", "")).strip()
        if not latest or self._version_tuple(latest) <= self._version_tuple(PLUGIN_VERSION):
            return {"ok": True, "running": self._is_running(),
                    "message": f"插件已是最新版 v{PLUGIN_VERSION}"}
        zip_url = str(manifest.get("zip_url", "")).strip()
        parsed = urllib.parse.urlparse(zip_url)
        if parsed.scheme != "https" or parsed.hostname not in ("gh.anglesya.win", "github.com"):
            raise RuntimeError(f"更新包地址不可信：{zip_url}")
        data = self._download(zip_url, limit=80_000_000, timeout=180)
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
        if was_running:
            self._stop_sync()
        backup = os.path.join(self.runtime_dir, f"plugin-backup-{PLUGIN_VERSION}")
        if os.path.isdir(backup):
            shutil.rmtree(backup)
        shutil.copytree(self.plugin_dir, backup,
                        ignore=shutil.ignore_patterns("__pycache__"))
        for dirpath, _dirnames, filenames in os.walk(root):
            rel = os.path.relpath(dirpath, root)
            dest_dir = self.plugin_dir if rel == "." else os.path.join(self.plugin_dir, rel)
            os.makedirs(dest_dir, exist_ok=True)
            for filename in filenames:
                src_file = os.path.join(dirpath, filename)
                dst_file = os.path.join(dest_dir, filename)
                shutil.copy2(src_file, dst_file)
                if os.access(src_file, os.X_OK):
                    os.chmod(dst_file, 0o755)
        shutil.rmtree(stage, ignore_errors=True)
        # Restart Decky Loader so the new backend/frontend load; detached
        # because restarting the loader kills this very process.
        subprocess.Popen(
            ["sh", "-c",
             "sleep 2; systemctl restart plugin_loader || systemctl restart decky-loader || true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
        return {"ok": True, "running": False,
                "message": f"已升级到 v{latest}，正在重启插件；重启后请重新启动 Lumine"}

    async def upgrade_plugin(self) -> Dict[str, Any]:
        try:
            return await asyncio.to_thread(self._upgrade_plugin_sync)
        except Exception as exc:
            self.last_error = str(exc)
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
