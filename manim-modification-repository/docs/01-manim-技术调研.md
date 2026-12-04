# 01 · Manim 技术调研（简明版）

> 调研日期：2026-12-05 · 基线：**Manim Community v0.22.1**（PyPI 稳定版，2026-10-27）
> 证据标记：**【文档】** 官方文档 · **【源码】** 读 v0.22.1 源码 · **【实测】** 本机 uv 环境实测 · **【推断】** 推导待验证。
> 本文是「原仓库技术文档」；两篇带完整来源的细版见 [01a 核心机制](./01a-manim-core.md)、[01b 生态与透明交付](./01b-manim-ecosystem.md)。

---

## 0. 结论先行

| 问题 | 结论 |
|---|---|
| 用哪个版本 | **manim 0.22.1**（`--format` 统一、编码器可配）；0.30.0a1 是预发布，不作基线。 |
| 与 3b1b/ManimGL 的关系 | CE 是 2020 年从 `3b1b/manim` fork 的社区版；ManimGL 是 OpenGL-first 的另一套 API，**不兼容、不可混用**。 |
| 渲染链路 | `Scene.construct()` → Mobject 图（Bézier/numpy）→ Cairo 光栅化 RGBA 帧 → **PyAV** 编码为视频；PNG 走 PIL。 |
| 透明背景 | 原生支持：`-t` 把 camera 背景 alpha 置 0。0.22 透明默认容器是 `.mov`（`qtrle/argb`，**不是 ProRes 4444**）；MP4+alpha 被拒绝。 |
| 我们要的透明交付 | **PNG 序列（无损 RGBA）→ 自己用 ffmpeg 编码 WebM VP9 alpha / APNG / ProRes 4444**。实测可行，且一次性渲染可多格式分发。 |
| 中文文本 | `Text` 走 Pango（manimpango）+ 系统字体，无需 LaTeX。**实测** `font="Microsoft YaHei"` 正常。 |
| 数学公式 | `MathTex/Tex` 需要 LaTeX + dvisvgm（TinyTeX 约 74 MB），默认模板不支持 CJK。**实测** TinyTeX 可隔离安装在 `.venv/tinytex`。 |
| 作为库调用的坑 | 0.22 在 `Scene.__init__` 固化输出设置；必须在 `tempconfig`/CLI 内先定透明与格式，再实例化 Scene。 |
| 续接已结束动画 | **不能 pickle Scene**（Camera/Renderer 持有 Cairo 上下文）。可行路线：序列化「剧本 + 状态」重放，或用末帧 PNG 垫底；官方 `-n` 只裁剪输出范围，不提供断点续渲。 |

---

## 1. 版本与生态定位

| 维度 | Manim Community (CE) | ManimGL (3b1b) |
|---|---|---|
| 包 / 导入 / CLI | `manim` / `from manim import *` / `manim render` | `manimgl` / `from manimlib import *` / `manimgl` |
| 渲染器 | 默认 **Cairo**（CPU），可选 OpenGL | **OpenGL-first**，实时交互更强 |
| 文档与插件 | 文档完整、有插件系统（`manim plugin`） | 文档以 docstring 为主、API 变动快 |
| 最新版本 | **0.22.1**（2026-10-27） | 1.7.2（2024-12） |
| 许可 | MIT | MIT |

0.22 的关键变化【源码/文档】：`--format` 成为唯一输出选择（取代 `--write_to_movie`/`-g`/`-i`）；
引入 `Manager` 生命周期（`setup → construct → tear_down → post_construct`）；
**输出配置在 Scene 构造时快照**；透明输出默认 `mov`。

## 2. 架构与渲染链路

| 层 | 代表类 | 职责 |
|---|---|---|
| 场景 | `Scene` / `Manager` | 持有 mobjects、组织时间轴、驱动生命周期 |
| 对象 | `Mobject` / `VMobject` / `Group` | 几何（点数组/贝塞尔）、样式、层级 |
| 动画 | `Animation` / `Create` / `Transform` | `begin → interpolate(alpha) → finish` 插值 |

渲染链路：

```
construct() ─► Mobject 图 (numpy points)
      │  Text/Pango ──► SVG 路径      MathTex ──► LaTeX ─► dvi ─► dvisvgm ─► SVG
      ▼
Cairo 光栅化 ──► RGBA 帧 (h,w,4, 左上原点)
      │
      ├──► --format=png-sequence：PIL 逐帧写 PNG（**保留 alpha，实测**）
      └──► 视频：PyAV 分段编码 partial_movie_files → 合并
```

