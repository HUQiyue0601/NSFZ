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
# 两个后端各自建 venv 并安装
cd fz-ctx-manager-repository        && python -m venv .venv && ./.venv/Scripts/python.exe -m pip install -e .
cd ../manim-modification-repository && python -m venv .venv && ./.venv/Scripts/python.exe -m pip install -e .

# 前端依赖
cd ../board && npm install
```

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

## 已知问题

- **生产缺网关**：`/api`、`/ws`、`/kviz` 目前依赖 Vite dev proxy。
- **预览帧模型看不到**：v0.4 会把 MCP 返回的图片落盘并给出 `/api/assets/<name>` 地址，但这个地址只以文本形式进入工具结果，**不会**作为多模态内容注入模型上下文 —— 模型无法真正"看图自检"，board 也不消费这些资产。
- **图谱服务未接入 board**：`knoledge-relevancy-graph` 的工具与 board 的白板工具共用同一条 WS 通道但名字不冲突；出题/教学链 UI 尚未实现。要启用 fz 内置的 `graph_query`，需在 fz 的 `.env` 设 `GRAPH_RETRIEVAL_URL=http://127.0.0.1:8400`。
- **多标签页打开同一本书**：两个标签页会各注册一个名字相近的放置工具，模型可能选错。board 在工具描述里写明本连接的全名，并要求参数带 `session_id` 做二次校验 —— 选错时前端回错误让模型自纠，而不是把片段投到别的页面。

### 后端侧已知问题（board 已规避，未改后端）

- **前端工具注销不校验持有者**：`frontend_bridge.py` 的 `_cleanup` 按工具名无条件注销，同名工具被两个连接持有时，任一断开都会摘掉另一方的注册。board 用「会话 id + 每标签页随机后缀」保证工具名全局唯一，因此不会触发。
- **没有取消 run 的接口**：`POST /api/sessions/{id}/messages` 一旦受理，后端的 run 会跑到底。前端取消或超时后，board 会在下一轮提交前轮询 `GET /api/sessions/{id}` 的 `running` 字段，等后端真正空闲后再发消息，避免吃 409。
- **图片 token 估算失真**：`tokens.py` 对图片固定按 1024 token 估算，且消息里的 base64 会原样写进 `data/session-*.json`（每次全量重写）。board 已把截图长边压到 1024、每次最多 3 张，把实际开销控制在可接受范围。
- **凭据落盘**：`models.py` 把 `api_key` 明文写进 `data/models.json`（该目录已 gitignore；`GET /api/models` 与 `GET /api/mcp` 对外已脱敏）。
- **kviz serve 不支持 Range**：`SimpleHTTPRequestHandler` 不返回 206，Chromium 无法拖动进度（顺序播放不受影响）。
- **版本号与文档不一致**：`pyproject.toml` 与 `app.py` 里的版本仍是 `0.1.0`，而 `docs/` 下的文档写 v0.5。
- **`docs/前端对接调查.md` 的结论已过时**：其中列出的多数"前端待跟进项"（消费 truncated / reasoning、读 `/api/models`、卡片位置、显式 `cwd`/`tool_timeout`）现已实现。

### 集成脚本的安全边界

- `register-mcp.mjs` 对 `self-describing` 服务只合并**白名单**环境变量（OS 必需项 + 删除守卫），进程自报的 env 优先。fz 会把 MCP 配置原样持久化到 `fz-ctx-manager-repository/data/mcp_servers.json`（该目录已 gitignore），全量传递 `process.env` 会把 `WORKBUDDY_*_TOKEN`、`WECOM_CLI_ADDITIONAL_HEADERS_AGENT_TICKET` 等真实凭据以明文写进磁盘。
  > 注：mcp SDK 本身会给子进程一份安全默认环境（PATH/SystemRoot 等），白名单补的是默认集合里没有的项（COMSPEC/TMP/Python 编码/代理/守卫变量）。若 `HTTP(S)_PROXY` 带账号密码，它会随 env 落盘 —— 这是有意为之（否则代理认证失效），不要把它当成"不含任何凭据"。
  > ⚠️ **改完清单或注册脚本必须重跑 `node integration/register-mcp.mjs` 才生效** —— 旧配置不会自动更新。注册后核对 `fz-ctx-manager-repository/data/mcp_servers.json`：kviz 条目应含 `KVIZ_HOME`；装了 TeX 时还应含 `KVIZ_TEX_BIN`（未装则不写，走内置回退）。`env` 约 23 项，且不含任何 `*_TOKEN`。
