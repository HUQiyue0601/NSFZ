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
4. Agent 渲染完成后反向回调 board，白板在框选位置生成一张动画卡片，顺序循环播放整条片段链。

## 结构

```
src/
├── App.tsx                    画布、工具栏、框选交互、生成流程编排
├── PdfPageShape.tsx           PDF 页 shape（canvas 渲染）
├── AnimationCardShape.tsx     动画卡片，支持 clips: string[] 片段链顺序循环播放
├── SelectionInputDialog.tsx   框选后的需求输入框
├── HistoryPanel.tsx           历史记录面板
├── pdfjs.ts                   pdfjs 统一入口（worker、cMap、标准字体、白底渲染）
└── agent/
    ├── port.ts                AgentPort 端口接口 —— 与具体后端无关
    ├── index.ts               装配点，按 VITE_AGENT_BACKEND 选择实现
    ├── mockAdapter.ts         离线实现
    ├── capture.ts             框选区域裁剪截图
    └── fz/                    fz-ctx-manager 适配层
        ├── protocol.ts        DTO 与常量
        ├── http.ts            REST 调用
        ├── events.ts          SSE 事件流订阅
        ├── bridge.ts          WS 前端工具桥（注册 place_animation_clip_<sid>）
        ├── bookSessions.ts    书籍 → 会话映射（localStorage 持久化）
        └── adapter.ts         AgentPort 实现，串起以上各通道
```

### 解耦约定

- `port.ts` 中不出现任何后端专有名词（没有 session、event、tool、REST、WS）。
- fz 的 URL、DTO、SSE 事件名、WS 协议**只允许出现在 `src/agent/fz/` 内**。
- 换后端只需新增一个 `AgentPort` 实现，`App.tsx` 不需要改动。

### 几个实现要点

- **pdfjs 必须配置 `cMapUrl` / `standardFontDataUrl`**。缺失时 CID 字体（中文 PDF 几乎全部）会渲染成纯空白，不报错也不出占位图。dev 期由 `vite.config.ts` 里的 `pdfjsAssets()` 插件提供静态中间件，build 期 emit 到 `dist/pdfjs/`。
- **透明片段的合成**。kviz 产出 VP9 + alpha 的 WebM，`AnimationCardShape` 的舞台与 video 都不设不透明底色，否则透明区域会变黑。
- **StrictMode 下的端口生命周期**。`AgentPort` 全应用只创建一份，effect 清理时不能立即 `dispose()`（StrictMode 会"挂载 → 清理 → 再挂载"），实现里推迟到下一个宏任务释放，重挂时取消。
- **会话级工具隔离**。fz 的前端工具按名字全局单例，因此工具名带会话 id（`place_animation_clip_<sid>`），避免多本书 / 多标签页互相串页。

## 已知问题

- 动画卡片放在框选位置，会遮住被选中的原文。
- `/api`、`/ws`、`/kviz` 依赖 Vite dev proxy，生产部署需要等价网关。
