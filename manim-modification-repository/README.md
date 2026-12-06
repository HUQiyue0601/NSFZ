# kviz · 面向 Agent 的知识可视化动画工具

基于 [manim](https://www.manim.community/) 的**短动画片段**工具：透明无底色、可连续追加（链式片段）、
JSON 剧本 + CLI + MCP，为「笔记软件 / 白板贴入动画辅助讲解」而设计。

```
Agent ──JSON spec──► kviz ──manim──► RGBA 帧 ──ffmpeg──► WebM(alpha) / PNG 序列 / APNG / MOV
                      │
                      └── session.json：末态对象 ──► 下一段从末帧继续（像素级校验）
```

| 原方案（manim 默认用法） | kviz |
|---|---|
| 面向完整视频 | 1–12 秒短片段，可批量 |
| 人类写 Python Scene | 受限 JSON DSL + CLI + MCP |
| 默认黑底/白底视频 | 透明 alpha，多格式导出 |
| 一次渲完 | 片段链：第 N 段首帧 = 第 N-1 段末帧 |
| 手工检查 | alpha/时长/接缝像素校验 + 清单 |

## 效果预览

![kviz 片段画廊：透明 WebM 在 Chromium 里与棋盘格背景正确合成](docs/media/gallery.png)

| 直角三角形 | 坐标曲线 | 中文字体柱状图 |
|---|---|---|
| ![勾股定理三角形](docs/media/pythagoras-triangle.png) | ![sin 曲线](docs/media/pythagoras-graph.png) | ![柱状图](docs/media/pythagoras-chart.png) |

（以上均为 1080×720、透明背景；预览图来自 `kviz serve` 画廊与 `poster.png`。）

## 特性

- **透明输出**：PNG 序列为母版；WebM VP9 alpha、APNG、动图 WebP、ProRes 4444、纯色底 MP4 一次渲染多格式导出。
- **可续接**：会话保存上一段末态，新片段自动从末帧继续；接缝逐像素比对，不一致直接报错。
- **Agent 友好**：`kviz docs` 自描述 DSL；MCP 11 个工具（含返回 PNG 的 `kviz_preview`）；错误信息带可用值与 id 列表。
- **中文优先**：Pango 文本 + 自动 CJK 换行 + 字体探测；数学公式走隔离的 TinyTeX（装在 `.venv/tinytex`）。
- **幂等/缓存**：同 spec 重复提交直接复用；每段独立子进程，便于并行。
- **可嵌入**：`clip.json` 含 `embed` HTML、`bbox`、时长、alpha 状态；提供 `web/kviz-player.js`（PNG 序列 canvas 播放器）与 `kviz serve` 画廊。

## 环境

已在 Windows 实测：uv 0.12 + Python 3.12 + manim 0.22.1 + ffmpeg 9 + TinyTeX 2026。
Linux/macOS 需自行提供 ffmpeg 与可选 LaTeX；`kviz setup-tex` 目前只自动化 Windows（TinyTeX 静默解压）。

```powershell
uv venv --python 3.12
uv pip install -e ".[dev]"
kviz doctor          # 检查 manim/ffmpeg/latex/字体
kviz setup-tex       # 可选：需要 MathTex 时，把 TinyTeX 装进 .venv/tinytex
```

## 快速开始

```powershell
kviz init demo --width 1080 --height 720 --fps 30 --theme paper
kviz add demo --spec examples/specs/pythagoras/01-title.json
kviz add demo --spec examples/specs/pythagoras/02-formula.json
kviz info demo
kviz verify demo
kviz serve --port 8765     # 打开 http://127.0.0.1:8765/ 看透明片段
```

最小片段（`clip.json`）：

```json
{
  "objects": [{"id": "t", "type": "text", "text": "勾股定理", "size": "title"}],
  "steps": [{"op": "write", "target": "t"}, {"op": "wait", "seconds": 0.5}],
  "tail": 0.3
}
```

Python：

```python
from kviz import Session
s = Session.create("demo", canvas={"width": 1080, "height": 720, "fps": 30})
r = s.add_clip({
    "objects": [{"id": "t", "type": "text", "text": "勾股定理", "size": "title"}],
    "steps": [{"op": "write", "target": "t"}],
})
print(r["formats"]["webm"]["path"], r["chain"])
```

## MCP 接入

不要手写下面的配置 —— 让本安装自己报（入口在 venv 里、通常不在 PATH 上；sessions
根由 `default_root()` 决定；TeX 位置必须来自渲染器同款判定 `render.tex_bin()`）：

```powershell
kviz --home D:/path/to/workspace/.kviz mcp-config   # 宿主中立的 JSON
```

输出 `server.{command,args,cwd,env,recommended_tool_timeout_s,tool_count}`，按宿主的
配置格式映射即可。`mcp-config` 会顺手建好 `KVIZ_HOME`；`--home` 是全局选项，必须写在
子命令前面。下面是一个概念等价的 `mcpServers` 示例（`env` 里那两项都要带上，`KVIZ_TEX_BIN`
在没装 TeX 时才缺省）：

```json
{
  "mcpServers": {
    "kviz": {
      "command": "D:/path/to/.venv/Scripts/kviz.exe",
      "args": ["mcp"],
      "cwd": "D:/path/to/workspace/.kviz",
      "env": {
        "KVIZ_HOME": "D:/path/to/workspace/.kviz",
        "KVIZ_TEX_BIN": "D:/path/to/.venv/tinytex/TinyTeX/bin/windows"
      }
    }
  }
}
```

宿主若支持"单次工具调用超时"，请映射 `recommended_tool_timeout_s`（900 秒）：渲染一段
2–8 秒的片段也要跑 manim + ffmpeg，分钟级属正常；不少宿主默认 300 秒，会把健康的长渲染
拦腰掐断。

工具：`kviz_capabilities` / `kviz_create_session` / `kviz_add_clip` / `kviz_render_spec` /
`kviz_list_sessions` / `kviz_get_session` / `kviz_get_clip` / `kviz_verify` / `kviz_export` /
`kviz_docs` / `kviz_preview`。资源：`kviz://docs/dsl`、`kviz://capabilities`、`kviz://session/<name>`。

## 输出与目录

```
.kviz/sessions/<name>/
  session.json
  clips/0001/
    clip.json      # 权威清单
    clip.webm      # VP9 alpha
    frames/        # PNG 序列 + timeline.json
    poster.png     # 缩略图（内容最多的一帧）
    first.png last.png
    spec.json plan.json render.log
```

| 格式 | 场景 | 说明 |
|---|---|---|
| `webm` | Chromium/Electron 白板 | VP9 + alpha，最小 |
| `png` | 任意宿主自绘 | 无损，`timeline.json` 给播放器 |
| `apng` / `webp` | 只支持 `<img>` | 透明好，体积大 |
| `mov` | 剪辑软件/Keynote | ProRes 4444 |
| `mp4` | 只收 MP4 的平台 | 压到纯色底，无 alpha |

## 文档

- [01 · Manim 技术调研](docs/01-manim-技术调研.md)（细版：[核心机制](docs/01a-manim-core.md)、[生态与格式](docs/01b-manim-ecosystem.md)）
- [02 · 方案设计](docs/02-方案设计.md)（含对需求的质疑与取舍）
- [03 · Agent 使用指南](docs/03-Agent使用指南.md)
- [04 · 白板接入](docs/04-白板接入.md)
- [05 · Git 提交说明](docs/05-提交说明.md)

## 示例

```powershell
uv run python examples/build_demo.py --quality medium --formats webm,png
```

生成 `pythagoras`（标题/三角形/公式/坐标曲线/柱状图）与 `equation`（公式 morph/要点列表）两个会话，
每个会话自动做接缝校验。

## 状态与限制

- 已验证：透明 PNG/WebM（`alpha_mode=1`）、链式接缝逐像素一致、中文文本、MathTex（TinyTeX）、多格式导出、MCP 握手。
- `kviz setup-tex` 仅 Windows 自动化；其它平台请装 TeX Live 并设 `KVIZ_TEX_BIN`。
- 续接基于「状态重放」，无法反解外部视频；跨机器字体差异会使严格接缝校验失败（可 `--no-strict`，或用末帧图片垫底的 raster 模式，规划中）。
- 批量目前串行；无音频；复杂 3D/化学结构需扩展 DSL。

## 目录

```
src/kviz/     核心包（spec/build/scene/render/encode/session/state/verify/cli/mcp/serve）
examples/     示例剧本与构建脚本
web/          PNG 序列播放器 + 单片段播放页
docs/         调研、设计、Agent 指南、白板接入
tests/        单元 + 集成（pytest -m slow 跑真实渲染）
```

MIT License.
