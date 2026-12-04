"""The agent-facing DSL reference, served by ``kviz docs`` and MCP."""

from __future__ import annotations

DSL_REFERENCE = r"""
# kviz 剧本（clip spec）速查

一个 *clip* 是一段 1–12 秒的透明动画。JSON 顶层：

```json
{
  "title": "可选，用于清单",
  "canvas": {"width": 1080, "height": 720, "fps": 30},
  "theme": "paper",
  "objects": [ ... 静态/初始对象 ... ],
  "steps":   [ ... 动画 ... ],
  "tail": 0.3
}
```

`objects` 描述本片段**开始时**的每个对象状态；`steps` 描述动画以及动画结束后的状态。
会话（session）会自动把上一片段的结束状态作为本片段的 `initial` 对象注入，
所以第 N 段的首帧 == 第 N-1 段的末帧。

## 坐标系

* `at: [x, y]` 是画布上的**设计像素**，原点在左上角，`canvas.width` 固定映射到 10.8 个 manim 单位。
* 渲染分辨率改变时布局等比缩放（`--quality low` = 0.5x）。
* 对象默认放在画布中心；`align: "left" | "right"` 时 `at` 表示左/右锚点（文本类默认居中）。
  `plot` 由所属 `axes` 定位，`polygon`/`line`/`arrow`/`brace` 由自身的 `points`/`from`,`to`
  定位，这些类型通常不要写 `at`（显式写 `at` 时按包围盒中心绝对定位）。
* 字号 `font_px` 也是设计像素：正文 44、标题 84、注释 32 左右。实际字形高度约等于 `font_px`。

## 颜色

内置 token：`text` / `muted` / `accent` / `accent2` / `math` / `shape` / `good` / `bad` / `surface` / `border`。
也可直接写 `"#2563EB"`（可带 alpha：`"#2563EB80"`）。
`theme`：`paper`（浅底深字，白板默认）、`night`（深底浅字），或对象覆盖
`{"extends": "paper", "colors": {"accent": "#7C3AED"}, "font": "Noto Sans SC"}`。

## 对象类型

公共字段：`id`（必填，字母/数字/`_`/`-`/`.`）、`type`、`at`、`z`、`rotation`（度）、`scale`、`opacity`。

| type | 必填 | 主要可选字段 |
|---|---|---|
| `text` | `text` | `font_px`/`size`(`title|subtitle|body|small`)、`color`、`font`、`weight`(`normal|bold|light`)、`align`、`line_spacing`、`max_width`、`fit` |
| `math` | `tex`（字符串或字符串数组=多行） | `font_px`/`size`、`color`、`align`（需要 LaTeX） |
| `bullets` | `items`（字符串数组） | `font_px`、`color`、`bullet_color`、`gap_px`；配合 `"stagger": 0.2` 逐条出现 |
| `rect` | `w`,`h` | `radius`、`color`、`stroke_px`、`fill_color`、`fill_opacity` |
| `circle` | `r` | 同上 |
| `ellipse` | `w`,`h` | 同上 |
| `polygon` | `points: [[x,y],...]`（绝对坐标，≥3 点） | 同上 |
| `line` | `from`,`to` | `color`、`stroke_px`、`dashed` |
| `arrow` | `from`,`to` | 同上 + `tip_size`（像素） |
| `brace` | `from`,`to` | `direction`(`up|down|left|right`)、`label`、`color` |
| `dot` | 无 | `r`、`color` |
| `axes` | 无 | `w`、`h`、`x_range:[min,max]`、`y_range`、`x_step`、`y_step`、`numbers`、`color`、`x_label`、`y_label` |
| `plot` | `axes`(axes 对象 id) + `expr` 或 `points` | `domain:[a,b]`、`samples`、`color`、`stroke_px` |
| `bar_chart` | `values` | `labels`、`w`、`h`、`color`、`show_values`、`bar_opacity` |
| `image` | `src`（本地路径） | `w` 或 `h`（像素） |
| `svg` | `src` | 同上 |

`plot.expr` 只允许 `x`、数字、`+ - * / ** %`（`^` 也视为乘方）、比较、`sin cos tan exp log sqrt abs min max floor ceil sign clamp`、常量 `pi e tau`；不使用 Python eval。

## 动画 steps

每个 step：`{"op": ..., "target": "<id>", "run_time": 秒}`，另加该 op 的参数。

| op | 作用 / 参数 | 结束状态 |
|---|---|---|
| `write` | `Write`（文本/公式/线条）；`stagger` 按子元素错开 | 可见 |
| `create` | `Create`（矢量图形）；图片/图表退化为 `FadeIn` | 可见 |
| `fade_in` | `shift: [dx,dy]` 位移淡入 | 可见 |
| `fade_out` | 淡出并从后续状态移除 | 消失 |
| `move` | `to: [x,y]` 绝对移动（保持锚点） | `at` 更新 |
| `shift` | `by: [dx,dy]` 相对移动 | `at` 更新 |
| `scale` | `factor` | `scale` 累乘 |
| `rotate` | `degrees` | `rotation` 累加 |
| `color` | `color` 目标色 | `style.color` 更新 |
| `highlight` / `indicate` | `color`、`scale_factor` 闪烁强调 | 不变 |
| `circumscribe` | `color`、`buff_px` 画框强调 | 不变 |
| `morph` | `to: {type, ...}` 变形为另一个对象（保持 id） | 对象替换 |
| `wait` | `seconds` 停留（无 target） | 不变 |
| `group` | `steps: [...]`、`lag_ratio`、`run_time` 并行/错峰组合 | 逐个应用 |

约定：先 `fade_out` 再添加新内容是最常见的“翻页”手法；`tail` 是片段末尾停留时间（默认 0.3s）。

## 会话与续接

```
kviz init demo --width 1080 --height 720 --fps 30 --theme paper
kviz add demo --spec clip1.json
kviz add demo --spec clip2.json     # clip2 首帧 == clip1 末帧
```

* 每段的 `spec.json` 会保存注入后的完整对象列表，可独立复现。
* `session.json` 保存末态，`kviz info demo` 可查看。
* 接缝用像素级比较校验（`kviz verify demo`），不一致会报错并给出 diff 图。
* 片段链在播放端按顺序直接拼接播放即可；每段也可单独替换。

## 输出

| 格式 | 用途 |
|---|---|
| `webm` | VP9 + alpha，Chromium/Gecko `<video>` 直接透明播放（白板首选） |
| `png` | PNG 帧序列 + `frames/timeline.json`，宿主自己驱动（最通用） |
| `apng` | 动图 PNG，`<img>` 直接播，透明好但体积大 |
| `webp` | 动图 WebP，`<img>` 兜底 |
| `mov` | ProRes 4444，剪辑软件/Keynote |
| `mp4` | 压到纯色底，兼容性兜底（无 alpha） |

清单 `clip.json` 含：像素尺寸、fps、帧数、时长、`bbox`、alpha 状态、首末帧 sha256、
各格式路径、`chain` 校验结果、`embed` HTML 片段。

## 嵌入示例

```html
<!-- 透明视频，Chromium/Electron 白板 -->
<video src="clip.webm" autoplay muted loop playsinline width="1080"></video>

<!-- PNG 序列：读取 frames/timeline.json 后按 fps 切帧 -->
<img data-kviz-timeline="frames/timeline.json" width="1080" />
```
"""


def dsl_reference() -> str:
    return DSL_REFERENCE.strip() + "\n"
