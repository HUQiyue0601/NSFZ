# 03 · Agent 使用指南

面向「由 Agent 连续产出动画片段」的工作流。人类读者也可按此手工操作。
完整字段表见 `kviz docs`（也作为 MCP 资源 `kviz://docs/dsl` 提供）。

---

## 0. 30 秒上手

```powershell
uv venv --python 3.12
uv pip install -e .
kviz setup-tex            # 可选：需要数学公式时，装进 .venv/tinytex
kviz doctor               # 确认 manim / ffmpeg / latex / 字体

kviz init pythagoras --width 1080 --height 720 --fps 30 --theme paper
kviz add pythagoras --spec examples/specs/pythagoras/01-title.json
kviz add pythagoras --spec examples/specs/pythagoras/02-formula.json
kviz verify pythagoras
kviz serve --port 8765     # 打开 http://127.0.0.1:8765/ 看片段画廊
```

Python：

```python
from kviz import Session

s = Session.create("demo", canvas={"width": 1080, "height": 720, "fps": 30})
r1 = s.add_clip({
    "title": "引入",
    "objects": [{"id": "t", "type": "text", "text": "勾股定理", "size": "title"}],
    "steps": [{"op": "write", "target": "t"}, {"op": "wait", "seconds": 0.4}],
}, quality="medium", formats=["webm", "png"])
print(r1["formats"]["webm"]["path"], r1["chain"])
```

## 1. MCP 接入

`kviz mcp` 通过 stdio 提供 MCP 服务（UTF-8、换行分隔 JSON-RPC 2.0），
工具列表见 §6。

宿主需要知道三样东西才能把本安装挂上去：**可执行文件、工作目录、以及 kviz 读取的
环境变量**。这三样不要手写 —— 只有本安装自己算得准（入口在 venv 里且通常不在 PATH
上；sessions 根由 `default_root()` 决定；TeX 位置必须来自 `render.tex_bin()`，
宿主侧复刻它会遮蔽掉本来可用的 TeX）。让 kviz 自己报：

```powershell
kviz --home D:/path/to/workspace/.kviz mcp-config
```

输出是**宿主中立**的 JSON：

```json
{
  "kviz": "0.1.0",
  "server": {
    "name": "kviz", "transport": "stdio",
    "command": "D:/path/to/.venv/Scripts/kviz.exe", "args": ["mcp"],
    "cwd": "D:/path/to/workspace/.kviz",
    "env": { "KVIZ_HOME": "D:/.../.kviz", "KVIZ_TEX_BIN": "D:/.../tinytex/..." },
    "recommended_tool_timeout_s": 900,
    "tool_count": 11
  },
  "notes": []
}
```

按宿主自己的配置格式映射即可，例如（`env` 两项都要带上；`KVIZ_TEX_BIN` 仅在未装 TeX 时缺省）：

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

宿主若支持单次工具调用超时，映射 `recommended_tool_timeout_s`（900 秒）：一段 2–8 秒的
片段也要跑 manim + ffmpeg，分钟级正常；很多宿主默认 300 秒会把健康的长渲染拦腰掐断。

四个容易踩的点：

- `--home` 是 argparse 的**全局**选项，必须写在子命令**前面**（`kviz mcp-config --home X` 会报错）；
- 命令会顺手 `mkdir` 出 `KVIZ_HOME` —— 宿主要把 `cwd` 直接交给 spawn，目录不存在就是硬失败；
- 用 `tool_count` 做二次校验：**connected 但 0 个工具**是真实发生过的事故，别只看状态。
  此外自带注册器的宿主会把它当**硬校验**（数量不等即拒绝注册），加/删 MCP 工具时要同步更新；
- 自报的 `command`/`cwd` 都是绝对路径，注册进宿主配置后**换机器或换 venv 必须重跑**
  `mcp-config` 并重新注册。

`KVIZ_HOME` 决定会话目录（默认 `./.kviz`）。注册后建议先调用
`kviz_capabilities`，再调用 `kviz_docs` 读取 DSL。

