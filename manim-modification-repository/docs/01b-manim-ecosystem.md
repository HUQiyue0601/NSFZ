# 01b · Manim 生态与「透明短片段贴入笔记/白板」技术调研

> 调研时间：2026-12。基准版本：Manim Community Edition 0.22.x（2026-10 发布 0.22.0，另有 0.30.0a1 在开发）。
> 标记约定：**[事实]** 有公开来源可核实；**[推断]** 依原理与工程经验判断，未在本机实测。
> 本文只做技术调研，不含代码与安装步骤；命令行仅列参数要点。

## 0. 先把结论摆前面

| 项目需求 | 本文相关结论 | 详见 |
|---|---|---|
| 无底色（透明）输出 | Manim 0.22 起 `--format mov/webm` + 透明开关可直接产出带 alpha 的容器，MP4 不支持 alpha | §2、§3 |
| 短片段、便于嵌入 | WebM(VP9 alpha) 是「贴入」事实标准；单文件、浏览器原生 `<video>` 即可循环播放 | §3、§4 |
| Agent 连续制作、连续渲染 | 应序列化「剧本 + 步数」而非 pickle Scene；借用 manim 的分段缓存 | §5、§6 |
| 从已结束动画末帧继续 | 官方 `-n` 重放式续渲可行；`next_section` 分段输出天然对应「链式片段」 | §5 |

---

## 1. 官方与社区周边包

