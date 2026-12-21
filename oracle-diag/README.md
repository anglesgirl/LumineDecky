# LumineDecky 独立诊断接收器

轻量、独立部署的 HTTP 接收器，兼容 `POST /v1/diag`、`x-diag-key` 及 JSON 响应；提供 Bearer 保护的读取 API。服务仅使用 Python 标准库和 SQLite，不需在线依赖。

## 安全与存储设计

- 上传密钥 `DIAG_KEY` 与读取密钥分离。上传密钥必须是非空 ASCII；读取密钥至少 32 字节熵、base64url 编码，并且不得与上传密钥相同。服务不输出请求数据、认证头或密钥。
- 若设置 `DIAG_READ_KEY`，服务从该环境变量读取读取密钥；否则默认在 `DATA_DIR/read-key`（容器中为 `/data/read-key`）首次启动时生成随机 bearer secret 并持久保存，文件权限为 `0600`。若设置 `DIAG_READ_KEY_FILE`，则从指定文件读取，不存在或权限过宽时安全拒绝启动。密钥文件必须为普通文件且无 group/other 权限。`DIAG_READ_KEY` 与 `DIAG_READ_KEY_FILE` 不可同时设置。不要把读取密钥写进镜像、仓库或日志。
- SQLite 数据库位于 `DATA_DIR/diagnostics.sqlite3`，启用 WAL、事务和忙等待，记录与 latest 指针原子更新。记录保留 90 天，后台每 300 秒清理到期记录；`CLEANUP_INTERVAL_SECONDS` 可设为 10–86400 秒。
- 请求体硬上限为 262,144 字节（256 KiB）；超出返回 413。该上限容纳 60,000 个最多 4 字节 UTF-8 字符的 `message`，同时保留有限余量；它仍然是强制安全边界。兼容旧 Worker 的字段处理：JSON 中 `app` / `version` / `message` 是字符串时，分别截断到 64 / 32 / 60,000 个 Unicode 字符，而非因超长拒收；空值/缺省沿用 `unknown` / 空字符串默认值。非字符串字段、非法 JSON、非对象 JSON、缺失/非法 `Content-Length` 及 chunked body 拒绝。多余 JSON 字段忽略。
- 并发线程由 `MAX_CONCURRENT_REQUESTS` 限制（默认 16，范围 1–256）；满载直接返回 503。每个连接的 socket 操作超时由 `REQUEST_TIMEOUT_SECONDS` 限制（默认 10 秒，范围 1–120）。上传限速默认为每个连接来源 IP 每 60 秒 60 次，可通过 `RATE_LIMIT_REQUESTS`（1–100000）和 `RATE_LIMIT_WINDOW_SECONDS`（1–86400）配置；触发时返回 429 和 `Retry-After`。限速状态只保留有界数量的 IP 记录。
- IP 限速只使用 TCP socket peer 地址，故意不信任 `X-Forwarded-For`、`CF-Connecting-IP` 等可伪造头。若置于 Cloudflare/其他反向代理后，源站通常看到代理出口 IP，同一代理地址会共享限速桶；按客户端 IP 限速应在可信代理上配置，或调高本服务限额。不要直接信任客户端提供的 IP 头。
- 容器不映射宿主机端口 8080；服务通过容器网络 `expose` 给已存在的代理访问，避免与宿主机既有 8080 服务冲突。镜像入口以仅含 CHOWN/DAC_READ_SEARCH/FOWNER/SETUID/SETGID 的短暂初始化进程修复已有 `/data` 卷 ownership 与目录权限，再降权至 UID/GID 10001 执行服务。根文件系统只读，数据库和自动生成的读取密钥只写入 `/data` 持久卷。

## 部署

设置上传密钥并启动：

```sh
export DIAG_KEY='已有客户端所用的上传密钥'
docker compose -f compose.yaml up -d --build
```

首次启动时读取密钥自动生成并保存在 Compose 命名卷 `diag_data` 中的 `/data/read-key`。部署时通过受控的运维流程取用该文件内容作为 `Authorization: Bearer <key>`，不要将它打印到共享终端记录、日志、镜像或仓库。要使用外部密钥文件，可设置 `DIAG_READ_KEY_FILE` 指向权限为 0600 或更严格的只读文件；也可通过部署 Secret 环境变量设置 `DIAG_READ_KEY`。后两种方式与默认生成文件互斥。

Compose 服务仅 `expose: 8080`，不含 `ports` 发布。将代理接入同一 Docker 网络后，代理上游使用服务名 `lumine-oracle-diag:8080`。若需要额外容器网络/反向代理配置，应在本机部署环境完成；本项目不会修改远程服务。

不使用容器时，可用 Python 3.10+ 启动。确保 `DATA_DIR` 是服务用户可写的私有持久目录：

```sh
export DIAG_KEY='...'
export DATA_DIR='/var/lib/lumine-oracle-diag'
python3 server.py
```

该目录第一次启动后会生成 `read-key`（权限 0600）；`DIAG_READ_KEY` 可直接覆盖，`DIAG_READ_KEY_FILE` 可指定外置文件。服务默认监听 `0.0.0.0:8080`，建议只通过可信反向代理或受控内网访问。

可配置项：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `DIAG_KEY` | 无 | 必填，旧客户端上传密钥 |
| `DIAG_READ_KEY` | 无 | 可选，直接提供独立读取密钥 |
| `DIAG_READ_KEY_FILE` | `$DATA_DIR/read-key` | 可选，读取外部密钥文件 |
| `DATA_DIR` | `/data` | 数据库与默认读取密钥所在目录 |
| `PORT` | `8080` | 监听端口 |
| `REQUEST_TIMEOUT_SECONDS` | `10` | 连接读写超时 |
| `MAX_CONCURRENT_REQUESTS` | `16` | 全服务并发请求上限 |
| `RATE_LIMIT_REQUESTS` | `60` | 单 IP 固定窗口请求数 |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | 限速窗口秒数 |
| `CLEANUP_INTERVAL_SECONDS` | `300` | 数据清理间隔 |

## API

上传：

```http
POST /v1/diag
x-diag-key: <DIAG_KEY>
Content-Type: application/json

{"app":"LumineDecky","version":"1.0","message":"..."}
```

成功返回 `200 application/json`：`{"ok":true,"id":"2026-12-22T00-13-37-123Z-<hex>"}`。读取接口为 `GET /v1/diag/latest` 或 `GET /v1/diag/{id}`，须提供读取 Bearer key；成功返回 `{id, received_at, app, version, message}`。无记录、过期或无效 ID 返回 404，错误读取凭据返回 401，上传速率超限返回 429，容量已满返回 503。

## 测试

```sh
python3 -m unittest -v test_server.py
```

集成测试使用随机临时密钥、临时目录和本地回环端口，覆盖上传/读取、旧 Worker 长字段截断、请求体边界、参数校验、过期与重启持久化、读密钥生成/权限/持久性、环境变量覆盖、并发写入唯一 ID、IP 限速与 429、并发上限 503/超时释放、缺失或无效密钥拒绝启动以及密钥不泄漏。测试不会访问任何远程服务。