产物目录（默认 `media/`）：`videos/<module>/<quality>/partial_movie_files/` 存分段缓存；
`images/<module>/<output>/*.png` 存 PNG 序列；`Tex/` 存 LaTeX 中间产物（可复用作公式缓存）。

## 3. 常用用法与配置

```python
from manim import *

class Demo(Scene):
    def construct(self):
        self.play(Write(Text("勾股定理", font="Microsoft YaHei")))
        self.wait(0.5)
```

```powershell
manim render scene.py Demo -ql                 # 854x480@15
manim render scene.py Demo --format=png-sequence -t --media_dir out
manim render scene.py Demo -n 3,8              # 只渲染第 3..8 个 animation
```

| 配置 | 说明 |
|---|---|
| `-ql/-qm/-qh/-qk` | 480p15 / 720p30 / 1080p60 / 2160p60 |
| `-r W,H` + `--fps` | 自定义分辨率/帧率（16:9 假设） |
| `-t/--transparent` | 背景 alpha=0；与 mp4 组合会报错 |
| `--media_dir` / `-o` | 产物根目录 / 输出文件名（多 Scene 时不能用 `-o`） |
| `--disable_caching` | 关闭分段缓存；改动编码参数会自动使缓存失效 |
| `config`/`tempconfig` | 全局配置对象；库调用时用 `tempconfig` 包住 Scene 创建与 render |

## 4. 透明输出：能力、格式与坑

| 方式 | 结果 | 说明 |
|---|---|---|
| `--format=mov -t` | MOV，`qtrle/argb` | 0.22 默认透明容器；体积大、浏览器不可播 |
| `--format=webm -t` | WebM VP9（`yuv420p` + alpha plane） | **浏览器 `<video>` 可透明播放**；`ffprobe` 显示 `alpha_mode=1` |
| `--format=png-sequence -t` | 每帧 RGBA PNG | **实测**角落 alpha=0、半透明边缘 RGB 正确；最灵活 |
| `--format=mp4 -t` | 报错 | MP4 不支持 alpha |

**实测踩坑（重要）**：`--format=png-sequence` 下，静态 `wait()` 走
`CairoRenderer.freeze_current_frame(repeat=N)`，而 PNG 分支**只写一帧**，导致 hold 时长丢失
（例如 0.4s@15fps 的 6 帧只剩 1 帧）。kviz 已在渲染模块里 patch
`SceneFileWriter.write_frame`，按 `repeat` 写出全部重复帧（见 `src/kviz/scene_def.py`）。

其他实测结论：
- `stroke_width` 是**按渲染分辨率缩放**的像素宽度（1080p 下 8 → 8px，540p 下 8 → 4px），因此设计像素可直接映射；
- `Text` 的 `font_size` 与像素关系：`font_size=48` 时汉字字高约 60.8px（1080p、frame_width=10.8），约 1.267×；
- 透明 PNG 背景角落 `(0,0,0,0)`，内容边缘为半透明彩色（非黑边）。

## 5. 中文与公式

| 需求 | 做法 | 备注 |
|---|---|---|
| 中文文本 | `Text(..., font="Microsoft YaHei")` | 依赖系统字体；跨机渲染要固定字体 |
| 富文本/换行 | `MarkupText` / 手动换行 | kviz 用贪心 CJK 换行 + 缩放适配 |
| 数学公式 | `MathTex`/`Tex`，需 `latex` + `dvisvgm` | 默认模板只含 babel/amsmath/amssymb；CJK 需 `ctex`+xelatex，manim 不走这条路 |
| 无 LaTeX 时 | SVG/图片 + `Text` 伪公式 | kviz 会报告 `latex.available=false` |
| 隔离安装 | TinyTeX-1 解压到 `.venv/tinytex/TinyTeX` | `kviz setup-tex`；实测 74 MB，`tlmgr` 补装 `standalone/preview/doublestroke/jknapltx/dvisvgm` 等 |

## 6. 周边包与生态