- 模型可控的两个路径参数都已在 `manim-modification-repository/src/kviz/mcp.py` 收敛，**这是本次接入中唯一改动的后端文件** —— 这两个漏洞只改前端无法封堵：
  - `kviz_render_spec` 的 `out` → `_safe_out_dir()`：解析后必须落在 `KVIZ_HOME` 内，否则抛 `ToolError`。`render_plan` 会 `mkdir` 并 `rmtree` 该目录下的 `media`/`frames`/`__pycache__`，未校验时一个绝对路径就能让模型删掉任意用户目录。
  - `image`/`svg` 的 `objects[].src` → `_check_asset_sources()`：`normalize_spec` 只检查 `src` 存在且是文件，绝对路径原样使用、相对路径按进程 cwd 解析（`spec.py:_norm_asset`）。模型可借此读本机任意图片并渲染进片段，而 `kviz_preview` 会把帧以 base64 回灌模型上下文 —— 等于一条数据外泄通道。现在递归扫描整份 spec 的每个 `src` 键（含 `steps` 里的内联对象），越界即拒。
  - 回归测试：`python integration/test_kviz_path_guards.py`（28 项，纯 stdlib、不需要 pytest），覆盖 `..` 中嵌、反斜杠、UNC、`\\?\`、盘符根、兄弟目录前缀、非字符串类型，以及 `src` 的多层嵌套。裸盘符（`C:`）与大小写变体目前**没有**用例。
- 批量删除守卫（`CODEBUDDY_SAFE_DELETE_BULK_THRESHOLD`）是**进程级**的，不按路径生效，且按 `CODEBUDDY_TOOL_CALL_ID` 累计。
  - 阈值设为 60000：单段渲染实测 106–409 帧，board 单条链最多 12 段，单链累计可达 4000+ 个文件（`frames/` 在 `keep_frames=True` 时常驻）。阈值低于一条完整链的总量会让一次正常生成就触线，导致 `MCPError: Connection closed` 并让整条链路失效。
  - **60000 是整个 kviz 进程生命周期的预算，不是单链预算**：`CODEBUDDY_TOOL_CALL_ID` 被固化进 `data/mcp_servers.json`，kviz 是长驻 MCP server，计数按 id 累计且触线后拒绝。守卫的 `pruneExpired` 会在 7 天后清理旧条目，所以触线并非永久，只是要等一周。
  - 复位手段：重跑 `register-mcp.mjs`。清单里给 kviz 配了 `env_policy.bulk_delete_guard: 60000`，脚本在**继承不到** `CODEBUDDY_TOOL_CALL_ID` 时会自己生成一个新的（并打印出来），继承到时则明确提示"累计不会归零"。脚本末尾还会读守卫的 `state.json`，累计量达到阈值 70% 时打印告警。
  - 白名单**必须**包含 `CODEBUDDY_SAFE_DELETE_BULK_STATE_DIR` / `CODEBUDDY_TOOL_CALL_ID` / `CODEBUDDY_SESSION_ID`：`sitecustomize.py` 的守卫在缺前两者时直接 `return`（等于完全绕过），`safe-delete-bulk-guard.cjs` 还会 `requireEnv` 第三者。缺了它们阈值就是死配置 —— 脚本对缺 `TOOL_CALL_ID` 会自动生成一个并打印 `[提示]`，对缺 `SESSION_ID` / `BULK_STATE_DIR` 各打一条 `[警告]`，但**注册仍会成功（exit 0）**，所以要自己核对落盘 env 里这三个键都在。
  - `KVIZ_TEX_BIN` 现在由 **kviz 自己报**（`render.tex_bin()`，与渲染器同一判定），注册脚本不再探测。之前宿主侧复刻过这套判定：条件一旦与 `render.py` 不一致，就会用一个不可用的目录**遮蔽**掉 render.py 自己的候选路径与 `shutil.which("latex")` 回退，把能用的 TeX 变成不可用。未探测到 TeX 时 kviz 不写该键，仍会走内置回退。
- ⚠️ **历史配置泄露过凭据**：早先版本把全量 `process.env` 写进 `data/mcp_servers.json`，其中明文出现过 `WORKBUDDY_PAC_RPC_TOKEN` / `WORKBUDDY_VLM_AUTH_TOKEN` / `CODEBUDDY_DOCUMENT_TOKEN` / `WECOM_CLI_ADDITIONAL_HEADERS_AGENT_TICKET`。**kviz 条目**已清零（env 约 23 项、敏感键 0），但注意 `zhihu` 这类 http 条目的 `headers` 里可能仍残留早期注册时展开的真实 token（`GET /api/mcp` 会掩码成 `***`，从接口看不出来）—— 需要时按清单重注册（会写回 `${ZHIHU_TOKEN}` 占位符）并轮换旧 token。上述 token 本身应视为已泄露并轮换，它们可能被同步到过 git 历史或备份。

## 许可

本项目以 MIT 许可证开源，详见 [LICENSE](LICENSE)。

第三方依赖、字体、示例书籍与知乎内容，以及截图中出现的第三方界面，仍按各自许可或条款使用；`manim-modification-repository/`（kviz）保留其原有的 MIT 声明。



