import { ButtonItem, PanelSection, PanelSectionRow, ToggleField } from "@decky/ui";
import { callable, definePlugin } from "@decky/api";
import { Component, useCallback, useEffect, useState } from "react";
import type { ReactNode } from "react";
import { FaCloud } from "react-icons/fa";

type Status = {
  ok: boolean;
  running: boolean;
  version?: string;
  plugin_version?: string;
  config_updated?: string;
  backend_uid?: number;
  tun_device_available?: boolean;
  cap_net_admin?: boolean | null;
  error?: string;
  autostart?: boolean;
  last_running?: boolean;
  autostart_note?: string;
  log_tail?: string;
};

type ActionResult = {
  ok: boolean;
  message?: string;
  note?: string;
  error?: string;
};

const getStatus = callable<[], Status>("get_status");
const startVpn = callable<[], ActionResult>("start_vpn");
const stopVpn = callable<[], ActionResult>("stop_vpn");
const updateConfig = callable<[], ActionResult>("update_config");
const diagnoseNetwork = callable<[], ActionResult>("diagnose_network");
const upgradePlugin = callable<[], ActionResult>("upgrade_plugin");
const setAutostart = callable<[boolean], ActionResult>("set_autostart");
const getUpgradeProgress = callable<[], UpgradeProgress>("get_upgrade_progress");

type UpgradeProgress = {
  active: boolean;
  percent: number;
  phase: string;
  detail?: string;
};

const textStyle = {
  width: "100%",
  maxWidth: "100%",
  minWidth: 0,
  boxSizing: "border-box" as const,
  lineHeight: 1.5,
  whiteSpace: "pre-wrap" as const,
  overflowWrap: "anywhere" as const,
  wordBreak: "break-word" as const,
};

