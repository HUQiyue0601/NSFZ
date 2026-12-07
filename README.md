# NSFZ

面向知识讲解的白板系统：在白板上导入书籍 PDF，框选任意区域并写下需求，由 Agent 生成一段针对性的讲解动画并作为卡片放回白板。

## 目录结构

| 目录 | 说明 |
|---|---|
| `board/` | 前端白板（React + TypeScript + Vite + tldraw） |
| `integration/` | 跨仓库的联调脚本：启动、注册 MCP、契约测试、模型探测 |
| `fz-ctx-manager-repository/` | 会话式 Agent harness（v0.5）：会话/书籍管理、SSE 事件流、前端反向工具桥、MCP 挂载、两阶段建图 |
| `manim-modification-repository/` | kviz —— 对 Agent 友好的 manim 透明片段（VP9 + alpha WebM）渲染工具，含 stdio MCP server |
| `knoledge-relevancy-graph/` | 知识关联图谱服务（可选）。启动后连 harness 的 `WS /ws/frontend` 注册工具，harness 侧实际名字是 `frontend_kg_*` |
| `ops/` | 多设备演示网关：按设备 cookie 路由到各自独立的 fz + kviz + kgraph，含 Linux 部署示例（systemd / frp / Caddy） |

## 整体链路

```
board（白板）
  │  框选 → 裁剪截图 + 需求文本
  ▼
fz-ctx-manager（:8300）          Agent 主循环、模型调用、工具编排
  ├─ SSE  /api/sessions/{id}/events   进度事件
  ├─ WS   /ws/frontend                注册 place_animation_clip_<sid>_<tabId>，Agent 渲染完反向回调浏览器放卡片
  └─ MCP  kviz（stdio）               mcp_kviz_kviz_create_session / add_clip / render_spec / preview / get_session（共 11 个工具）
                                        │
                                        ▼
                              kviz serve（:8765）静态托管片段
                                        │
                                        ▼
                              board 卡片播放透明 WebM 片段链
```

board 只依赖 `fz-ctx-manager` 一个后端；kviz 对 board 完全不可见，由 fz 通过 MCP 挂载。

## 快速开始

### 1. 准备环境

```bash
# 三个 Python 后端：Linux/macOS 用 .venv/bin/python，Windows 用 .venv\Scripts\python.exe
for d in fz-ctx-manager-repository manim-modification-repository knoledge-relevancy-graph; do
  ( cd "$d" && python3 -m venv .venv && ./.venv/bin/python -m pip install -e . )
done

# 前端依赖与构建
cd board && npm install && npm run build
```

Windows 上把 `python3` 换成 `python`、`./.venv/bin/python` 换成 `./.venv/Scripts/python.exe`。
Linux 还需要系统包：`sudo apt-get install -y python3-venv ffmpeg`（TeX 可选）。

渲染还需要 **ffmpeg**（kviz 用它编码透明 WebM）与 **LaTeX**（仅 `MathTex` 需要，可后装）。

`tiktoken` 首次使用会联网下载约 3.6MB 的编码表，国内网络下极慢，会让「导入书籍」卡死。建议预置缓存目录并设置 `TIKTOKEN_CACHE_DIR`。

### 2. 配置模型

复制 `fz-ctx-manager-repository/.env.example` 为 `.env`，填入 `FZ_DEFAULT_BASE_URL` / `FZ_DEFAULT_API_KEY` / `FZ_DEFAULT_MODEL`。

> fz 只在模型表为空时从 `.env` 播种。改完 `.env` 必须删除 `fz-ctx-manager-repository/data/models.json` 再重启，否则新配置不生效。

思考模式模型（`deepseek-reasoner` 等）的推理过程计入输出预算，`max_output_tokens` 建议设到 8000 以上，否则会被截断成空回复。board 启动时会读 `/api/models` 检查并给出提示 —— `thinking` 为 `true` **或 `null`**（不传、由服务端默认决定）且预算小于 8000 的模型都会被标为隐患。

### 3. 启动

