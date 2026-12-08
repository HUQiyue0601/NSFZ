# board

NSFZ 的前端白板：导入书籍 PDF，框选任意区域并写下需求，由 Agent 生成讲解动画并作为卡片放回白板。

技术栈：React 19 + TypeScript + Vite 8 + tldraw 5 + pdfjs-dist 6。

## 运行

```bash
npm install
npm run dev        # http://localhost:5173
npm run build      # tsc -b && vite build
npm run lint       # oxlint
```

默认连接真实后端（fz-ctx-manager + kviz）。三个服务用仓库根目录的脚本一起起：

```bash
node ../integration/start-all.mjs
```

## 环境变量

复制 `.env.example` 为 `.env.local` 后按需修改：

| 变量 | 取值 | 说明 |
|---|---|---|
| `VITE_AGENT_BACKEND` | `fz`（默认）/ `mock` | 选择 Agent 端口的实现。`mock` 为离线演示，不依赖任何后端 |

Vite 代理的目标地址（`FZ_ORIGIN` / `KVIZ_ORIGIN`）在 `vite.config.ts` 里，默认为 `http://127.0.0.1:8300` 与 `http://127.0.0.1:8765`。

## 使用流程

1. **导入书本(PDF)** —— 选一个 PDF，每页生成一个 `pdf-page` shape；同时为这本书准备好后端会话（按文件指纹复用，重复导入不会重复上传）。
2. **框选文字** —— 在页面上拖一个矩形，弹出需求输入框。
3. 提交后，board 裁出框选区域的截图（与需求文本一起作为多模态内容发给 Agent），状态栏实时显示 Agent 的工具调用进度。
4. Agent 渲染完成后反向回调 board，白板在**框选区域右侧**生成一张动画卡片，顺序循环播放整条片段链。

## 结构

```
src/
├── App.tsx                    画布、工具栏、框选交互、生成流程编排
├── PdfPageShape.tsx           PDF 页 shape（canvas 渲染）
├── AnimationCardShape.tsx     动画卡片，支持 clips: string[] 片段链顺序循环播放
├── SelectionInputDialog.tsx   框选后的需求输入框
├── HistoryPanel.tsx           历史记录面板
├── pdfjs.ts                   pdfjs 统一入口（worker、cMap、标准字体、白底渲染）
├── persist.ts                 刷新持久化：PDF 原始数据（IndexedDB）+ 对话/历史（localStorage）
└── agent/
    ├── port.ts                AgentPort 端口接口 —— 与具体后端无关
    ├── index.ts               装配点，按 VITE_AGENT_BACKEND 选择实现
    ├── mockAdapter.ts         离线实现
    ├── capture.ts             框选区域裁剪截图
    └── fz/                    fz-ctx-manager 适配层
        ├── protocol.ts        DTO 与常量
        ├── http.ts            REST 调用
        ├── events.ts          SSE 事件流订阅
        ├── bridge.ts          WS 前端工具桥（注册 place_animation_clip_<sid>_<tabId>）
        ├── bookSessions.ts    书籍 → 会话映射（localStorage 持久化）
        └── adapter.ts         AgentPort 实现，串起以上各通道
```

### 解耦约定

- `port.ts` 只描述领域动作（准备书籍会话、发起生成、上报进度），**不含任何具体后端的 URL、DTO、事件名或协议**。
- fz 的 URL、DTO、SSE 事件名、WS 协议**只允许出现在 `src/agent/fz/` 内**。
- 换后端只需新增一个 `AgentPort` 实现，`App.tsx` 不需要改动。

### 进度事件

`AgentPort.generate` 通过 `ProgressEvent` 上报进度，App 据此驱动状态栏与提示条：

| kind | 含义 | 界面表现 |
|---|---|---|
| `status` | 阶段说明 | 状态栏 |
| `assistant` | Agent 回复增量 | 状态栏（只显示尾部） |
| `reasoning` | 思考过程增量（仅思考模式模型） | 正式回复开始前占用状态栏，避免长时间静默 |
| `tool` | 工具调用 / 返回 | 状态栏 |
| `truncated` | 本轮输出被截断 | 独立提示条（常驻，不被后续状态覆盖） |
| `error` | 运行出错 | 状态栏 |

### 几个实现要点

