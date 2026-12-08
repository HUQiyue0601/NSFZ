# ops —— 本地多设备演示环境

把「白板 + Agent」变成**每个浏览器一个独立工作区**，不需要登录：网关给每个设备发一个
长期 cookie，服务端据此把 `/api`、`/ws`、`/kviz` 路由到该设备专属的 fz + kviz 实例。

**ops 本身不改三个业务仓库（board / fz-ctx-manager / kviz）的源码。**

```
浏览器 ──► 127.0.0.1:8090（网关，唯一入口）
              ├─ 静态  board/dist（一份，全设备共用）
              ├─ /api  /ws   → 该设备槽位的 fz
              └─ /kviz       → 该设备槽位的 kviz serve（网关剥掉 /kviz 前缀）
                                    │
                     users/<device>/{data,kviz}
```

## 为什么需要它

fz 没有「用户」概念：会话、书、知识图、模型配置、工具注册表全是**进程级全局**的。
所以隔离只有一个低成本做法 —— **一设备一实例**；而「把请求分给哪个实例」必须发生在浏览器
和后端之间，那就是这个网关。

## 前置条件

- `board/dist` 已构建（`cd board && npm run build`；网关直接托管它，不需要 vite dev）
- `fz-ctx-manager-repository/data/models.json` 存在（网关把它当作新设备的模型模板）
- 三个 venv 都在：`fz-ctx-manager-repository/.venv`、`manim-modification-repository/.venv`、
  `knoledge-relevancy-graph/.venv`（若 `kgraph.enabled=false` 可缺最后一个）

可执行文件路径按平台自动选择：Windows 是 `.venv/Scripts/python.exe`、`.venv/Scripts/kviz.exe`；
Linux/macOS 是 `.venv/bin/python`、`.venv/bin/kviz`。缺任何一项，网关启动时会直接报出具体缺哪个文件。

**系统依赖**：`ffmpeg`（kviz 编码）、可选 `latex`（MathTex）、`node ≥ 20`。
Linux 上 `sudo apt-get install -y ffmpeg`；TeX 可用 `kviz setup-tex` 或系统 TeX Live。

## 快速开始

```bash
# 通用（Linux / macOS）
cd board && npm run build && cd ..
node ops/gateway.mjs                  # 只监听 127.0.0.1:8090

# Windows PowerShell 同理
cd board; npm run build; cd ..
node ops/gateway.mjs
```

给局域网用：`node ops/gateway.mjs --host 0.0.0.0`。浏览器打开 `http://localhost:8090`。

Linux 服务器部署（venv、systemd、frp、Caddy）见 [`deploy/`](deploy/README.md)。

首次访问那一台设备会看到页面**慢 3 秒左右**：网关正在为它拉起 fz、kviz serve 与 kgraph，
并且会等 kviz 的 MCP 工具、kgraph 的 WS 注册都真正就位才放行。之后再访问是秒开的
（实例还在，空闲 30 分钟才回收）。

网关**启动时不拉起任何实例**，只在收到该设备的第一个页面请求时按需拉起。
一个活跃实例在 Windows 上是 4 组进程（fz、kviz serve、kgraph、fz 自己 spawn 的 kviz MCP），
每组由 venv 的 `.exe` launcher 再起一个真实解释器，所以进程表里会看到 8 个 python。
实测冷启动 **3.2–4.0 秒**（不带 kgraph 约 2.3 秒），任务管理器 WorkingSet 约 **240MB/实例**；
做容量预算时按 **300–400MB/实例** 留余量。

## 配合 frp（TCP 模式）

三部分：本机 frpc → 公网 VPS 的 frps → VPS 上的 Caddy 终结 TLS。

**本机 `frpc.toml`**（frp v0.52+ 用 TOML/YAML/JSON，INI 已弃用）

```toml
serverAddr = "<VPS 公网 IP>"
serverPort = 7000
auth.method = "token"
auth.token = "<同一段随机串>"

[[proxies]]
name = "nsfz"
type = "tcp"
localIP = "127.0.0.1"
localPort = 8090
remotePort = 18080
```

**VPS `frps.toml`**

```toml
bindPort = 7000
auth.method = "token"
auth.token = "<同一段随机串>"
# 关键：代理端口只监听本机，公网只能经 Caddy 的 443 进来
proxyBindAddr = "127.0.0.1"
```