```bash
node integration/start-all.mjs              # fz + kviz serve + kgraph + board，并注册 MCP
node integration/start-all.mjs --no-board   # 只起后端
node integration/start-all.mjs --no-kg      # 不起知识图谱（graph_query 与 frontend_kg_* 会缺失）
```

每个服务起来后都会验证它**真的可用**，而不只是"进程 spawn 成功"：fz 的 `/api/health`、kgraph 的 `frontend_kg_*` 是否已注册到 fz、MCP 工具数是否正确、board 首页是否 200。任一环节没起来就整体退出并关闭已启动的进程，不留"打印成功但模型没有工具 / 页面打不开"的半成品状态。

> 因此 `start-all` 要求 8300 / 8765 / 8400 / 5173 全部空闲（board 必须占固定端口才能验证，不再让 Vite 自动换端口）。若你已手动起了其中某个服务，请先停掉。

浏览器打开 <http://localhost:5173> → 「导入书本(PDF)」→ 「框选文字」拖矩形 → 填需求 → 提交。

### 4. 多设备演示（可选）

单机 `start-all` 是所有浏览器共用一个后端（互相能看见对方的会话）。要让每个设备有独立工作区，
用 `ops/` 的网关：

```bash
node ops/gateway.mjs          # 127.0.0.1:8090，按设备 cookie 各自拉起 fz + kviz + kgraph
```

详见 [`ops/README.md`](ops/README.md)；Linux 服务器部署（venv、systemd、frp、Caddy）见
[`ops/deploy/`](ops/deploy/README.md)。

## board 的解耦设计

board 与后端之间只有一个端口接口 `board/src/agent/port.ts`（`checkReady` / `ensureBookSession` / `generate` / `dispose`）。它只描述领域动作（准备书籍会话、发起生成、上报进度），**不含任何具体后端的 URL、DTO、事件名或协议**。

| 文件 | 职责 |
|---|---|
| `src/agent/port.ts` | 端口接口，与具体后端无关 |
| `src/agent/index.ts` | 装配点，由 `VITE_AGENT_BACKEND`（`fz` / `mock`）选择实现；`getAgentPort()` 是全应用共享的单例 |
| `src/agent/mockAdapter.ts` | 离线实现，不依赖任何后端 |
| `src/agent/fz/*` | fz 适配层。**所有 fz 的 URL、DTO、SSE 事件名、WS 协议只出现在这 6 个文件里** |
| `src/agent/capture.ts` | 框选区域裁剪截图（JPEG，长边 ≤1024，单次最多 3 张） |
| `src/pdfjs.ts` | pdfjs 统一入口：补齐 cMap 与标准字体、按 url 共享文档并做引用计数 |

后端接口变更时，改动面被限制在 `src/agent/fz/` 内；换掉后端只需再写一个 `AgentPort` 实现，`App.tsx` 一行都不用改。

开发期通过 Vite 代理转发 `/api`、`/ws`（→ fz）与 `/kviz`（→ kviz serve），因此两个后端仓库无需添加 CORS 中间件。**生产部署需要一个等价的网关做同样的路径转发。**

## 联调脚本

| 脚本 | 用途 |
|---|---|
| `integration/start-all.mjs` | 一键启动四个服务（fz / kviz serve / kgraph / board）并逐项验证可用性，再按 `mcp.servers.json` 注册 MCP server |
| `integration/register-mcp.mjs` | 按清单注册 MCP server（`POST /api/mcp`，配置注入，不改后端代码）；任一启用项失败即非 0 退出 |
| `integration/mcp.servers.json` | 声明要注册哪些 MCP server：`self-describing`（本地进程自己报启动信息）或 `static`（http 服务 / 无需自描述的本地进程） |
| `integration/smoke-test.mjs` | board ↔ fz 协议契约测试（REST + SSE + WS 回调），用脚本化模型，不依赖真实 LLM |
| `integration/probe-real-model.mjs` | 探测真实模型的文本 / 多模态 / 工具调用三项能力 |
| `integration/mock-agent-model.mjs` | 脚本化 OpenAI 兼容模型，用于无凭据时驱动多轮工具链路 |
| `board/verify-b1.mjs` | B1 回归测试：直接驱动 `FzAgentAdapter` 连续多轮，验证上一轮尾事件不会污染本轮基线。需在 `board/` 下运行（`cd board && node verify-b1.mjs`），且 fz 在 :8300 可达 |