- **pdfjs 必须配置 `cMapUrl` / `standardFontDataUrl`**。缺失时 CID 字体（中文 PDF 几乎全部）会渲染成纯空白，不报错也不出占位图。dev 期由 `vite.config.ts` 里的 `pdfjsAssets()` 插件提供静态中间件，build 期 emit 到 `dist/pdfjs/`。
- **同一份 PDF 只开一个文档**。`pdfjs.ts` 按 url 共享 `PDFDocumentProxy` 并做引用计数：每个页面 shape 与每次框选截图都 `acquire`/`release`，归零后**延迟**销毁文档与它的 Web Worker（立即销毁会打断正在飞行的渲染，表现为页面永久停在"正在加载"）。加载失败时也必须销毁，否则 worker 永久泄漏。导入时用来读页面尺寸的那份临时文档读完立即销毁。PDF 的 blob URL 现在由 `persist.ts` 按书籍指纹缓存（shape 里不再存地址），换书时先删掉旧书的页面 shape、再 `forgetPdf()` 释放旧 URL。
- **透明片段的合成**。kviz 产出 VP9 + alpha 的 WebM，`AnimationCardShape` 的舞台与 video 都不设不透明底色，否则透明区域会变黑。
- **StrictMode 下的端口生命周期**。`AgentPort` 全应用只有一份（模块级单例），effect 清理时不能立即 `dispose()`（StrictMode 会"挂载 → 清理 → 再挂载"），实现里推迟到下一个宏任务释放，重挂时取消。
- **工具名全局唯一**。fz 的前端工具注册表是全局单例，反向调用只投递给第一个持有该名字的连接，因此工具名是 `place_animation_clip_<会话id>_<标签页随机后缀>` —— 只按会话命名的话，两个标签页打开同一本书会撞名。后缀只解决"不撞名"，模型仍可能选错，所以工具描述会显式写出本连接的全名，并要求参数带 `session_id` 由前端二次校验。
- **本轮与历史事件靠事件 id + run_id 双重区分**。每轮订阅 SSE 前都先回放历史确立基线，`id <= 基线` 的事件一律丢弃；排空失败（事件流不可达）时直接报错。**每轮都要重新排空**：上一轮在工具回调到达时就结算，尾事件（`tool.result` / `run.done`）往往还没被消费，基线偏低会让它们被当成本轮事件。此外，终止事件必须在本轮 `run.started` 到达之后才被接受 —— 后端没有取消接口，被取消/超时的上一轮仍会补发 `run.done`。
- **结算后要读完尾事件再断开**。工具回调到达即代表用户已拿到片段，但后端还会补发尾事件；立刻 abort 会让 `lastEventId` 停在半截，污染下一轮基线。
- **提交前等后端空闲**。fz 没有取消 run 的接口，前端取消或超时后后端仍在跑，直接发消息会吃 409。board 会在提交前轮询 `GET /api/sessions/{id}` 的 `running` 字段。
- **片段地址只认同源 `/kviz/` 且以 `.webm` 结尾**。board 校验回调参数时要求同源、位于 `/kviz/` 之下、扩展名为 `.webm`，且单条链最多 12 段：片段地址来自模型输出，而模型可被 PDF 正文诱导（提示注入），放行跨源地址等于让用户浏览器加载任意远程媒体；后端 MCP 图片资产（`/api/assets/*.png`，kviz_preview 的抽帧预览）不是可播放片段，同样会被拒绝。
- **取消要从一开始就响应**。前置阶段（解析会话、等工具注册、等后端空闲、排空历史）都可能耗时数秒到数十分钟，每个 await 前后都要复查 `signal.aborted`；`waitForBackendIdle` 的 catch 必须先判 aborted —— 吞掉 AbortError 会让"已取消"的界面继续跑满超时，UI 假死到超时为止（现在总超时 6 小时，用户可随时取消）。
- **REST 调用不设任何兜底超时**。`POST /book` 不只是传输：后端会逐页 `extract_text` 并抽取全部图片（`books.py`），图片多的大 PDF 可能跑很久。任何写死的上限都会把「后端还在正常处理」误报成「后端没响应」—— 60s 的上限就曾把一次正常的大 PDF 导入掐断并报「请确认 fz-ctx-manager 仍在运行」。请求的终止只由调用方的 `signal` 决定（生成路径有取消按钮），后端挂死时由用户主动取消，而不是由前端替用户判断「等够了」。
  - ⚠️ 代价：导入阶段（`App.tsx` 的 `ensureBookSession`）目前**没有**接 signal，也没有取消入口。后端真的挂死时，状态栏会一直停在「正在准备后端会话…」，PDF 仍可本地查看但无法生成动画，只能刷新页面。生成阶段不受影响（有取消按钮）。