**VPS `Caddyfile`**（自动申请/续期证书）

```caddyfile
nsfz.example.com {
    encode zstd gzip
    reverse_proxy 127.0.0.1:18080
    header Strict-Transport-Security "max-age=31536000"
}
```

> 不要加 `flush_interval -1`：`text/event-stream` 默认就会立即 flush，而 `-1` 会关闭
> 「客户端断开时取消上游请求」，正好抵消网关"关页面就别让渲染白跑"的行为。

**部署检查清单**（缺一步 Caddy 就拿不到证书）

1. 域名 A 记录指向 VPS 公网 IP（境内节点需先 ICP 备案）。
2. VPS 防火墙/安全组放行 **80/443**（Caddy 申请证书用）与 **7000**（frpc 接入）；**不要**放行 18080。
3. 先起 `frps`（systemd），再起 `Caddy`；本机 `frpc` 与网关设成开机自启（Windows 可用 nssm / 计划任务）。
4. `curl -I https://nsfz.example.com` 返回 200 且证书链正常。

cookie 的 `Secure` 默认是 `"auto"`：前置代理（Caddy）会带 `X-Forwarded-Proto: https`，
网关据此自动加 `Secure`；本地 http 调试则不加。需要强制时把 `gateway.cookieSecure`
设成 `true` / `false`。

> 从 http 切到 https 后，浏览器里旧的不带 Secure 的 cookie 还在，建议清一次站点数据再打开。

⚠️ **安全边界**：frp-TCP 只是裸管道，数据始终在本机。所以
`/api/mcp`（可以 spawn 任意命令）一旦放出去，等于**把你自己的电脑变成远程可执行**。
网关对 `/api/mcp`、`/api/mcp/*` 一律 403，判断用**解码并规范化后**的路径，转发时逐段重新编码，
并额外检查二次解码结果（`/api/%6dcp`、`/api/%256dcp`、`/api/mcp%3Fx` 都会被挡）。
这个不要改。

## 配置

全部在 [`config.json`](config.json)：

| 键 | 默认 | 说明 |
|---|---|---|
| `gateway.host` / `port` | 127.0.0.1 / 8090 | 唯一入口；也可用 `NSFZ_GATEWAY_PORT` 覆盖 |
| `gateway.cookieSecure` | `"auto"` | `auto` 时按 `X-Forwarded-Proto: https` 决定是否给 cookie 加 `Secure`；可强制 `true`/`false` |
| `ports.fzStart..End` | 8301–8399 | 实例端口池 |
| `ports.kvizStart..End` | 8766–8859 | kviz serve 端口池（避开 8765，那是 `start-all.mjs` 默认用的） |
| `ports.kgStart..End` | 8860–8959 | 每设备一个 kgraph 的端口池 |
| `kgraph.enabled` | true | 关掉则实例不带图能力（`graph_query` 与 `frontend_kg_*` 都不注册） |
| `instances.maxConcurrent` | 4 | 同时最多几个实例；超了按 LRU 驱逐，**有活跃 WS/SSE 的不驱逐** |
| `instances.idleTimeoutMs` | 30 分钟 | 空闲回收（有打开的 SSE/WS 连接时不计空闲） |
| `limits.maxBodyBytes` | 80MB | 上传上限，`Content-Length` 与流式字节数双重校验 |
| `retention.*` | 片段 90 天 / 书 30 天 / 设备 30 天 / frames 10 分钟 | 见下 |

**容量**：4 个槽位是给"同时活跃的浏览器"用的，不是用户总数。5–10 人只在第 5 个人**同时在线**
时才会触发驱逐，被驱逐的人下次请求会重新冷启动（约 3–4 秒）。真要 10 人同时在线，把
`maxConcurrent` 调到 6–8，并按每实例 ~300–400MB 内存预留。

⚠️ **别把实例放到 2GB 的小机器上**：每个实例约 240MB 常驻，一次 manim 渲染还会额外吃
0.6–1.5GB，2GB 连一个实例跑满渲染都可能 OOM。2G 机器**只适合**跑 Caddy + frps（合计约 40MB），
实例必须留在大内存的本机。确实只能在那台机器上跑实例时，把 `maxConcurrent` 设为 1、
开 2–4GB swap、并把渲染质量压到 `low`——这只是降低概率，不是保证。

## 日志

默认打到 stdout/stderr（`info` 级别）。两个开关，CLI 优先于环境变量：