function Content() {
  const [status, setStatus] = useState<Status>({ ok: false, running: false });
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [progress, setProgress] = useState<UpgradeProgress | null>(null);
  const [upgrading, setUpgrading] = useState(false);

  const refresh = useCallback(async () => {
    try {
      setStatus(await getStatus());
    } catch (error) {
      setStatus({ ok: false, running: false, error: String(error) });
    }
  }, []);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 5000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const runAction = async (action: () => Promise<ActionResult>) => {
    setBusy(true);
    setNotice("");
    try {
      const result = await action();
      setNotice(
        result.ok
          ? (result.message ?? "完成") + (result.note ?? "")
          : (result.error ?? "操作失败"),
      );
      await refresh();
    } catch (error) {
      setNotice(String(error));
    } finally {
      setBusy(false);
    }
  };

  const runUpgrade = async () => {
    setBusy(true);
    setUpgrading(true);
    setNotice("");
    setProgress({ active: true, percent: 0, phase: "检查更新" });
    const timer = window.setInterval(() => {
      getUpgradeProgress()
        .then((value) => setProgress(value))
        .catch(() => undefined);
    }, 500);
    try {
      const result = await upgradePlugin();
      setNotice(
        result.ok
          ? (result.message ?? "完成") + (result.note ?? "")
          : (result.error ?? "操作失败"),
      );
      await refresh();
    } catch (error) {
      setNotice(String(error));
    } finally {
      window.clearInterval(timer);
      try {
        setProgress(await getUpgradeProgress());
      } catch {
        setProgress(null);
      }
      setUpgrading(false);
      setBusy(false);
    }
  };

  return (
    <PanelSection title="Lumine Linux">
      <PanelSectionRow>
        <ButtonItem
          layout="below"
          disabled={busy}
          onClick={() => void runAction(status.running ? stopVpn : startVpn)}
        >
          {busy ? "处理中…" : status.running ? "停止 Lumine" : "启动 Lumine"}
        </ButtonItem>
      </PanelSectionRow>
      <PanelSectionRow>
        <ToggleField
          label="开机自启"
          description="记住上次状态：上次运行中则开机自动启动，手动停止后不再自动"
          checked={!!status.autostart}
          disabled={busy}
          onChange={(checked) => void runAction(() => setAutostart(checked))}
        />
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem
          layout="below"
          disabled={busy}
          onClick={() => void runAction(updateConfig)}
        >
          {busy ? "处理中…" : "更新并检查规则"}
        </ButtonItem>
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem
          layout="below"
          disabled={busy || !status.running}
          onClick={() => void runAction(diagnoseNetwork)}
        >
          {busy ? "处理中…" : "对照诊断（3站点）"}
        </ButtonItem>
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem
          layout="below"
          disabled={busy}
          onClick={() => void runUpgrade()}
        >
          {upgrading
            ? `升级中 ${progress?.percent ?? 0}%`
            : busy
              ? "处理中…"
              : "检查插件更新"}
        </ButtonItem>
      </PanelSectionRow>
      {progress && (upgrading || progress.percent > 0) ? (
        <PanelSectionRow>
          <div style={textStyle}>
            <div
              style={{
                width: "100%",
                height: 10,
                borderRadius: 5,
                background: "rgba(255,255,255,0.15)",
                overflow: "hidden",
              }}
            >
              <div
                style={{
                  width: `${Math.max(0, Math.min(100, progress.percent))}%`,
                  height: "100%",
                  borderRadius: 5,
                  background: "#4caf7d",
                  transition: "width 0.3s ease",
                }}
              />
            </div>
            <div style={{ marginTop: 6 }}>
              {progress.phase} {progress.percent}%
              {progress.detail ? ` · ${progress.detail}` : ""}
            </div>
          </div>
        </PanelSectionRow>
      ) : null}
      <PanelSectionRow>
        <div style={textStyle}>
          <div>
            <b>状态：</b>
            {status.running ? "运行中" : "已停止"}
          </div>
          <div>
            <b>核心：</b>
            {status.version ?? "SniShaper"}
          </div>
          <div>
            <b>插件：</b>v{status.plugin_version ?? "?"}
          </div>
          <div>
            <b>配置：</b>
            {status.config_updated ?? "尚未读取"}
          </div>
          <div>
            <b>后台权限：</b>
            {status.backend_uid === undefined
              ? "未知"
              : status.backend_uid === 0
                ? "root (UID 0)"
                : `UID ${status.backend_uid}`}
          </div>
          <div>
            <b>TUN 设备：</b>
            {status.tun_device_available === undefined
              ? "未知"
              : status.tun_device_available
                ? "可用"
                : "缺失"}
          </div>
          <div>
            <b>NET_ADMIN：</b>
            {status.cap_net_admin === undefined || status.cap_net_admin === null
              ? "未知"
              : status.cap_net_admin
                ? "可用"
                : "缺失"}
          </div>
          <div style={{ marginTop: 8, opacity: 0.8 }}>
            SniShaper Linux 核心 + TUN 网关，规则用其自带站点组；
            更新配置把安卓 Gateway DoH 注入 DNS 节点。
          </div>
          {status.autostart_note ? (
            <div style={{ marginTop: 8, opacity: 0.8 }}>{status.autostart_note}</div>
          ) : null}
          {notice ? <div style={{ marginTop: 8 }}>{notice}</div> : null}
          {status.error ? (
            <div style={{ marginTop: 8, color: "#ff8a8a" }}>{status.error}</div>
          ) : null}
          {status.log_tail && !status.running ? (
            <details style={{ marginTop: 8 }}>
              <summary>最近日志</summary>
              <div
                style={{
                  maxHeight: 180,
                  overflowY: "auto",
                  overflowX: "hidden",
                  whiteSpace: "pre-wrap",
                  overflowWrap: "anywhere",
                  wordBreak: "break-word",
                  fontSize: "0.85em",
                }}
              >
                {status.log_tail}
              </div>
            </details>
          ) : null}
        </div>
      </PanelSectionRow>
    </PanelSection>
  );
}

class ContentErrorBoundary extends Component<
  { children: ReactNode },
  { error: string | null }
> {
  state = { error: null as string | null };

  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error.message : String(error) };
  }

  render() {
    if (this.state.error) {
      return (
        <PanelSection title="Lumine Linux">
          <PanelSectionRow>
            <div style={{ ...textStyle, color: "#ff8a8a" }}>
              <b>Lumine 面板渲染失败</b>
              <pre
                style={{
                  whiteSpace: "pre-wrap",
                  overflowWrap: "anywhere",
                  fontFamily: "inherit",
                }}
              >
                {this.state.error}
              </pre>
            </div>
          </PanelSectionRow>
        </PanelSection>
      );
    }
    return this.props.children;
  }
}

export default definePlugin(() => ({
  name: "Lumine Linux",
  titleView: <>Lumine Linux</>,
  content: (
    <ContentErrorBoundary>
      <Content />
    </ContentErrorBoundary>
  ),
  icon: <FaCloud />,
}));