| 包 / 工具 | 角色 | 与本项目的关系 |
|---|---|---|
| **ManimPango** | Pango 绑定，`Text` 排版 | 必需；中文字体/断行一致性的根源 |
| pycairo | Cairo 绑定，光栅化 | 必需 |
| numpy / Pillow / PyAV | 几何 / 图像 / 视频编码 | 必需 |
| LaTeX + dvisvgm | 公式 | 可选（MathTex 才需要） |
| **manim-slides** | 场景 → 演示/PPT/HTML，带缓存 | 可借鉴「片段 + 暂停点」与多格式导出 |
| **manim-voiceover** | 旁白配音，按音频长度驱动节奏 | 本项目静音片段，低相关 |
| **manim-physics / chemistry / manim_extensions** | 垂直领域内容与扩展 | 内容层，可作为未来插件 |
| **ManimGL** | 3b1b 版本，支持 `Mobject.serialize` | 其对象序列化思路值得借鉴，API 不通用 |
| **manim-sideview**（VS Code） | 编辑器内实时预览 | 人类工作流 |
| **manim-docker** | 预装 ffmpeg/LaTeX/Cairo 镜像 | 跨机一致性方案 |
| networkx / sympy / matplotlib / pandas | 图论 / 符号 / 图表 / 数据 | 适合作为 DSL 的数据来源，按需引入 |
| ffmpeg | 转码 | 本项目所有交付格式的编码器 |

生态位判断：现有周边全部面向「人类做完整视频」；**没有**面向「Agent 连续产出可贴入白板的透明短片段」的方案。

## 7. 「从已结束动画继续」的可行手段

| 手段 | 可行性 | 说明 |
|---|---|---|
| `pickle` 整个 Scene | ❌ | Camera/Renderer 持有 Cairo/OpenGL 上下文，不可序列化 |
| `-n/--from_animation_number` | ⚠️ | 只是裁剪输出范围，仍会重跑前半段 Python；不是断点续渲 |
| `next_section()` + `--save_sections` | ✅ | 分段产物 + `sections.json`（含 codec/尺寸/时长/帧数） |
| 末帧 PNG 叠到下一段 | ✅ | 位图垫底，像素级一致但不可再缩放；跨机器最稳 |
| ffmpeg `concat` | ✅ | 同分辨率/帧率/像素格式时拼接；交付层使用 |
| **序列化剧本 + 状态重放** | ✅ | kviz 的选择：DSL 声明式，末态可重算，下一段从末态继续 |

kviz 的链式语义：会话保存上一段的**结束状态**（对象规格），下一段把它作为 `initial` 对象瞬间铺好，
只动画新增步骤；因此第 N 段首帧 == 第 N-1 段末帧，并用像素级比较自动校验接缝。

## 8. 对本项目的设计结论

1. **渲染内核**：用 manim 库（不是 CLI 解析）生成 PNG 序列，透明与分辨率在导入 Scene 前设置。
2. **交付格式**：PNG 序列为母版；WebM VP9 alpha 为主交付；APNG/WebP/ProRes 4444 为兼容备选；MP4 只做不透明兜底。
3. **短片段**：默认 1080×720@30、2–8 秒；提供 low/medium/high 三档（0.5×/1×/1.5×）。
4. **Agent 友好**：受限 JSON DSL（白名单对象/动画），比「让模型写任意 Python」更安全、可校验、可缓存。
5. **续接**：状态重放 + 像素校验；不引入 Scene 序列化。
6. **环境隔离**：uv + Python 3.12 + manim 0.22.1 + TinyTeX 装进 `.venv/tinytex`，不污染系统。
7. **静态 wait 必须补帧**（见 §4 踩坑），否则时长与节奏会悄悄变短。
8. **中文默认走 Pango**，公式仅在 LaTeX 可用时开放；能力探测（`kviz doctor`/`capabilities`）先于创作。

## 9. 主要来源

- Manim 官方：[输出与配置](https://docs.manim.community/en/stable/tutorials/output_and_config.html)、[Quickstart](https://docs.manim.community/en/stable/tutorials/quickstart.html)、[0.22.0 changelog](https://docs.manim.community/en/stable/changelog/0.22.0-changelog.html)
- 源码（v0.22.1）：`manim/renderer/cairo_renderer.py`、`manim/scene/scene_file_writer.py`、`manim/_config/`、`manim/utils/module_ops.py`
- 生态：[ManimPango](https://manimpango.manim.community/)、[manim-slides](https://manim-slides.eertmans.be/)、[manim.cn 插件生态](https://manim.cn/docs/plugins.html)、[manim-docker](https://github.com/ManimCommunity/manim-docker)
- 透明视频：[MDN 图像格式](https://developer.mozilla.org/zh-CN/docs/Web/Media/Guides/Formats/Image_types)、[VP9 alpha 与浏览器支持](https://www.volcengine.com/article/3010053)、[ffmpeg 透明实践](https://hoop.dev/blog/how-to-preserve-transparency-in-ffmpeg-codecs-pixel-formats-and-best-practices)
- TinyTeX：[rstudio/tinytex-releases](https://github.com/rstudio/tinytex-releases)