```bash
node ops/gateway.mjs --log-level debug --log-file ops/logs/gateway.log
# 等价的环境变量
NSFZ_LOG_LEVEL=debug NSFZ_LOG_FILE=ops/logs/gateway.log node ops/gateway.mjs
```

| 级别 | 内容 |
|---|---|
| `error` | 5xx、未处理异常、实例拉起失败 |
| `warn` | 4xx、WS 升级被拒、子进程异常退出（附最后 20 行 stderr） |
| `info` | 启动摘要、新设备、实例拉起成功（分阶段耗时）、回收、健康检查通过 |
| `debug` | 每个请求一行、WS 成功、健康检查每次重试、命中已有设备 |

```
2026-12-07 19:27:10.160 INFO  [instances] 拉起成功 device=b6ac8c6e fz=8401 kviz=8776 kgraph=8976 models=1 totalMs=4025 kvizServeMs=2430 fzReadyMs=1896 kgraphReadyMs=1589 mcpMs=525 tools=7
2026-12-07 19:27:13.287 WARN  [gateway] 请求失败 method=GET path=/api/nope status=401 durationMs=0 device=e04fceb8
```

- 请求 URL 的 query 一律脱敏成 `?…`，cookie/header/请求体不会进日志。
- 文件是追加写、**不轮转**：长期运行请配 `logrotate` 或 systemd 的 `logrotate` 惯例，或用 journald。
- 子进程（fz/kviz/kgraph）正常情况下不落日志；它们异常退出时，最后 20 行会以 `warn` 打进来。

## 数据与清理

每个设备的数据在 `users/<deviceId>/`（已 gitignore）：

```
users/
├── devices.json        # 设备表（created / lastSeen）
├── .secret             # cookie 签名密钥（首次运行生成）
├── .children.json      # 当前实例的 PID + 端口，供硬死后回收
└── <deviceId>/
    ├── data/           # fz 的数据目录：书、会话、知识图、模型配置、资产
    ├── kviz/           # kviz 的 KVIZ_HOME：渲染出的片段链
    └── kg/             # 该设备专属 kgraph 的 KG_DATA_DIR：导入的图 + 标注
```

> 单实例锁不在 `users/` 里，而在系统临时目录（`%TEMP%\nsfz-gateway-<fzStart>-<kgEnd>.lock`），
> 这样另一份 checkout 也会被挡住。

> **浏览器里还有一份数据，网关管不到。** board 会把画板快照、PDF 原始文件和对话记录
> 存在浏览器本地（IndexedDB + localStorage），这样刷新不会丢。它们**不在** `users/<id>/` 下：
> 清掉 cookie 只是换了个设备身份，旧画板仍留在同一域名下（因为存储按"源"而不是按设备划分）；
> 反过来，删设备或 gc 清 `users/` 也删不掉浏览器里的副本。要彻底清，需要在浏览器里清站点数据。
> 另外 `localhost:8090` 与 `frp-six.com:38227` 是两个源，各自一份缓存，互不可见。

```powershell
node ops/gc.mjs              # 清超过 90 天的片段（运行中也安全）
node ops/gc.mjs --frames     # 额外清 PNG 帧（见下面的警告）
node ops/gc.mjs --content    # 按留存策略清书/会话/资产/废弃设备（需先停网关）
node ops/gc.mjs --dry-run    # 只报告不删
```

清理语义：

- **片段**：`clip.webm` 超过 90 天才整段删除，并同步摘掉 `session.json` 里的引用。
- **书/会话**：以 session 为单位级联（session → 它引用的 book/graph），不按单个文件 mtime 各删各的，
  避免出现"会话还在、书没了"。
- **资产**：只删"没有被任何存活书引用 + 超过 30 天"的 `data/assets/*`。
- **设备**：以 `devices.json` 的 `lastSeen` 为准（目录 mtime 是创建时间，用它会误删活跃设备）。

⚠️ **PNG 帧默认保留**。kviz 每个片段都会留 `frames/`（实测 5 段共 52.6MB，而 WebM 只有 3.2MB），
但 `clip.json` 的 `formats` 里含 `png`、`png_sequence` 也指向这些帧——删了之后 `export png` /
按 PNG 序列播放会失效。所以清帧是**显式选项**（`--frames`），且会连带删掉 `timeline.json`。
纯用 WebM 的白板演示可以放心加 `--frames`。

