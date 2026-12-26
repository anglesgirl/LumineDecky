# Lumine Linux — Decky 插件

这是面向 [anglesgirl/lumine-linux](https://github.com/anglesgirl/lumine-linux) 配置的 Steam Deck Decky 控制插件：在游戏模式中启动/停止 SniShaper Linux 核心 TUN 网关，并可更新配置和查看连接诊断。v0.1.17 起去掉 sing-box 转发与 enimul，单核心 SniShaper CLI（自带站点组规则）；安卓 Lumine 配置更新时只把 Gateway DoH 注入其 DNS 节点。

## 路由与 DNS

- 按目的 IP 的 `geoip-cn` 规则优先直连中国大陆 IP；不再仅因域名以 `.cn` 结尾就直连可能位于海外的 CDN 地址。
- 保留现有 Cloudflare Gateway DoH 和 DNS 记录。静态 `predefined` A 记录只应答 A 查询；AAAA 与 HTTPS/SVCB 查询继续走 Gateway DoH。
- 大陆 IP 直连之后，UDP/443 直连，为应用使用 QUIC/HTTP/3（H3）保留路径。是否协商 H3 仍由应用和目标服务决定。
- 随后配置一个不按域名过滤的 TCP TLS 分片回退，覆盖所有非大陆 TCP TLS 握手；不再局限于 Steam、Wikipedia 或 itdog 的名单。该分片规则不会匹配 UDP/443。
- 配置只有 `direct` 出站，没有代理节点；分片不能代替代理，也不保证目标网络允许直连。

## ECH / H3 动态选择的技术边界

用户期望的顺序是“有 ECH 走 ECH，有 H3 走 H3，两者都没有才分片”。sing-box 1.14.10 的路由规则可以按网络类型、端口、IP、域名和嗅探到的协议匹配，但不能把 DNS HTTPS/SVCB 记录里的 ECH 参数、应用最终协商的 ALPN，或“应用是否已回退到 TCP”作为路由条件。DNS 规则能检查 DNS 响应，但不能把 ECH/H3 结果传给路由规则来条件性开关 TLS 分片。

因此 v0.1.10 实施 sing-box 当前可支持的全局近似策略：保留 HTTPS/SVCB 响应供应用自行发现和协商 ECH；保留 UDP/443 供应用自行选择 H3；对其余非大陆 TCP TLS 握手应用通用分片选项。它不是严格的能力感知回退：如果应用对支持 ECH 的站点使用 TCP TLS，分片选项仍可能同时作用于该握手。要做到“仅当该目标没有 ECH 且应用没有使用 H3 才分片”，需要具备这类能力感知策略的应用或中间层，sing-box 1.14.10 路由规则本身无法实现。

参考： [sing-box 路由规则字段](https://sing-box.sagernet.org/configuration/route/rule/)、[路由动作与 TLS 分片](https://sing-box.sagernet.org/configuration/route/rule_action/)、[TLS 配置](https://sing-box.sagernet.org/configuration/shared/tls/)、[DNS 规则动作](https://sing-box.sagernet.org/configuration/dns/rule_action/)。

插件保持 TLS 证书校验开启；诊断里的固定 IP HTTPS 测试也保留系统证书库、原域名 SNI 与主机名验证。

## 功能

- 启动、停止、查看状态和最近日志；“开机自启”开关默认关，打开后记住上次状态：上次运行中则开机/插件加载时自动恢复启动，手动停止后下次开机不再自动启动。
- 更新配置时先校验；若运行中则校验通过后重启，启动失败会回滚旧配置。
- 更新配置源先试现有镜像，失败后回退官方原始配置源；两个源均使用系统信任库进行严格 HTTPS 证书校验。
- “对照诊断（3站点）”检查 Steam Community（含静态资源）、Wikipedia、`www.itdog.cn` 的系统 DNS 与 Gateway DoH A/AAAA/HTTPS 记录；逐个地址输出路由查询和保留 SNI/主机名校验的 HTTPS 结果，并显示 Alt-Svc、ECH/H3 线索。

插件后端以 root 运行，这是创建 TUN 接口和调整系统路由所需的权限。请只安装信任的插件包和配置源。

## Steam Deck 本地安装

1. 把 `LumineDecky-v0.1.10.zip` 复制到设备的 `~/Downloads/`，可用 U 盘或局域网传输。
2. 切到桌面模式，打开 Konsole，执行：

```bash
cd ~/Downloads
unzip -o LumineDecky-v0.1.10.zip -d /tmp/lumine-decky-install
sudo systemctl stop plugin_loader
sudo rm -rf /home/deck/homebrew/plugins/lumine-decky
sudo mkdir -p /home/deck/homebrew/plugins
sudo cp -a /tmp/lumine-decky-install/lumine-decky /home/deck/homebrew/plugins/lumine-decky
sudo chown -R deck:deck /home/deck/homebrew/plugins/lumine-decky
sudo systemctl start plugin_loader
```

3. 返回游戏模式，打开快捷菜单中的 Decky 图标，进入 **Lumine Linux**。首次点击“启动 Lumine”会启用 TUN 和系统路由；“更新并检查规则”会更新配置和 GeoIP 规则；“对照诊断（3站点）”会输出设备上的分站点、分地址族 DNS、路由和严格 TLS/HTTP 结果。

如果 Decky Loader 服务名称不是 `plugin_loader`，可先查看：

```bash
systemctl list-units --type=service | grep -i decky
```

## 卸载

在桌面模式 Konsole 执行：

```bash
sudo systemctl stop plugin_loader
sudo rm -rf /home/deck/homebrew/plugins/lumine-decky
sudo systemctl start plugin_loader
```

卸载插件不会清除 Decky 保存的设置目录。如需删除保存配置，请先检查，再手动删除 `/home/deck/homebrew/settings/lumine-decky` 和 `/home/deck/homebrew/data/lumine-decky`。

## 构建与验证

需要 Node.js、pnpm 和 Python 3。构建前端：

```bash
pnpm install
pnpm build
```

发布 ZIP 应包含 `dist/`、`main.py`、`plugin.json`、`package.json`、`config.json`、`bin/sing-box` 与 `defaults/geoip-cn.srs`。

本地包使用官方 Linux x86_64 sing-box 1.14.10。配置检查与构建可在本机验证；TUN 创建、Steam Deck 路由恢复、游戏模式 UI、实际 ECH/H3 协商与目标站点连通性仍需在真实 Steam Deck 上验证。

## 在线升级

插件内点「检查插件更新」：从 gh.anglesya.win 镜像读取 anglesgirl/LumineDecky 最新 Release 的 version.json，有新版则下载 zip、校验 SHA256、自替换插件文件并重启 Decky Loader（旧版备份在 runtime 目录）。设置与配置不在插件目录内，不受影响。

## v0.1.10 分片加强

路由规则先 sniff 拿 SNI；Steam 社区等 SNI 封锁名单在 geoip-cn 直连规则之前走 tls_spoof 假 ClientHello（诱饵 SNI www.microsoft.com，wrong-sequence）叠加 tls_fragment（与 tls_record_fragment 互斥，不能同开）；其余非大陆 TCP 同样分片。单按域名标签切一刀的分片会被会重组 TCP 流的 DPI 看穿。