**[事实]** Manim CE 有真正的插件系统：任何 pip 包只要在 `manim.plugins` entry point 下暴露入口即被自动发现，`manim plugin --list` 可列出已装插件（[manim.cn 插件生态](https://manim.cn/docs/plugins.html)）。这决定了「本项目」要么做成插件、要么做成独立包 + 薄插件壳。

| 名称 | 定位 / 解决什么问题 | 对本项目相关度 | 来源 |
|---|---|---|---|
| **manim-slides** | 把 `Scene` 变成键盘驱动的演示（插入暂停点），可 `convert` 为 HTML/PDF/PPTX，支持 PowerPoint 叠加层；内部对未变场景做渲染缓存 | **高**：演示语义 = 「片段 + 暂停点」；其 HTML 导出与缓存策略可直接借鉴 | [官网](https://manim-slides.eertmans.be/latest/reference/sharing.html)、[CLI](https://manim-slides.eertmans.be/main/reference/cli.html) |
| **manim-voiceover** | 给场景配音，把旁白时长反推动画时长；后端含 edge-tts/gTTS/Coqui/Azure/ElevenLabs | 低：本项目是静音短片段；但「以音频长度驱动 `wait`」的思路可用于讲解型片段 | [manim.cn](https://manim.cn/docs/plugins.html) |
| **manim-physics** | 基于 pymunk 的刚体/弹簧/碰撞，新增 Simulation 场景命名空间 | 中：物理类知识可视化的内容来源，非渲染层能力 | [manim.cn](https://manim.cn/docs/plugins.html) |
| **manim-chemistry** | 面向化学解释视频的动画引擎（在 Manim 之上） | 中：垂直领域内容层，同上 | [relatedrepos](https://relatedrepos.com/gh/ManimCommunity/ManimPango#1) |
| **ManimPango** | Pango 的 Python 绑定，`Text`/`MarkupText` 的字形排版与 kerning 全靠它；0.22 升级到 0.7.0 修了小字号 kerning | **高**：中文字体、字重、断行的最终一致性问题都落在这里 | [ManimPango 文档](https://manimpango.manim.community/)、[0.22 Release](https://newreleases.io/project/github/ManimCommunity/manim/release/v0.22.0) |
| **manimgl**（3b1b/manim） | 3Blue1Brown 自家版本，OpenGL 实时交互、`InteractiveScene`、`Mobject.serialize/deserialize`、`Scene.save_mobject/load_mobject` | 低-中：API 与 CE 不兼容，不可混用；但其**对象序列化**设计值得抄 | [manimgl Changelog](https://3b1b.github.io/manim/development/changelog.html) |
| **manim-kindergarten / manim_sandbox** | 中文社区代码合集（utils/demo 约定），大量中文排版与教学向工具函数 | 中：中文文本排版、字体选择的现成经验 | [manim_sandbox](https://github.com/Manim-Resources/manim-kindergarten_manim_sandbox) |
| **`manim init project`** | 官方脚手架：生成 `manim.cfg` + `main.py` 项目骨架（`--default` 免交互） | 中：目录/配置布局的官方「正统」参照，本项目脚手架应对齐它 | [PR #1418](https://github.com/ManimCommunity/manim/pull/1418/files)、[中文教程](https://juejin.cn/post/7610702177410400308) |
| **Manim Sideview**（VS Code 扩展） | 编辑器内实时预览渲染结果、片段代码库 | 低（人类用）；其「文件监听 + 预览」模式可作 Web 预览参考 | [manim-sideview](https://awesome.ecosyste.ms/projects/github.com%2Frickaym%2Fmanim-sideview) |
| **manim-docker** | 官方镜像，预装 ffmpeg/LaTeX/Cairo；Dev Container 模板可一键起环境 | 中：渲染隔离、CI 复现、避免 Windows 本机依赖地狱 | [manim-workspace 模板](https://github.com//kurodaritsu/manim-workspace) |
| **manim_extensions** | 第三方扩展合集（automata/chemistry/physics 等可选 extras，惰性导入） | 中：插件分层与可选依赖的工程范式；本项目应避免重依赖进默认安装 | [manim-extensions 文档](https://manim-extensions.readthedocs.io/en/v1.0.5/installation/index.html) |
| **manim-mp4** | 检索未发现同名 PyPI/GitHub 包 | 无：可视为不存在或极冷门，勿依赖 | 本次搜索无结果 **[推断]** |

**生态位判断 [推断]**：现有周边全部面向「人类做完整视频」——讲演、配音、领域内容库、IDE 预览。没有任何一个面向「Agent 连续产出可贴入白板的透明短片段」。这是本项目真正的空白区，而非重复造轮子。

---

## 2. Manim 渲染链路与依赖角色

**[事实]** 渲染链路：`Scene.construct()` → Mobject 场景图（Bézier 曲线 + 点数组）→ Cairo 光栅化为 RGBA 帧（`(h, w, 4)` 的 uint8 数组，左上原点）→ PyAV/ffmpeg 编码为分段视频 → 合并为一个容器产物（[0.22 Release 说明](https://newreleases.io/project/github/ManimCommunity/manim/release/v0.22.0)、[输出设置文档](https://docs.manim.community/en/stable/tutorials/output_and_config.html)）。默认渲染器是 Cairo（CPU 矢量），另有 OpenGL/moderngl 渲染器。

| 包 / 外部工具 | 在链路中的角色 | 必需性 | 备注 |
|---|---|---|---|
| **numpy** | 所有 Mobject 的 `points` 都是 N×3 数组；插值/变换的底座 | **必需** | 序列化的天然单位（见 §5） |
| **pycairo**（Cairo C 库） | 矢量光栅化，输出 RGBA 位图 | **必需** | Windows 有 wheel，macOS/Linux 常需编译，是安装失败头号原因 |
| **ManimPango**（Pango/Cairo 文本栈） | `Text` 排版、字形选择、kerning | **必需**（`Text` 类） | 字体一致性问题的根源；跨机渲染需固定字体集 |
| **Pillow (PIL)** | 图像读写、`ImageMobject`、帧缓冲 | **必需** | |
| **PyAV (av)** / ffmpeg | 帧 → 视频流编码与封装；ffmpeg 可执行文件亦被调用 | **必需** | 0.22 起编码器/像素格式可配（`--video-codec`、`--pixel-format`） |
| **LaTeX + dvisvgm** | `MathTex/Tex`：LaTeX 排版 → dvi/pdf → dvisvgm 转 SVG → 解析为矢量路径 | 可选（用到数学公式才需要） | 体积大（TeX Live 数 GB）；也是「首帧一致」的隐患来源 |
| **skia-pathops** | SVG 路径布尔运算（`Union/Intersection` 等） | 半必需（SVG 布尔运算场景） | |
| **svgelements** | 解析 SVG 为 Manim 可用的路径/变换 | 半必需（`SVGMobject`） | 图标、化学结构式导入的关键 |
| **scipy** | 数值积分、优化、特殊函数（部分 Mobject 依赖） | 半必需 | |
| **networkx** | `Graph`/`DiGraph` 的图结构 | 可选 | 图论知识可视化 |
| **sympy** | 符号表达式 → LaTeX 字符串（`MathTex` 的公式来源） | 可选 | Agent 生成公式的主要入口 |
| **matplotlib** | 画函数曲线/图表，再把 PNG/SVG 塞进 Mobject | 可选 | 已有 `Axes`/`plot` 内置，多数场景不必 |
| **pandas** | 数据表 → `BarChart`/`LineChart` 数据源 | 可选 | |
| **moderngl / moderngl-window** | OpenGL 渲染后端，实时预览/高帧率 | 可选 | 与 Cairo 输出观感不完全一致，透明输出建议固定 Cairo **[推断]** |
| **pymunk** | 物理仿真（manim-physics 的依赖） | 可选（插件） | |

链路示意（以本项目关注的「透明短片段」为例）：

```
剧本/DSL ──► Scene.construct() ──► Mobject 图(Bézier + numpy points)
                                        │
                        Pango/Text ─────┤   LaTeX ─► dvi ─► dvisvgm ─► SVG
                                        ▼
                              Cairo 光栅化 → RGBA(h,w,4) 帧
                                        │
                         PyAV/ffmpeg 编码（分段缓存 partial_movie_files）
                                        ▼
                        合并 → mp4 / mov(alpha) / webm(alpha) / gif / png 序列
                                        │
                                        ▼
                              宿主白板 <video> / <img> 播放
```

注意两点：**[事实]** 0.22 起输出设置（format/编码参数）在 `Scene` 构造时就快照，因此「同一进程里换格式」必须在新的 `tempconfig` 内建新的 Scene；**[事实]** 分段缓存的 key 含编码参数，改 `--pixel-format` 会触发该场景全部分段重渲——做「mp4+webm 双格式」时应视为两次独立渲染，而不是一次渲染两种输出。

**对本项目的推论 [推断]**：
1. 「必需依赖」只有 numpy/pycairo/ManimPango/Pillow/PyAV+ffmpeg——正好是 pip 一次装完的那批；真正拖重的是 **LaTeX**。若 Agent 主要画几何/流程/图表，应让 LaTeX 成为「按需启用」路径（如 Typst 或纯 `Text` 兜底）。
2. 帧是 RGBA uint8 数组，**透明是从头到尾原生支持的**，不需要「抠像」。所谓「无底色输出」只是不让 Camera 填背景色。

---

## 3. 透明动画的交付格式横向对比（重点）

### 3.1 格式矩阵

| 格式 | 容器/编码 | Alpha | 浏览器支持 | 体积（10s·720p 量级）**[推断]** | 适合「贴入白板」 |
|---|---|---|---|---|---|
| **WebM VP9 alpha** | `.webm` / `libvpx-vp9` + `yuva420p` | 8-bit 软 alpha（独立 alpha 平面） | Chrome/Edge/Firefox ✅；**Safari 不支持 alpha** | 0.3–2 MB | **首选** |
| **HEVC + alpha** | `.mov`(或 `.mp4`, `hvc1` / x265、`hevc_videotoolbox`) | 支持 | **Safari/Apple ✅**；Chrome 一般不行 | 0.5–3 MB | 备选（Apple 生态） |
| **ProRes 4444** | `.mov` / `prores_ks` + `yuva444p10le` | 10-bit 高质量 alpha | 浏览器 ❌（仅剪辑软件） | 20–200 MB | 仅中间产物 |
| **APNG** | `.png` / `.apng`，`-c:v apng` | 8-bit ✅ | Chrome/Edge/Firefox/Safari ✅（[MDN](https://developer.mozilla.org/zh-CN/docs/Web/Media/Guides/Formats/Image_types)） | 3–30 MB | 备选（2–5s 超短） |
| **动图 WebP** | `.webp`，`libwebp_anim` | 8-bit ✅ | 主流浏览器 ✅（同上） | 0.5–5 MB | 备选（担心兼容软件时） |
| **GIF** | `.gif` | **1-bit**（无半透明） | 全部 | 2–20 MB | 不推荐（毛边） |
| **PNG 序列 + JS** | `--format png-sequence` | ✅ 完美 | 需自建播放器 | 很大（数十 MB） | 仅调试/素材 |
| **SVG/SMIL** | `.svg` | ✅ 矢量 | SMIL 支持面收窄 | 极小 | **不可行**：Manim 输出是光栅，无矢量动画导出器 **[推断]** |
| **Lottie** | `.json` + lottie-web | ✅ 矢量 | Web/iOS/Android ✅ | 极小 | **不可行**：CE 无 Lottie 导出器，需自研序列化 **[推断]** |

### 3.2 关键事实与坑

- **[事实]** Manim 0.22 的 `--format` 取值 `auto|mp4|mov|webm|gif|png|png-sequence|none`；**透明输出只允许 `auto`(→MOV)、`mov`、`webm`，透明 MP4 被明确拒绝**（[输出设置文档](https://docs.manim.community/en/stable/tutorials/output_and_config.html)）。这意味着「无底色」在官方 CLI 层面是**一等公民**，但落到 MP4 就会被压平。
- **[事实]** 浏览器 alpha 的二分局面：Chrome 支持 VP9/WebM alpha、不支持 HEVC alpha；Safari 相反（[跨浏览器透明视频实践](https://www.volcengine.com/article/3010053)、[StackOverflow](https://stackoverflow.com/feeds/question/79063856)）。所以「一份文件通吃」不存在，`<video>` 里并列多个 `<source>` 是标准解法。
- **[事实]** VP9 alpha 编码有帧间预测残留问题：透明区域「不变化就不写新值」，会残留前一帧像素。实用参数：`-auto-alt-ref 0`、`-alpha-quality 100`，必要时 `-g 1` 全关键帧（体积暴涨）（[帧残留分析](https://www.volcengine.com/article/3384812)）。
- **[事实]** Safari 17.x 起对 HEVC-alpha 的加载策略有变化，实践中把 `.mov` 无损转封装为 `.mp4`（`-c copy -movflags +faststart`）并配 `video/mp4; codecs="hvc1..."` 更稳（[Safari 兼容问题](https://www.volcengine.com/article/3515439)）。
- **[推断]** 白板软件多为 Electron/WebView（Chromium），因此**「Electron 系白板 = 走 Chromium 的 alpha 能力 = WebM VP9 可用」**；只有 native Apple（Safari/iOS/QuickLook/PowerPoint for Mac）才需要 HEVC-alpha。这直接决定默认格式选 WebM。

### 3.3 编码命令要点（参数层面，非教程）

```bash
# 1) WebM VP9 alpha（默认交付格式）
ffmpeg -i in.mov -c:v libvpx-vp9 -pix_fmt yuva420p -auto-alt-ref 0 \
       -alpha-quality 100 -b:v 0 -crf 32 -row-mt 1 out.webm

# 2) HEVC + alpha（Apple 生态备选）
ffmpeg -i in.mov -c:v libx265 -pix_fmt yuva420p -tag:v hvc1 \
       -crf 28 -preset medium -movflags +faststart out.mov

# 3) ProRes 4444（给剪辑软件的中间产物，不要交付）
ffmpeg -i frames/%04d.png -c:v prores_ks -profile:v 4444 \
       -pix_fmt yuva444p10le out.mov

# 4) 动图 WebP（透明 + 循环）
ffmpeg -i frames/%04d.png -c:v libwebp_anim -loop 0 -lossless 0 -q:v 70 out.webp

# 5) APNG（透明 + 无限循环）
ffmpeg -i frames/%04d.png -plays 0 -c:v apng -f apng out.apng
```

要点：
- **`-b:v 0` + `-crf`** 是 libvpx 的恒定质量用法；写死 `-b:v` 会拖垮质量。
- **`-pix_fmt` 必须显式给**，否则默认 `yuv420p` 静默丢 alpha（[实践总结](https://hoop.dev/blog/how-to-preserve-transparency-in-ffmpeg-codecs-pixel-formats-and-best-practices)）。
- 校验是否真带 alpha：`ffprobe -show_entries stream=pix_fmt`，期望 `yuva420p`。
- **[推断]** 短片段（2–6s、720p、≤12fps 可接受）下 WebM 常在 200–800 KB，完全可随笔记文件一起分发；若走 base64 内联进 HTML 则需考虑 33% 膨胀。

### 3.4 按宿主场景的取舍

| 宿主场景 | 交付什么 | 为什么 |
|---|---|---|
| Electron 系白板（Obsidian/Logseq/自研） | **仅 webm** | 运行时即 Chromium，VP9 alpha 原生；少一份文件就少一份同步负担 |
| 纯浏览器网页 / 博客 | webm + mp4(HEVC) 双 `<source>`，或不透明 mp4 兜底 | Safari 无 VP9 alpha，必须有第二条路 |
| iOS/Keynote/QuickTime | mov(HEVC alpha) | Apple 原生链路只认 HEVC/ProRes |
| Office 365（Windows） | mov(HEVC alpha) | PowerPoint 对 HEVC-alpha 的支持好于 webm **[推断]** |
| 需要「逐帧控制/暂停在某步」 | png-sequence + 自研 JS 播放器，或 canvas+WebCodecs | 视频格式没有可靠 seek 语义 |
| 只要一张静图（末帧备忘） | `--format png` 或 `-s` | 最省事，还能当缩略图 |


---

## 4. 播放端技术

| 方案 | 原理 | 透明支持 | 评价 |
|---|---|---|---|
| **HTML5 `<video>` + WebM** | 浏览器原生解码合成 | ✅（Chromium/Gecko） | **最省事**：`autoplay muted loop playsinline`；透明即「无背景」，无需额外处理 |
| `<video>` + HEVC-alpha | Safari 原生 HEVC | ✅（Apple） | 与上者并列 `<source>`，按浏览器能力择一 |
| **Canvas + WebCodecs** | `VideoDecoder` 解帧 → `drawImage(VideoFrame)` | ⚠️ 依浏览器与封装，alpha 常被丢弃 | 可控性最强（逐帧、逐段），但**工程成本高**，仅在需要「任意帧暂停/续播」时才值得 **[推断]** |
| **`<img>` APNG / 动图 WebP** | 图片解码器自动播放 | ✅ | 零 JS；缺点是体积大、**无法暂停/seek**、不能按需触发 |
| **PNG 序列 + JS 播放器** | `requestAnimationFrame` 切图 | ✅ 完美 | 首帧加载慢；适合「帧数很少」的示意动画 |
| **Lottie-web** | 渲染 JSON 矢量 | ✅ | 需自研导出器，短期不做 |

**白板/笔记软件支持矩阵**（`透明` 一列按软件运行时而定）：

| 软件 | 视频嵌入方式 | 支持 WebM | 支持 MOV/HEVC | 透明可行? | 来源 |
|---|---|---|---|---|---|
| **Obsidian** | `![[clip.webm]]` / HTML `<video>` | ✅（`.mp4/.webm/.mov` 等） | ✅（同 Chromium 播放能力） | ✅ WebM VP9 **[推断]** | [media embedder](https://pypi.org/project/obsidian-media/2.0.0/)、[社区插件](https://community.obsidian.md/plugins/live-wallpaper) |
| **Logseq** | `{{video }}`、`![](x.webm)`、Hiccup `[:video {...}]` | ✅ | 视平台 | ✅ WebM **[推断]** | [Logseq 文档](https://github.com/logseq/docs/blob/628cdde0b6f1d90c4722e2bfebb2fd00a5186825/pages/Embed%20Media%20-%20Audio%2C%20Photos%2C%20Videos.md) |
| **Notion** | `/video` 上传或外链嵌入 | ❌ 上传仅支持 MP4 | ❌ | ❌ **不可行**（MP4 无 alpha） | [Notion Help](https://www.notion.com/help/images-files-and-media) |
| **Excalidraw** | 元素只有 image/iframe/embed，无原生 video | —（只能 iframe 外链） | — | ❌ 除非用 iframe 包一层网页 | [iframe 嵌入 PR](https://github.com/excalidraw/excalidraw/pull/6601)、[Excalidraw 动画插件](https://cdn.jsdelivr.net/npm/excalidraw-animate@0.7.2/README.md) |
| **tldraw** | 原生 asset 类型含 `video`，渲染 `<video>` | ✅（Chromium） | 视浏览器 | ✅ WebM **[推断]** | [tldraw assets 文档](https://github.com/tldraw/tldraw/blob/ec1d411a/apps/docs/content/sdk-features/assets.mdx) |
| **PowerPoint**（白板替代） | 插入视频；HEVC-alpha 可保留透明 | ❌ | ✅（Windows M365） | ✅ 但需转码 | **[推断]** |

**由此得出的产品判断 [推断]**：如果目标宿主是 Obsidian / Logseq / 自研 Electron 白板，**WebM(VP9 alpha) 单文件就是完整答案**，播放器侧零代码；若目标含 Safari/iOS/Keynote/PowerPoint，则需要**同一片段双格式**（webm + mov），由宿主 `<source>` 二选一，或提供「导出为 Apple 版」按钮。

---

## 5. 从「已结束动画的末帧」继续渲染

### 5.1 可选手段

| 手段 | 做法 | 代价 / 局限 | 判定 |
|---|---|---|---|
| **A. `-n` / `--from_animation_number`** | 重放 `construct` 前半段但跳过渲染，从第 n 个 animation 开始真正渲染 | 仍需**重跑前半段 Python**（LaTeX 命中缓存后较快）；要求脚本与状态可重入 | **推荐**：官方语义，最稳（0.22 配置重构后建议先 `manim render --help` 确认选项仍在） |
| **B. `--format png`（`-s`）末帧 → 下一段首帧叠加** | 上一段导末帧 PNG，作为 `ImageMobject` 铺进下一段首帧 | 位图不随缩放变清晰；坐标系/缩放必须完全对齐；透明边缘会二次采样 | 可用，适合「同一画布接续」 |
| **C. pickle / 序列化 Scene** | 直接 `pickle.dump(scene)` | **不可行**：Camera/Renderer 持有 Cairo/OpenGL 上下文，不可序列化。manimgl 曾实现 `Scene.save_mobject`/`Mobject.deserialize`，**CE 无对应 API** | **放弃**（改做「序列化剧本」） |
| **D. ffmpeg concat** | 多文件 `-f concat` 或 concat filter | 必须同分辨率/帧率/像素格式；透明流需重编码关键帧；易出现首尾重复帧 | 仅交付层拼接用 |
| **E. `next_section` + `--save_sections`** | 场景内分段，直接产出 `sections/*.mp4` + `sections.json`（含 codec/尺寸/时长/帧数） | 每段必须有至少一个动画；段名会规范化进文件名 | **最适合「链式片段」** |

**[事实]** `sections.json` 会给出 `codec_name/width/height/avg_frame_rate/duration/nb_frames`，官方明说「可供第三方应用（演示系统、自动化剪辑）使用」——这正是本项目需要的「片段清单」格式（[输出设置文档](https://docs.manim.community/en/stable/tutorials/output_and_config.html)）。

### 5.2 推荐架构（推断）

把「续渲」从**运行时快照**改成**可重放的剧本 + 步数**：

1. 剧本（JSON DSL）描述每一「步」：新增什么对象、播放什么动画、参数、时长。
2. Agent 追加新步时，只写新步；渲染器用 `Scene` 从头 **快速重放**（`skip_animations`）到第 k 步，再对 k..n 真正渲染。
3. 重放成本主要在 LaTeX 与 SVG 解析——靠 manim 的 partial movie / tex 缓存摊平（**[事实]** 0.22 的分段缓存 key 已纳入编码参数，`manim cache clear` 可精确清除）。
4. 只有「重放太慢」时才退化为手段 B（末帧 PNG 垫底）。

### 5.3 「链式片段」而非拼接的注意点

| 风险 | 表现 | 缓解 |
|---|---|---|
| 首帧不一致 | 第 2 段开头与第 1 段结尾差 1 帧（重复或跳变） | 约定「接缝帧归属上一段」；渲染时记录 `t_end`，下一段从 `t_end + 1/fps` 起 |
| 末帧状态漂移 | 上一次 `wait` 结束时 rate_func 未必到 1.0 | 每段结尾用 `self.wait(..., frozen_frame=...)` 或显式 `assert` 末态 |
| 字体/LaTeX 漂移 | 换机后中文字体 fallback、TeX 宏包版本差异 | 固定字体文件与 `tex_template`；容器化渲染（manim-docker） |
| 几何漂移 | 浮点累积、camera 缩放不同 → 接缝处错位 | 每段都用**绝对坐标**而非相对上一段偏移；固定 `frame_width/height` |
| alpha 精度 | 淡入淡出边缘在低 `-alpha-quality` 下发灰 | `-alpha-quality 100`，避免有损 YUV 采样把细边吃掉 |
| 时间基 | 不同 fps 拼在一起变速 | 全项目统一 fps（建议 30），交付时不再改 |

### 5.4 建议的「接缝契约」字段

链式片段的正确性靠元数据保证，而不是靠肉眼。建议每个 clip 的清单里固化：

| 字段 | 作用 | 来源 |
|---|---|---|
| `script_hash` / `step_index` | 该片段对应剧本的哪一步；续渲时的定位锚点 | 自建 |
| `fps` / `frame_width` / `frame_height` | 接缝必须一致的硬约束 | manim config |
| `first_frame_hash` / `last_frame_hash` | 检测接缝是否连续（同 hash = 重复帧，需丢一帧） | 对 PNG 取哈希 **[推断]** |
| `t_start` / `t_end`（相对整条时间轴） | 播放端可用一条时间轴串起来 | 累计 duration |
| `has_alpha` / `pix_fmt` | 防止某次渲染悄悄丢 alpha | `ffprobe` |
| `tex_cache_hits` / `render_ms` | 观测续渲成本，决定是否值得优化重放 | 自建计时 |

**[事实]** 这类「段清单 + JSON 索引」在 manim 里已有先例：`--save_sections` 输出的 `sections.json` 就带 `name/type/video/codec_name/width/height/avg_frame_rate/duration/nb_frames`，可在此基础上扩展上述字段，而不是另造一套。

---

## 6. Agent 友好工具的设计参考

### 6.1 MCP 工具设计惯例 → 本项目映射

| MCP 惯例 | 说明 | 本项目应怎么做 |
|---|---|---|
| tools 是**模型控制**的原语，`name + description + inputSchema` 是模型唯一的判断依据 | schema 设计比实现更影响调用成功率（[MCP Tools 规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)） | 每个工具只做一件事：`create_clip` / `append_step` / `render_clip` / `get_clip_info` |
| 命名 `snake_case` + 动词开头（`verb_object`） | 社区 >90% 服务器遵循（[惯例总结](https://raw.githubusercontent.com/agent-sh/agnix/5070e8f67ec9cdfbf42bfd6e351b6f3f5e6a25cf/knowledge-base/standards/mcp-OPINIONS.md)） | `render_transparent_clip`，不要 `manim`、`do_render` |
| 输出用 `outputSchema` + `structuredContent` | 让模型不必解析自然语言 | 返回 `{path, format, width, height, fps, duration, has_alpha, first_frame_hash}` |
| `annotations`（`readOnlyHint` / `idempotentHint`） | 提示副作用强弱 | `render` 应标 `idempotentHint: true`（同输入同输出，走缓存） |
| 大二进制走 resource / 文件引用 | 避免 base64 塞爆上下文 | 只回路径 + 可选的 `http://127.0.0.1:port/clips/<id>.webm` |

### 6.2 JSON 剧本/DSL 编译渲染

- **事实**：manim 本身是「Python 代码 → 场景」；没有官方 JSON DSL。已有 MCP 项目多走「LLM 生成 Python 代码 → 子进程渲染」（[manimgl-mcp](https://pypi.org/project/manimgl-mcp/)、[MCP-1st-Birthday/manim-mcp](https://huggingface.co/spaces/MCP-1st-Birthday/manim-mcp/blob/35aaea984280b3318e80f7a43a067560a8e1500a/mcp_servers/renderer.py)），代价是**任意代码执行 + 结果不可预测**。
- **推断（本项目的核心差异点）**：受限 DSL（只允许白名单对象与动画）比「让模型写 Python」更安全、更可缓存、更容易 diff。DSL → AST → 有限 `Scene` 子类，是「Agent 友好」的关键取舍。

### 6.3 渲染队列与缓存

| 机制 | 现成能力 | 用法 |
|---|---|---|
| 分段缓存 | **[事实]** manim 把每次 play 调用哈希成 `partial_movie_files/<hash>.mp4`，命中即复用；0.22 起编码参数也进 key | 直接复用，不要自己写帧缓存 |
| 失效控制 | `manim cache clear scene.py Scene` | DSL 变更时按「剧本 hash」清理 |
| 队列 | 无官方队列 | 单进程串行 + 进程池并行多个 clip；每 clip 独立 media 目录避免争用 |
| 幂等 | 无 | 以 `(剧本hash, 分辨率, fps, 编码参数)` 作为 clip id，天然幂等 |

### 6.4 可借鉴的「programmatic clip renderer」

| 项目 | 可借鉴点 |
|---|---|
| **manim-slides** | 「场景即幻灯片」+ 缓存复用 + 多格式导出（HTML/PPTX） |
| **Remotion / Motion Canvas / Revideo** | 浏览器端声明式合成、帧级预览、渲染即函数的成熟范式；「片段 = 参数化函数」的心智模型 **[推断]** |
| **manimgl-mcp / manim-mcp / sanhang-mcp** | 工具集切分（render/convert/inspect）、多变体转码、语义缓存；反面教材是「裸跑 LLM 生成的 Python」 |
### 6.5 建议的最小工具集（草案）

| 工具 | 输入 | 输出 | 备注 |
|---|---|---|---|
| `create_clip` | 标题、画布(宽高/背景)、fps | `clip_id` | 只建元数据，不渲染 |
| `append_step` | `clip_id`、step(JSON：对象 + 动画 + 时长) | 新 `step_index` | 追加即失效后续渲染，非破坏 |
| `render_clip` | `clip_id`、`from_step=0`、`format`、质量 | 文件路径 + `ClipInfo` | 幂等，命中缓存直接返回 |
| `get_clip` | `clip_id` | 剧本 + 片段清单 + 末帧缩略图 | 让 Agent「看到」当前状态 |
| `export_variant` | `clip_id`、目标格式 | 另一个文件 | webm ↔ mov ↔ apng 转码 |
| `list_capabilities` | — | 支持的格式/字体/是否有 LaTeX | 避免 Agent 盲试 |

设计要点：`render_clip` 的 `from_step` 参数让「续渲」成为一个显式概念，而不是靠调用方拼 ffmpeg；`list_capabilities` 让 Agent 在动手前知道环境边界（有无 dvisvgm、有哪些中文字体）。


---

## 7. 结论：给「白板贴入的透明短片段」的格式建议

**首选：WebM，VP9 + `yuva420p`，2–6 秒、30fps、720p 上限。**

理由：
1. 单文件、零播放器代码，Chromium/Gecko 原生 `<video>` 直接出透明合成；
2. 目标宿主（Obsidian / Logseq / tldraw / 自研 Electron 白板）几乎全是 Chromium 系，命中率最高；
3. 体积最小（同长度约为 APNG 的 1/5–1/20 **[推断]**），适合随笔记分发与 base64 内联；
4. Manim 0.22 起 `--format webm` 是官方一等选项，不需自己拼 ffmpeg 管线（但**仍需** `-pix_fmt yuva420p` 与 `-auto-alt-ref 0` 兜住残留问题）。

**备选一：HEVC-alpha `.mov`（Apple 生态 / PowerPoint / iOS）。** 与 webm 同源不同码，随片段一起生成，由宿主 `<source type="video/mp4; codecs=hvc1">` 二选一；代价是转码时间与 Chrome 不可播。

**备选二：APNG（≤2 秒、需绝对无损、宿主不支持视频时兜底）。** 浏览器全支持、透明完美，但体积大、不可暂停，只适合「一次性小示意」。

**明确不做**：GIF（1-bit alpha 毛边）、ProRes（体积不可接受）、Lottie/SVG 动画（CE 无导出器，需自研序列化，投入产出比低）。

---

## 附：本文引用来源

- Manim 官方：[输出设置](https://docs.manim.community/en/stable/tutorials/output_and_config.html)、[Quickstart](https://docs.manim.community/en/stable/tutorials/quickstart.html)、[0.22.0 Release Notes](https://newreleases.io/project/github/ManimCommunity/manim/release/v0.22.0)、[ManimPango](https://manimpango.manim.community/)
- 生态：[manim-slides](https://manim-slides.eertmans.be/latest/reference/sharing.html)、[manim.cn 插件生态](https://manim.cn/docs/plugins.html)、[manim_extensions](https://manim-extensions.readthedocs.io/en/v1.0.5/installation/index.html)、[manim init PR](https://github.com/ManimCommunity/manim/pull/1418/files)、[manim_sandbox](https://github.com/Manim-Resources/manim-kindergarten_manim_sandbox)、[manimgl Changelog](https://3b1b.github.io/manim/development/changelog.html)
- 透明视频：[跨浏览器实践](https://www.volcengine.com/article/3010053)、[帧残留与参数](https://www.volcengine.com/article/3384812)、[Safari 17 兼容](https://www.volcengine.com/article/3515439)、[pix_fmt 实践](https://hoop.dev/blog/how-to-preserve-transparency-in-ffmpeg-codecs-pixel-formats-and-best-practices)
- 浏览器格式：[MDN 图像格式指南](https://developer.mozilla.org/zh-CN/docs/Web/Media/Guides/Formats/Image_types)
- 宿主软件：[Notion Help](https://www.notion.com/help/images-files-and-media)、[Logseq 媒体嵌入](https://github.com/logseq/docs/blob/628cdde0b6f1d90c4722e2bfebb2fd00a5186825/pages/Embed%20Media%20-%20Audio%2C%20Photos%2C%20Videos.md)、[tldraw assets](https://github.com/tldraw/tldraw/blob/ec1d411a/apps/docs/content/sdk-features/assets.mdx)、[Excalidraw iframe PR](https://github.com/excalidraw/excalidraw/pull/6601)
- Agent/MCP：[MCP Tools 规范](https://modelcontextprotocol.io/specification/2025-11-25/server/tools)、[命名惯例](https://raw.githubusercontent.com/agent-sh/agnix/5070e8f67ec9cdfbf42bfd6e351b6f3f5e6a25cf/knowledge-base/standards/mcp-OPINIONS.md)、[manimgl-mcp](https://pypi.org/project/manimgl-mcp/)、[manim-mcp](https://huggingface.co/spaces/MCP-1st-Birthday/manim-mcp/blob/35aaea984280b3318e80f7a43a067560a8e1500a/mcp_servers/renderer.py)