## 2. 推荐工作流

1. **探测能力**：`kviz_capabilities` / `kviz doctor`。确认 `latex.available`、`formats.*.available`、默认中文字体。
2. **建会话**：`kviz_create_session`，一次定好画布、fps、主题（`paper` 浅色白板 / `night` 深色）。
3. **写片段**：一次一个知识点，2–8 秒；`kviz_add_clip` 会立即渲染并返回路径。
4. **看图自检**：`kviz_preview`（MCP 返回 PNG image block）或读 `first.png` / `last.png`。
5. **继续下一段**：直接追加；上一段对象会自动保留，末帧即本段首帧。
6. **校验与导出**：`kviz_verify`；需要其它格式时 `kviz_export`。
7. **交给宿主**：读 `clip.json` 的 `artifacts` / `embed`，或把整个 `clips/000N` 目录拷给白板。

## 3. 片段设计建议

- **一屏一重点**：标题 + 一个图/公式/列表；超过 8 秒就拆成多段。
- **留白**：画布 1080×720 时左右至少留 48px；标题 y≈100，副标题 y≈180，主体区 240–660。
- **字号**（设计像素）：标题 84、副标题 60、正文 44、注释 32、公式 52。
- **颜色**：优先 token（`text/muted/accent/accent2/math/shape/good/bad`），不要再手写相近色。
- **动效**：文本 `write`、图形 `create`、出现 `fade_in`、切换先 `fade_out` 再加新对象；
  强调用 `highlight`/`circumscribe`，不要整段反复闪。
- **节奏**：每步 `run_time` 0.6–1.2s；`wait` 0.3–0.8s；`tail` 默认 0.3s。

### 三个常用菜谱

**逐步揭示**

```json
{"objects": [
  {"id": "q", "type": "text", "text": "为什么 a²+b²=c²？", "at": [540, 260], "size": "subtitle"},
  {"id": "l1", "type": "text", "text": "① 面积法", "at": [300, 380], "align": "left", "size": "body"},
  {"id": "l2", "type": "text", "text": "② 相似三角形", "at": [300, 470], "align": "left", "size": "body"}
], "steps": [
  {"op": "write", "target": "q"},
  {"op": "fade_in", "target": "l1"},
  {"op": "fade_in", "target": "l2"}
]}
```

**替换内容（同一位置翻页）**

```json
{"objects": [{"id": "old", "type": "text", "text": "旧结论", "at": [540, 360]}],
 "steps": [
   {"op": "fade_out", "target": "old"},
   {"op": "write", "target": "new"}
 ]}
```
（`new` 需在 objects 中定义，`at` 与 `old` 相同。）

**变形/改写**

```json
{"steps": [
  {"op": "morph", "target": "eq",
   "to": {"type": "math", "tex": "(a+b)(a-b)", "at": [540, 380], "color": "accent"}}
]}
```

## 4. 续接规则与陷阱

| 规则 | 说明 |
|---|---|
| 第 N 段首帧 = 第 N-1 段末帧 | 自动注入上一段末态对象（`initial`），无需重复声明 |
| 新对象必须先被「揭示」 | 每段的新对象第一次出现必须是 `write`/`create`/`fade_in`；否则它会在首帧就出现，破坏接缝（strict 模式下渲染前报错） |
| 新对象 id 不可与现存对象重复 | 要改现有对象：用 step 动画或 `morph`；`fade_out` 后该 id 从状态中移除，可重新添加 |
| 继承对象可直接动画 | 例如第二段 `{"op":"color","target":"title"}` |
| 绝对几何对象不要写 `at` | `polygon`/`line`/`arrow`/`brace` 用自身的 `points`/`from,to`；`plot` 由所属 `axes` 定位。显式写 `at` 表示按包围盒中心绝对定位 |
| `morph` 保持 id | 目标规格写 `type/tex/...`；不给 `at` 则保持源锚点 |
| 接缝严格校验 | 不一致默认抛错并写 `chain_diff.png`；`--no-strict` / `strict: false` 只告警 |
| 跨机器字体差异 | 换机会让像素哈希变化；迁移环境后重新渲染，或先接受 `--no-strict` |