- **等待后端空闲的上限要大于 kviz 的工具超时**。被取消/超时的那一轮，后端最多还要跑一整个工具调用（`tool_timeout: 900`）才会结束；上限设得比它短，用户取消后紧接着再提交必然失败。最坏情况是 `max_agent_steps(16) × (tool_timeout 900s + 模型调用约 300s)` ≈ 5.3 小时，因此 `RUNNING_WAIT_MS` 设为 6 小时，并每 15 秒给一次进度反馈 —— 否则界面看起来像卡死。
- **fz 重启会让事件 id 空间重置**。`events.py` 用 `itertools.count(1)` 且 id 不落盘，`Session.from_dict` 也不恢复 `bus`（`sessions.py:24/36-43`）—— 重启后事件总线是全新的空 `EventBus`，seq 从 1 重新开始。board 的 `lastEventId` 仍是旧的高位值，按 `after_id` 订阅会被后端全部丢弃，表现为「生成永远不交付」。适配层在排空历史时若一条事件都没收到，会用 `probeRestart()` 从 `after_id=0` 再回放一次并比较**最大** id：追不平已知值即判定重启，基线归零后重排。
  - 判据必须是 `maxId < known` 而不是 `minId < known` —— 只要会话有 ≥2 条历史事件，`minId`（通常就是 1）必然小于 `known`，会让**每一轮**都误判为重启并全量重排。
- **生成总超时必须大于 kviz 的单次工具超时**。`GENERATE_TIMEOUT_MS` 设为 6 小时（按 16 步 × (900s 工具 + 300s 模型) ≈ 5.3 小时的最坏轮次留余量），而不是 10 分钟 —— 10 分钟小于 `tool_timeout: 900` 秒，单次 `kviz_render_spec` 渲染久一点就会被前端掐断，而后端 run 仍在继续（fz 没有取消接口），用户既拿不到结果，下一轮提交还得先等后端空闲。超时与用户取消走同一个 controller，但错误信息会区分。
- **截图阶段也要响应取消**。`captureSelection` 接受 `signal`，逐页光栅化前后都复查 `aborted`；`App.tsx` 在截图后也复查一次。不接信号的话，多页截图（每页要重新渲染）期间点取消仍会截完，随后的 `setStatus` 还会把「已取消」的提示覆盖掉。
- **刷新后画板不丢**：`<Tldraw persistenceKey>` 把文档增量同步进 IndexedDB；PDF 原始数据由 `persist.ts` 另存一份，shape 里只留 `meta.bookKey`，渲染时按需取 URL。
- **blob URL 绝对不能写进 shape**。文档是跨标签页共享的（tldraw 用 BroadcastChannel 同步），A 写入自己的 `blob:` URL，B 收到远端变更后发现不是自己的、再写回，两边会无限重建整份 PDF。所以 URL 只存在于各标签页内存里的 `bookKey → url` 映射中。
- **换书要遍历所有 tldraw 页清理 `pdf-page`**：只删当前页会把旧书的页面留在其它页上，`meta.bookKey` 也会污染后续框选。
- **框选模式的位移拦截只对 `source === 'user'` 生效**：`registerBeforeChangeHandler` 对所有来源都会触发，无差别返回 `prev` 会把另一个标签页的远端变更也丢掉，文档直接分叉。

## 已知问题

- **本地缓存清掉后需要重新导入**：画板结构、对话、PDF 原始数据都存在这台浏览器里（IndexedDB + localStorage）。换浏览器、无痕模式、清站点数据、或浏览器在存储压力下驱逐站点数据后，形状还在但页面会显示「请重新导入」。
- **同一浏览器的不同域名是两套缓存**：`localhost:8090` 与 `frp-six.com:38227` 各自保存在自己的源下，互不可见。
- `/api`、`/ws`、`/kviz` 依赖 Vite dev proxy，生产部署需要等价网关。
- board 不消费后端的 `/api/assets` 图片资产（kviz_preview 抽帧），卡片只播放 `/kviz` 下的 WebM 片段。
- 片段是 VP9 + alpha 的 WebM，Safari 不支持透明合成（会显示为不透明底），board 未做降级。