## 安全须知

网关做了这些事：

1. **解码规范化后再判定路径**，`/api/mcp`、`/api/mcp/*` 一律 403；`/api/models*` 的所有写方法 403
   （`GET` 放行，board 要用它做输出预算检查）。
2. **拒绝编码分隔符**与 `//` 开头的请求目标（400），避免网关与上游对同一路径理解不一致。
3. **没有有效 cookie 的 `/api`、`/kviz` 直接 401**（并顺手种一个新 cookie，但**不记录设备、不拉起实例**）。
   board 收到这条 401 会自动重试一次，所以首次访问无感；cookie 失效时刷新页面即可。
   静态资源（`/`、`/assets/*`）**不下发身份**，否则每个无 cookie 的静态请求都会变成一个设备。
4. **`/kviz` 与 `/api/assets` 强制 `private, no-store` + `Vary: Cookie`**。同一域名下不同设备
   可能有同名片段（`/kviz/demo/clips/0001/clip.webm`），一旦中间层缓存，A 会拿到 B 的片段。
5. **丢弃客户端伪造的 `X-Forwarded-*` / `X-Real-*`，并过滤逐跳头**。
6. **静态文件用 `path.relative` 判断越界**（不是 `startsWith`，否则 `dist-evil` 这类兄弟目录会漏）。
7. **端口池级单实例锁**：锁文件在系统临时目录、按端口段命名，所以**同机第二份 checkout**
   也会被拒绝；否则两个网关会互相蚕食端口、互相驱逐实例。
8. **WebSocket 校验 Origin**，只允许 `/ws` 与 `/ws/*`，并保留 `Upgrade` 握手头。
9. **遗留实例回收**：启动时先按 `.children.json` 里记过的**端口**核命令行回收（兜住
   "launcher 先退出、真实 python 继续监听"），再按 PID 精确回收。只扫**记录过的**端口，
   不扫整个端口池——池里如果你手工起了调试实例，不会被误杀。
10. **路径脱敏**：日志与错误响应里的绝对路径一律改写成相对仓库的形式，避免泄漏盘符、
    用户名和仓库在磁盘上的真实位置：
    `D:\...\NSFZ\board\dist` → `/NSFZ/board/dist`，`C:\Users\<你>\AppData\...` → `~/AppData/...`。
    覆盖面：网关自己的日志（含错误栈、子进程输出）、`sendJson` 的 `detail`、以及上游
    返回的 4xx/5xx JSON（缓冲后重写；2xx/SSE/大文件仍是流式透传，不受影响）。

### 拦截矩阵（无 cookie 实测）

下面每一条都在隔离网关上跑过，`devices.json` 始终没被创建、设备端口始终没人监听：

| 请求 | 结果 | 原因 |
|---|---|---|
| `GET /` | 200（7–12ms） | 静态，不下发身份 |
| `GET /api/health` | 401 + Set-Cookie | 需要身份，浏览器会自动重试 |
| `GET /api/models` | 401 | 同上（只读也要身份） |
| `GET /api/mcp` | 403 | RCE 面，永久挡死 |
| `GET /api/MCP`、`/api/mcp/x` | 403 | 判定前统一小写、按前缀匹配 |
| `POST /api/models` | 403 | 会覆盖密钥 |
| `GET /api/%256dcp` | 403 | 双重编码，解两次再判 |
| `GET //api/health` | 400 | 协议相对形式 |
| `GET /api/mcp%2f..` | 400 | 编码斜杠 |
| `GET /api/mcp%00` | 400 | 空字节 |
| `GET /api/../kviz/x` | 401 | 先折叠 `..`，再按 `/kviz` 判 |
| `GET /../../Windows/win.ini` | 404 | 越界（`--path-as-is` 直发也拦得住） |
| `GET /assets/../../ops/config.json` | 404 | 同上 |
| `GET /kvizfs`、`/API/health` | 200（index.html） | SPA 回退，不是代理、不是文件泄漏 |
| `GET /.env`、`/assets/`、`/pdfjs/` | 200（index.html） | 目录与不存在的无扩展名路径都回退到首页，不是文件内容 |
| `GET /users/devices.json`、`/ops/config.json` | 404 | 只从 `board/dist` 取文件，数据目录与配置不在其中 |
| `GET /assets/index.css`（不存在） | 404 | 带扩展名且不存在 → 不回退 |
| `POST /`、`DELETE /favicon.svg` | 405 | 静态资源只接受 `GET`/`HEAD` |
| `WS /ws`（无 cookie） | 401 | 升级前置检查 |
| 伪造签名的 cookie | 401 | HMAC 校验 |