### MCP 注册：谁拥有知识谁产出

`kviz` 用的是 `self-describing`：清单里**只写**"怎么启动它来问"（`command` + `args` + `home`），
可执行文件、工作目录、`KVIZ_HOME` / `KVIZ_TEX_BIN`、建议的工具超时全部由 `kviz mcp-config` 回报。
宿主侧因此不再复刻 kviz 的内部推导 —— 手工复刻过两次，两次都产出了坏配置：猜错 exe 路径得到
"connected 但 0 个工具"；TeX 判定与渲染器不一致，遮蔽掉本来能用的 TeX。

`mcp.servers.json` 的字段（`register-mcp.mjs` 是唯一消费者）：

| 字段 | 适用 | 含义 |
|---|---|---|
| `kind` | 必填 | `self-describing` 或 `static` |
| `name` | 必填 | 注册名，决定工具前缀 `mcp_<name>_` |
| `command` | 两者 | 相对仓库根或绝对路径 |
| `args` | 两者 | 自描述条目里可用 `{home}` 占位符（替换成解析后的 `home`） |
| `home` | 自描述 | 该服务的数据目录；`start-all` 也用它决定 `KVIZ_HOME` 与 `serve --root` |
| `env_policy.os_allowlist` | 自描述 | 默认 `true`：合并本机 OS 白名单并规范化 `PATH` |
| `env_policy.bulk_delete_guard` | 自描述 | 数字：设删除阈值、豁免该服务目录、轮换 `toolCallId` |
| `transport` / `url` / `headers` | `static` | http 服务用；`${VAR}` **原样透传**，由 fz 用自己 `.env` 展开 |
| `enabled` | 两者 | 只有显式 `false` 才跳过本次注册（**不会注销已注册的条目**） |
| `note` | 两者 | 给人看的说明，脚本会打印 |

`register-mcp.mjs` 的参数：`--fz <url>`（默认 `http://127.0.0.1:8300`）、`--file <清单>`、
`--only <name>`、`--dry-run`（只打印 payload）、`--keep-going`（失败也跑完再汇总）、
`--allow-empty`（清单全禁用时仍算成功）。`--name value` 与 `--name=value` 都接受，未知参数直接报错。

> ⚠️ **单独运行 `register-mcp.mjs` 不做端口预检**：它会往 `--fz` 指定的 fz 写入配置。先确认 8300
> 上就是你要改的那个实例，否则用 `--fz` 指定；`start-all.mjs` 会替你检查端口。

> ⚠️ **改完清单或注册脚本必须重跑 `node integration/register-mcp.mjs`** —— 旧配置不会自动更新。

跳过注册：`node integration/start-all.mjs --no-mcp`（只起后端、不写 MCP 配置）。

启用清单里默认关闭的 http 服务（如 `zhihu`）：把该条目 `enabled` 改成 `true` 后重跑；token 写在
fz 的 `.env`（改完**必须重启 fz**，`load_dotenv()` 只在启动时读）。token 缺失时 `${VAR}` 会保持
字面量，表现为连接 401，而不是注册脚本报错。

`start-all.mjs` 的 `KVIZ_HOME` 从清单里 kviz 条目的 `home` 读取，`kviz serve --root` 与 MCP 侧
`KVIZ_HOME` 都从它派生 —— 单一来源，不会再漂移成"渲染成功但卡片 404"。


## 许可

本项目以 MIT 许可证开源，详见 [LICENSE](LICENSE)。

第三方依赖、字体、示例书籍与知乎内容，以及截图中出现的第三方界面，仍按各自许可或条款使用；`manim-modification-repository/`（kviz）保留其原有的 MIT 声明。



