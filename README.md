# NSFZ

面向知识讲解的白板系统：在白板上导入书籍 PDF，框选任意区域并写下需求，由 Agent 生成一段针对性的讲解动画并作为卡片放回白板。

## 目录结构

| 目录 | 说明 |
|---|---|
| `board/` | 前端白板（React + TypeScript + Vite + tldraw）。**本次新增** |
| `integration/` | 跨仓库的联调脚本：启动、注册 MCP、契约测试。**本次新增** |
| `fz-ctx-manager-repository/` | 会话式 Agent harness：会话/书籍管理、SSE 事件流、前端反向工具桥、MCP 挂载 |
| `manim-modification-repository/` | kviz —— 对 Agent 友好的 manim 透明片段（VP9 + alpha WebM）渲染工具，含 stdio MCP server |
| `knoledge-relevancy-graph/` | 知识关联图谱服务 |

## 整体链路

```
board（白板）
  │  框选 → 裁剪截图 + 需求文本
  ▼
fz-ctx-manager（:8300）          Agent 主循环、模型调用、工具编排
  ├─ SSE  /api/sessions/{id}/events   进度事件
  ├─ WS   /ws/frontend                注册 place_animation_clip_<sid>，Agent 反向回调浏览器放卡片
  └─ MCP  kviz（stdio）               create_session / add_clip / preview / get_session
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
cd fz-ctx-manager-repository     && python -m venv .venv && ./.venv/Scripts/python.exe -m pip install -e .
cd ../manim-modification-repository && python -m venv .venv && ./.venv/Scripts/python.exe -m pip install -e .

# 前端依赖
cd ../board && npm install
```

渲染还需要 **ffmpeg**（kviz 用它编码透明 WebM）与 **LaTeX**（仅 `MathTex` 需要，可后装）。

`tiktoken` 首次使用会联网下载约 3.6MB 的编码表，国内网络下极慢，会让「导入书籍」卡死。建议预置缓存目录并设置 `TIKTOKEN_CACHE_DIR`。

### 2. 配置模型

复制 `fz-ctx-manager-repository/.env.example` 为 `.env`，填入 `FZ_DEFAULT_BASE_URL` / `FZ_DEFAULT_API_KEY` / `FZ_DEFAULT_MODEL`。

> fz 只在模型表为空时从 `.env` 播种。改完 `.env` 必须删除 `fz-ctx-manager-repository/data/models.json` 再重启，否则新配置不生效。

### 3. 启动

```bash
node integration/start-all.mjs              # fz + kviz serve + board，并注册 kviz MCP
node integration/start-all.mjs --no-board   # 只起后端
```

浏览器打开 <http://localhost:5173> → 「导入书本(PDF)」→ 「框选文字」拖矩形 → 填需求 → 提交。

## board 的解耦设计

board 与后端之间只有一个端口接口 `board/src/agent/port.ts`（`checkReady` / `ensureBookSession` / `generate` / `dispose`），其中不出现任何后端专有名词。

| 文件 | 职责 |
|---|---|
| `src/agent/port.ts` | 端口接口，与具体后端无关 |
| `src/agent/index.ts` | 装配点，由 `VITE_AGENT_BACKEND`（`fz` / `mock`）选择实现 |
| `src/agent/mockAdapter.ts` | 离线实现，不依赖任何后端 |
| `src/agent/fz/*` | fz 适配层。**所有 fz 的 URL、DTO、SSE 事件名、WS 协议只出现在这 6 个文件里** |
| `src/agent/capture.ts` | 框选区域裁剪截图（JPEG，长边 ≤1600） |
| `src/pdfjs.ts` | pdfjs 统一入口，补齐 cMap 与标准字体 |

后端接口变更时，改动面被限制在 `src/agent/fz/` 内；换掉后端只需再写一个 `AgentPort` 实现，`App.tsx` 一行都不用改。

开发期通过 Vite 代理转发 `/api`、`/ws`（→ fz）与 `/kviz`（→ kviz serve），因此两个后端仓库无需添加 CORS 中间件。**生产部署需要一个等价的网关做同样的路径转发。**

## 联调脚本

| 脚本 | 用途 |
|---|---|
| `integration/start-all.mjs` | 一键启动三个服务并注册 kviz MCP |
| `integration/register-kviz-mcp.mjs` | 通过 `POST /api/mcp` 注册 kviz stdio server（配置注入，不改后端代码） |
| `integration/smoke-test.mjs` | board ↔ fz 协议契约测试（REST + SSE + WS 回调），不依赖真实模型 |
| `integration/probe-real-model.mjs` | 探测真实模型的文本 / 多模态 / 工具调用三项能力 |
| `integration/mock-agent-model.mjs` | 脚本化 OpenAI 兼容模型，用于无凭据时驱动多轮工具链路 |

## 已知问题

- **卡片遮挡原文**：动画卡片放在框选位置，会盖住被选中的内容。
- **生产缺网关**：`/api`、`/ws`、`/kviz` 目前依赖 Vite dev proxy。
- **思考模式模型**：fz 的 `chat_stream` 若不回传 `reasoning_content`，`deepseek-flash` / `deepseek-reasoner` 这类思考模式模型在多轮工具循环中会失败（400 或输出预算被 reasoning 占满）。`deepseek-chat` 无此问题。