> **从「别人做好的动画」续接**：本工具无法反解任意视频的状态。可行做法是把上一段
> 末帧作为 `image` 对象铺在底层（`{"id":"bg","type":"image","src":"prev-last.png",
> "w":1080}`），再叠加新内容；这属于规划中的 `raster` 续接模式。

## 5. 输出与清单

一次 `add_clip` 产出：

```
clips/0002/
  clip.json        # 权威清单（Agent/宿主读这个）
  clip.webm        # VP9 + alpha（默认）
  frames/          # PNG 序列 + timeline.json（默认）
  poster.png       # 缩略图（内容最多的帧）
  first.png last.png
  spec.json plan.json
```

`clip.json` 关键字段：`duration`、`fps`、`pixel`、`transparent`、`alpha`、`bbox`、
`formats.{webm,png,apng,...}`、`first_frame_sha256`、`chain`、`artifacts`、`embed`。

格式选择：浏览器/Electron → `webm`；任意宿主自绘 → `png`；只支持 `<img>` → `apng`/`webp`；
剪辑软件 → `mov`；只收 MP4 的平台 → `mp4`（会压到纯色底，不是透明）。

## 6. MCP 工具

| 工具 | 用途 | 只读 |
|---|---|---|
| `kviz_capabilities` | 环境、格式、字体、LaTeX | ✅ |
| `kviz_create_session` | 建会话（画布/fps/主题） | |
| `kviz_add_clip` | 追加并渲染片段（核心） | |
| `kviz_render_spec` | 独立渲染（不入会话） | |
| `kviz_list_sessions` / `kviz_get_session` | 会话列表/详情 | ✅ |
| `kviz_get_clip` | 片段完整清单 | ✅ |
| `kviz_verify` | 逐像素校验接缝 | ✅ |
| `kviz_export` | 追加输出格式 | |
| `kviz_docs` | DSL + 环境说明 | ✅ |
| `kviz_preview` | 返回首/末帧图片 | ✅ |

资源：`kviz://docs/dsl`、`kviz://capabilities`、`kviz://session/<name>`。

## 7. 错误与排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `unknown colour token` | 用了未定义的 token | 用 hex 或 `kviz docs` 里的 token |
| `step target must be ... known ids` | id 拼错/未定义 | 检查 objects 的 id |
| `object id 'x' already exists in the session state` | 重复添加同 id | 用 step 动画它，或换 id |
| `are not revealed by write/create/fade_in` | 新对象没有开场动画 | 给它一个 `write`/`create`/`fade_in`；或 `--no-strict` |
| `cannot fade out axes ... plot(s) still reference it` | 坐标轴被曲线引用 | 先 `fade_out` 曲线，再淡出坐标轴 |
| `chain seam mismatch ... chain_diff.png` | 状态回放/字体漂移 | 打开 diff 图；必要时 `--no-strict` 并检查字体 |
| `LaTeX ... not found` | 未装 LaTeX 又用 `math` | `kviz setup-tex` 或改用 `text` |
| `ffmpeg is required` | ffmpeg 不在 PATH | 安装 ffmpeg 或设 `--ffmpeg` |
| `manim timeout` | 片段过长/分辨率过高 | 降低 `quality`，拆分片段 |
| 中文变方块 | 字体缺失 | `kviz doctor` 看默认字体；对象里显式 `font` |

退出码：`0` 成功、`2` 规格/会话错误、`3` 渲染/编码错误、`4` 接缝校验失败。

## 8. 性能与批量

- 草稿用 `--quality low`（0.5×/15fps），确认后再 `--quality medium` 重渲。
- 同一 spec 重复提交会命中幂等缓存（`reused: true`），不会重复渲染。
- 多段批量：`kviz batch jobs.json`（串行，逐条打印进度）；每段独立子进程，后续可加并行。
- LaTeX 首次渲染较慢，之后命中 `media/Tex` 缓存；同一公式跨片段会复用。