> 设计边界：设备身份本来就是"打开即用"，所以**拿到 cookie 的人能访问该设备工作区的所有
> `/api`**。网关防的是"无身份访问"和"危险管理接口"，不防"同一个设备内部越权"。

### 越界访问与身份无关

路径能不能读到磁盘上的文件，**不取决于有没有 cookie**，而是两道独立检查：

1. `parseTarget`：解码一次 → 拒绝原样 `%2f`/`%5c`、拒绝解码后才出现的 `? # \ NUL`、
   拒绝 `//` 开头；然后把 `.` / `..` 段**折叠掉**。归一化后的路径里根本不存在 `..`。
2. `serveStatic`：`path.relative(root, file)` 做越界判定（防 Windows 盘符 / UNC 这类
   `path.resolve` 会当成绝对路径的写法），越界 403。

转发给上游的路径同样由**归一化后的 segments 逐段重编码**再拼，所以 fz / kviz 收到的路径
不可能含 `..` 或编码分隔符。后端 `Storage._path` 也会把所有非 `[A-Za-z0-9_-]` 字符替换成
`_` 再拼文件名；上传的文件名只用来取 `stem` 当标题、取 `suffix`，不参与拼路径。

带 cookie 重跑 14 条越界请求（`../`、`%2e%2e`、`%2f`、`%5c`、`C:/`、`C:\`、`/users/...`），
全部 400 / 403 / 404，没有一条返回文件内容。

**仍然存在的风险（本机演示可接受，对外前必须补）**：

- 没有登录：拿到 URL 的人都能创建自己的设备与工作区（会消耗你的模型额度）。
- `fetch_url` 工具没有 SSRF 防护（`builtin_tools.py:19` 允许跟随重定向、无 IP 黑名单）。
- SSE 无心跳：单次 MCP 调用若静默超过 NAT/防火墙空闲表（通常 5–60 分钟）会被掐断。
  当前单段渲染 13–30 秒，暂时不会触发。
- **模型 key 会以明文复制进每个 `users/*/data/models.json`**。换 key 后旧设备不会自动更新，
  需要手工替换或删掉该文件让它重新播种。

## 图能力（kgraph）

每个实例配一个**专属 kgraph**：`KG_HARNESS_URL` 指向该设备自己的 fz，`KG_DATA_DIR` 在
`users/<id>/kg`，fz 的 `GRAPH_RETRIEVAL_URL` 指向这个 kgraph。

为什么必须一设备一个：kgraph 的 harness 地址是**单值配置**（`config.py:107`），没有
"按会话切换上游"的能力；它的 WS 工具注册也只能挂到一个 fz 上。共用一个 kgraph 时，
设备会话的 `graph_query` 在 kgraph 里查不到图（返回空数组 + note），而且就算把图导进去了，
取原文片段（`service.py:449` 的 `get_chunk`）也会打到别的 fz 上 404，被静默吞掉。

现在的行为：

- `frontend_kg_import` 可用：会话还没有图时会触发该设备 fz 的 `graph-build`（LLM 抽知识点，
  受 `KG_BUILD_TIMEOUT=600` 与 `KG_TOOL_WAIT_BUDGET=45` 约束，超预算返回 building，模型重试即可）。
- `frontend_kg_retrieve` / `kg_list_*` / `kg_annotate` 与内置 `graph_query` 都只读写本设备的数据。
- 代价：每个活跃实例多 2 个 python 进程（launcher + 解释器，约 70MB WorkingSet）和一个端口，
  冷启动多约 1 秒。

关掉：`config.json` 的 `kgraph.enabled=false`。此时实例只有 `mcp_kviz_*` 与 6 个内置工具
（`read_book`/`web_search`/`fetch_url` 与 3 个子代理工具），`graph_query` 也不会注册
（`GRAPH_RETRIEVAL_URL` 为空）。

## 已知限制

- 每台设备只能有一个浏览器身份：**清 cookie = 新工作区**，换设备 = 换工作区。
- 换端口不丢数据：设备表只记 `deviceId → users/<id>`，端口是临时的。
