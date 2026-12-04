# 01a · Manim Community Edition 核心机制调研
> 调研日期：2026-12-05｜基线：**Manim Community v0.22.1**（PyPI 稳定版，2026-10-27）
> 方法：官方文档 + PyPI/GitHub Release + **v0.22.1 源码**；本文**未在本机安装或实际渲染**。
> 标记：**【文档】** 官方明确；**【源码】** 读 v0.22.1 源码可确认；**【推断】** 由源码/行为推导但未实测；**【社区】** 非官方资料。

---
## 0. 结论先行
| 问题 | 结论 |
|---|---|
| 最新版是 0.19 还是 0.22？ | **0.22.1 是当前稳定版**；0.19.2 是上一代；0.30.0a1（2026-11-22）只是预发布，不要用于生产。 |
| CE 与 ManimGL 的关系 | CE 是 2020 年从 `3b1b/manim` fork 的社区版；ManimGL 是 Grant 自己维护的 OpenGL-first 版本，**API 不兼容**。 |
| 透明视频默认格式/编码 | `format=auto` 且透明 → **`.mov`**，编码 **`qtrle` + `argb`**；**不是 ProRes 4444**。MP4 透明会被拒绝。 |
| 视频是 PIL 编码的吗 | **不是**。视频帧经 **PyAV/libav** 编码；PIL 只用于 PNG/静帧，ffmpeg CLI 不是视频编码必需项。 |
| 中文文本走哪条路 | `Text` 走 **Pango/manimpango**（系统字体），不需要 LaTeX；`Tex/MathTex` 走 **LaTeX + dvisvgm**，默认模板不支持中文。 |
| 作为库调用最关键的坑 | 0.22 在 **`Scene.__init__` 就固化 format/encoder/路径**；必须在 `tempconfig` 内创建 Scene，产物路径读 `scene.renderer.file_writer.final_file_path`。 |

---
## 1. 项目定位与版本
### 1.1 Manim CE vs ManimGL
| 维度 | Manim Community Edition | ManimGL（3b1b） |
|---|---|---|
| 仓库 | [ManimCommunity/manim](https://github.com/ManimCommunity/manim) | [3b1b/manim](https://github.com/3b1b/manim) |
| 安装/导入/CLI | `pip install manim`；`from manim import *`；`manim` | `pip install manimgl`；`from manimlib import *`；`manimgl` |
| 渲染器 | 默认 **Cairo**，可选 `--renderer=opengl` | **OpenGL-first**，实时交互为主 |
| 配置 | `manim.cfg` + 全局 `config` | `custom_config.yml` |
| 交互 | `--renderer=opengl -l` / `interactive_embed()` | `-se` / `embed()`，交互更完整 |
| 文档/生态 | 官方文档完整、插件生态活跃 | 文档偏 docstring，API 变动更随意 |
| 最新发布 | **0.22.1**（2026-10-27） | **1.7.2**（2024-12-13） |
| 许可证 | **MIT**（3b1b LLC + Manim Community Developers） | **MIT** |

【文档】fork 历史与推荐理由见 [FAQ: Installation](https://docs.manim.community/en/stable/faq/installation.html)；ManimGL 的包名/依赖见 [PyPI manimgl](https://pypi.org/project/manimgl/)。两者都可能装出 `manim` 可执行文件，PATH 冲突会造成“代码是 CE、跑的是 ManimGL”；用 `manim --version` 看是否 `Manim Community v...`，或改用 `python -m manim`（[FAQ: General](https://docs.manim.community/en/stable/faq/general.html)）。

### 1.2 版本线与 0.22 的关键变化
| 版本 | 时间 | 备注 |
|---|---|---|
| 0.19.0 / 0.19.2 | 2025-01-20 / 2026-01-17 | 上一代；旧 CLI 开关仍存在 |
| 0.20.0 / 0.21.0 | 2026-02-20 / 2026-08-10 | 0.21 加入 Typst 文本/公式 |
| **0.22.0** | **2026-10-08** | 统一 `--format`、引入 `Manager`、可配置编码器 |
| **0.22.1** | **2026-10-27** | 当前 **Latest** 稳定版 |
| 0.30.0a1 | 2026-11-22 | **预发布**，重构渲染管线；不要作为基线 |

【文档】PyPI：`version=0.22.1`、`requires_python>=3.11`、MIT（[PyPI manim](https://pypi.org/project/manim/)）；GitHub 也把 v0.22.1 标为 Latest（[Release](https://github.com/ManimCommunity/manim/releases/tag/v0.22.1)）。

0.22 的关键变化（影响后续所有结论）：

- `--format` 成为唯一输出选择，取代 `--write_to_movie`、`-g/--save_pngs`、`-i/--save_as_gif`、`--force_window`；逐帧 PNG 改用 `--format=png-sequence`。
- 引入 `Manager` 协调 `setup → construct → tear_down → post_construct`。
- OpenGL 也默认写文件；`-p` 打开成品，`-l` 才是实时预览。
- **输出设置在 Scene 构造时固化**；渲染不再覆写 `config.output_file`，读 `scene.renderer.file_writer.final_file_path`。

来源：[v0.22.0 changelog](https://docs.manim.community/en/stable/changelog/0.22.0-changelog.html)。0.19.x 没有统一 `--format`/`Manager`，**不要混用两代命令**。

---
## 2. 架构原理
### 2.1 三层模型与外围组件
| 层 | 代表类 | 职责 | 关键接口 |
|---|---|---|---|
| 场景 | `Scene` / `Manager` | 持有 mobjects、组织时间线、驱动生命周期 | `construct()`、`play()`、`wait()`、`render()` |
| 对象 | `Mobject` / `VMobject` / `Group` | 几何/样式/层级；VMobject 用点数组表示 Bézier | `points`、`add()`、`shift()` |
| 动画 | `Animation` / `Transform` / `Create` | 插值蓝图 | `begin()`、`interpolate(alpha)`、`finish()` |
| 取景/光栅化 | `Camera` / `CairoRenderer` / `OpenGLRenderer` | 把场景画成像素 | `capture_mobjects()`、`render()` |
| 输出 | `SceneFileWriter` / `VideoSegmentEncoder` | 分段编码、拼接、PNG/GIF/音频 | `write_frame()`、`finish()` |

【文档】`Scene` 的职责见 [Scene reference](https://docs.manim.community/en/stable/reference/manim.scene.scene.Scene.html)。【源码】类关系见 [`scene.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene.py) 与 [`scene_file_writer.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene_file_writer.py)。

### 2.2 生命周期
```text
Scene.__init__
  ├─ 选择 renderer（config.renderer；默认 Cairo）
  ├─ resolve_render_session(config)  # 固化 format/transparent/fps/编码器
  ├─ resolve_output_plan(...)        # 固化 media/videos/... 与文件名
  └─ renderer.init_scene(...)
Scene.render() → Manager.render()
  setup() → construct() → [play()/wait()...] → tear_down() → post_construct()
  # post_construct：等待编码任务、拼接 segment、写 final_file_path
```

【文档】Manager 流程与三个钩子见 [Deep dive](https://docs.manim.community/en/stable/guides/deep_dive.html)。【源码】`resolve_render_session` / `resolve_output_plan` 在 `Scene.__init__` 内调用，见 [`scene.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene.py)。

> **关键**：format、transparent、media_dir、分辨率、fps、编码器在 `Scene.__init__` 时固化成不可变 `session_spec`/`output_plan`；构造后再改 `config` 不会改变这一场的容器和路径。

### 2.3 `play()` 的渲染循环与时间轴
```text
Scene.play(anim1, anim2, ..., run_time=...)
  1. compile：把 .animate 转 Animation，合并参数
  2. duration = max(各动画 run_time)
  3. 打开一个 partial movie segment（哈希命名）
  4. time progression = np.arange(0, duration, 1 / config.frame_rate)
  5. 对每个 t：
       dt = t - last_t
       animation.update_mobjects(dt)
       alpha = t / animation.run_time
       animation.interpolate(alpha)
       scene.update_mobjects(dt) / update_self(dt)
       camera.capture_mobjects(...) → RGBA 帧 → writer.write_frame()
  6. finish()/clean_up_from_scene()，封口 segment
  7. 整场结束后按顺序拼接所有 segment
```

【文档】`dt`、`alpha`、partial movie 的细节见 [Deep dive: The render loop](https://docs.manim.community/en/stable/guides/deep_dive.html)。【源码】`play_internal()` / `update_to_time()` 见 [`scene.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene.py)。

两个容易忽略的时间轴事实：

1. **静态 `wait()` 很便宜**：没有 updater、没有 stop_condition 时只画一帧并重复 N 帧（`is_static_wait`），不会真的渲染 N 帧。【源码】
2. **最后一帧不是名义终点**：官方文档明确最后一帧对应 `run_time - 1/fps` 的状态；要显示真正终点，需额外补 `1/fps` 秒。无缝拼接时这会表现为少一帧/跳一下。【文档】

### 2.4 Cairo 渲染器 vs OpenGL 渲染器
| 维度 | Cairo（默认） | OpenGL |
|---|---|---|
| 后端 | CPU；`pycairo` 画到内存 surface | GPU；`moderngl` / `moderngl-window` |
| 默认性 | `renderer=cairo` | 需 `--renderer=opengl` |
| 定位 | 生产渲染、完整 2D 功能、文档主路径 | 实时预览、交互、3D/着色器体验 |
| 交互 | 无实时窗口；`-p` 只打开成品 | `-l/--live-preview`、`interactive_embed()`、`embed()` |
| 文件输出 | 一直支持 | 0.22 起默认也写文件；历史版本差异大 |
| 功能一致性 | 所有标准 Mobject 可用 | 独立 `OpenGLMobject/OpenGLVMobject`，基类不完全兼容 |
| 透明输出 | 默认路径；建议优先 Cairo | 官方未对 alpha readback 给出同等保证【推断】 |

【文档】`--renderer`、`-l` 见 [Configuration](https://docs.manim.community/en/stable/guides/configuration.html)；OpenGL 文档缺口见 [FAQ: OpenGL](https://docs.manim.community/en/stable/faq/opengl.html)；基类不兼容见 [Plugins](https://docs.manim.community/en/stable/plugins.html)。【推断】OpenGL 需要可用 GL 上下文/窗口，无显示环境（CI/远程）风险高；批量透明渲染优先 Cairo。

### 2.5 从 Mobject 到像素，再到视频
```text
VMobject.points（N×3）
  └─ 每 4 点 = 一段三次 Bézier（anchor, handle, handle, anchor）
     └─ Camera.transform_points_pre_display()：投影/平移到画面坐标
        └─ set_cairo_context_path()：new_path + curve_to
           └─ apply_fill()/apply_stroke()：画进 ARGB32 内存 surface
              └─ camera.pixel_array：uint8 RGBA，左上原点
                 ├─ 视频：VideoSegmentEncoder
                 │    av.VideoFrame.from_ndarray(pixels, format="rgba")
                 │    → stream.encode() → container.mux()
                 │    → libx264 / qtrle / libvpx-vp9
                 └─ PNG：PIL Image.fromarray(pixels).save()
```

- **矢量只到 VMobject**。Text/LaTeX 也先转 Bézier 路径；最终视频是逐帧位图，Manim 不导出“SVG 视频”。
- **视频分支不经过 PIL**。【源码】`write_frame()` 对视频走 `VideoSegmentEncoder`；只有 PNG sequence/`save_image()` 用 `Image.fromarray()`。
- **视频编码由 PyAV 完成**，不是 `subprocess ffmpeg`。0.22 安装文档不再要求单独装 FFmpeg（PyPI 依赖 `av>=15`）。
- Cairo surface 是 `FORMAT_ARGB32`（内存中反序），源码写入时做 `rgbas[0][2::-1]` 反转；对外帧契约是 **top-left origin、C-contiguous、uint8 RGBA**。【源码】

### 2.6 产物目录
```text
project/
├─ scene.py
└─ media/
   ├─ videos/<module>/<height>p<fps>/
   │  ├─ <Scene>.mp4|.mov|.webm|.gif
   │  └─ partial_movie_files/<Scene>/
   │     ├─ <hash>.mp4|.mov|.webm      # 每次 play 一个 segment
   │     └─ partial_movie_file_list.txt
   ├─ videos/<module>/<height>p<fps>/sections/     # --save_sections
   │  ├─ <Scene>_0000_<name>.mp4
   │  └─ <Scene>.json
   ├─ images/<module>/
   │  ├─ <Scene>_ManimCE_v0.22.1.png   # -s / --format=png
   │  └─ <Scene>/0000.png, ...         # --format=png-sequence
   ├─ texts/                           # Pango 文本缓存
   ├─ Tex/                             # LaTeX 中间文件缓存
   └─ logs/                            # --log_to_file
```

【文档】目录、`-s` 版本后缀、section JSON 字段见 [Output Settings](https://docs.manim.community/en/stable/tutorials/output_and_config.html)。【源码】路径模板见 [`default.cfg`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/default.cfg) 与 [`output_plan.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/output_plan.py)。默认 `media/` 相对**当前工作目录**，不是脚本目录；外部调用建议 `--media_dir` 绝对路径。

---
## 3. 关键配置
### 3.1 配置层级
从低到高：库自带 `default.cfg` → 用户级 `%APPDATA%\Manim\manim.cfg`（Windows）→ 项目级 `manim.cfg`（**与输入脚本同目录**）→ CLI 参数 → 代码里对 `config` 的赋值。【文档】[Configuration](https://docs.manim.community/en/stable/guides/configuration.html)

### 3.2 常用 CLI
| 参数 | 作用 | 注意 |
|---|---|---|
| `-ql/-qm/-qh/-qp/-qk` | 低/中/高/2K/4K 质量 | 同时改分辨率与 fps |
| `-r W,H` / `--fps` | 自定义分辨率/帧率 | 可覆盖 `-q` 预设 |
| `--format` | `auto` / `none` / `png` / `png-sequence` / `gif` / `mp4` / `webm` / `mov` | 0.22 唯一输出选择 |
| `-t/--transparent` | 透明背景 | 默认 `.mov`；`--format=mp4` 被拒绝 |
| `-s/--save_last_frame` | 只存末帧 PNG | 等价 `--format=png` |
| `--save_pngs` | **0.22 已移除** | 改用 `--format=png-sequence` |
| `-n/--from_animation_number` | 从第 n 个动画开始，`-n 0,10` 可指定范围 | **裁剪输出**，不是续写同一文件 |
| `--media_dir` | 输出根目录 | 建议绝对路径 |
| `-o/--output_file` | 输出文件名 | **不决定格式**；格式由 `--format` 决定 |
| `--disable_caching` | 禁用缓存复用 | 仍会生成缓存文件 |
| `--renderer` | `cairo` / `opengl` | 默认 cairo |
| `-p` / `-l` | 打开成品 / 实时预览 | `-l` 仅 OpenGL；`format=auto` 时不写文件 |
| `--save_sections` | 每个 section 单独出片 | 适合分块/可续接 |
| `-a/--write_all` | 渲染文件内所有 Scene | 与 `-o` 冲突 |

【文档】完整帮助见 [Configuration](https://docs.manim.community/en/stable/guides/configuration.html)。`-o movie.mov --format=mp4` 会得到 `movie.mov.mp4`，因为后缀由 format 决定；`-o` 也不能与 `-a`/多个 Scene 名同用。【文档】

### 3.3 质量与成本
| 预设 | 分辨率 | fps | 相对像素/秒（ql=1） |
|---|---|---|---|
| `-ql` | 854×480 | 15 | 1.0× |
| `-qm` | 1280×720 | 30 | 4.5× |
| `-qh` | 1920×1080 | 60 | 20.2× |
| `-qp` | 2560×1440 | 60 | 36.0× |
| `-qk` | 3840×2160 | 60 | 80.9× |

`单次 play 帧数 ≈ ceil(run_time × fps)`；总光栅化量 ∝ 宽×高×fps×时长。1080p60 约为 480p15 的 20 倍，4K60 约 81 倍；静态 `wait()` 压成一帧重复，不按此公式烧 CPU。

### 3.4 `config` 与 `manim.cfg`
```python
from manim import *
config.quality = "medium_quality"    # 同时设 pixel_width/height 与 frame_rate
config.background_opacity = 0.0      # 0 = 全透明；transparent 随之变 True
config.format = "webm"
config.media_dir = r"D:\renders\manim"
config.renderer = "cairo"            # 或 "opengl"
```

```ini
[CLI]
quality = high_quality
format = mov
background_opacity = 0
media_dir = D:/renders/manim
```

`config.transparent` 是**派生属性**：getter 为 `background_opacity < 1.0`，setter 把 opacity 设为 `not value`；`config.quality` 由像素尺寸/fps 反推，setter 设置这三者。【源码】[`utils.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/utils.py)

【源码】0.22 的 `digest_parser()` 布尔键列表里没有 `transparent`，所以 `manim.cfg` 里写 `transparent = True` 不保证生效；写 `background_opacity = 0` 更稳。代码里 `config.transparent = True` / `tempconfig({"transparent": True})` 可用。

---
## 4. 透明背景（重点）
### 4.1 `--transparent` 的行为链
```text
-t / --transparent
  → config.transparent = True
  → setter: background_opacity = 0.0
  → Camera.init_background(): color_to_int_rgba(bg, 0.0)
  → 每帧先重置为全透明背景，再画 Mobject
  → resolve_render_session(): format=auto 且 transparent → MOV
  → resolve_video_encoder(): MOV + transparent → qtrle / argb
```

【源码】`transparent` 属性与 setter 见 [`_config/utils.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/utils.py)；`init_background()` 用 `color_to_int_rgba(..., opacity)` 见 [`camera.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/camera/camera.py)；`auto → MOV` 见 [`render_session.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/render_session.py)。

`camera.background_opacity = 0` 的 setter 会重新 `init_background()`，所以**背景**会透明；但 format/encoder 已在 `Scene.__init__` 固化，不会因此从 mp4 改成 mov。要 alpha 必须在建 Scene 前设好 `config`。

### 4.2 容器/编码器矩阵（v0.22.1 默认）
| `--format` | 透明 | 编码器 | 像素格式 | 说明 |
|---|---|---|---|---|
| `mp4` | 否 | `libx264` | `yuv420p` | 默认不透明 |
| `mp4` | 是 | — | — | **直接报错**：MP4 不支持 alpha |
| `mov` | 是 | **`qtrle`** | **`argb`** | 透明默认；QuickTime Animation RLE，无损、文件大 |
| `webm` | 是 | `libvpx-vp9` | `yuva420p` | Web 友好，有损、文件小 |
| `webm` | 否 | `libvpx-vp9` | `yuv420p` | — |
| `gif` | 是 | `gif` | `pal8` | 仅 1-bit 透明，边缘硬 |
| `png` / `png-sequence` | 是 | — | PIL RGBA | 保留 alpha（【源码】推断） |

【源码】`qtrle/argb` 与 `libvpx-vp9/yuva420p` 见 [`video_encoder.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/video_encoder.py)；MP4+透明报错见 [`output.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/output.py)；GIF `pal8` 见 [`scene_file_writer.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene_file_writer.py)。【文档】FAQ 明确透明默认 `.mov`、显式 MP4 被拒、webm/gif 也可透明（[FAQ: General](https://docs.manim.community/en/stable/faq/general.html#can-manim-render-a-video-with-transparent-background)）。

### 4.3 ProRes 4444 的澄清
**CE 0.19.x 与 0.22.x 的透明分支都不是 ProRes 4444。** v0.19.0 和 v0.22.1 都写死 `qtrle` + `argb`（[v0.19.0 writer](https://github.com/ManimCommunity/manim/blob/v0.19.0/manim/scene/scene_file_writer.py)、[v0.22.1 encoder](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/video_encoder.py)）。ProRes 4444 是外部工作流：Issue #2221 中用户为 QuickTime 兼容自行改成 `prores_ks/yuva444p10le/profile 4`（[Issue #2221](https://github.com/ManimCommunity/manim/issues/2221)）。

```bash
# 可尝试让 Manim 直接用 prores_ks（未实测）
manim -qh -t --format=mov --video-codec prores_ks \
  --pixel-format yuva444p10le --encoder-option profile=4 scene.py Scene

# 更稳：先出 qtrle .mov，再用外部 ffmpeg 转 ProRes 4444
ffmpeg -i in_qtrle.mov -c:v prores_ks -profile:v 4 \
  -pix_fmt yuva444p10le -vendor apl0 out_prores4444.mov
```

### 4.4 可直接用的命令
```bash
manim -qh -t scene.py Scene                          # 透明 MOV（qtrle/argb）
manim -qh -t --format=webm scene.py Scene            # 透明 WebM
manim -qh -t --format=png scene.py Scene             # 透明单张末帧 PNG
manim -qh -t --format=png-sequence scene.py Scene    # 透明逐帧 PNG
manim -qh -t --format=mov --video-codec qtrle --pixel-format argb scene.py Scene
```

逐帧 PNG 形如 `media/images/<module>/<Scene>/0000.png`；`-t` 时是 RGBA。【文档/源码】

### 4.5 常见坑
1. **“透明输出变黑底”**：多数是播放器/合成器不显示 alpha，而非 Manim 没输出。Windows Media Player、照片、部分 VLC 皮肤会把透明当黑；MP4/H.264 本身无 alpha，转 MP4 必黑。用 `ffprobe` 看 `pix_fmt`（应为 `argb` 或 `yuva420p`），或在支持 alpha 的合成软件里验证。
2. **`--format=mp4 -t` 直接失败**：报 `ValueError: MP4 output does not support an alpha channel...`，不是静默压黑。【源码】
3. **构造后才改 `config.transparent`/`camera.background_opacity`**：背景透明了，但容器仍是构造时选的 mp4 → alpha 编码时丢失。**必须在 Scene 实例化前设 config**。
4. **透明边缘“脏边”**：Issue #4451 报告透明 PNG 图形边缘混入背景色，合成到新背景出现暗边/色边（[Issue #4451](https://github.com/ManimCommunity/manim/issues/4451)）。抗锯齿与背景色混合所致；合成时可能要 unpremultiply/despill，或改在纯色背景渲染再混合（【社区/推断】）。
5. **`qtrle` 很大、WebM 兼容性不一**：qtrle 无损 RLE，文件远大于 H.264；WebM VP9 alpha 在 Chrome/Firefox 较好，Safari/部分剪辑软件需实测。GIF 只有 1-bit alpha。【推断/源码】
6. **`format=auto` 且无 `play()/wait()`**：0.22 退回保存一张 PNG 并打 warning，不生成视频。【文档】
7. **PNG sequence 的静态 hold 会丢时长**：Cairo 对静态 `wait()` 走 `freeze_current_frame(repeat=N)`；视频分支会重复 N 帧，但 PNG 分支忽略 `repeat`，只写一张。需要保留 hold 节奏时用 WebM/MOV，或把 hold 拆成带 updater 的动画。【源码】

---
## 5. Text 与中文
### 5.1 文本栈
| 类 | 后端 | 依赖 | 适用 |
|---|---|---|---|
| `Text/MarkupText/Paragraph` | Pango（manimpango） | 系统字体 + manimpango | 中文正文、标题、富文本 |
| `Tex/MathTex` | LaTeX → DVI/XDV → dvisvgm → SVG | `latex`（默认）+ `dvisvgm`；中文需 `xelatex` + `ctex` | 数学公式、LaTeX 排版 |
| `Typst/MathTypst` | Typst | `manim[typst]` | 不想装 TeX 的公式/排版 |
| `SVGMobject` / `ImageMobject` | SVG / 位图 | svgelements / Pillow | 预制图标、截图 |

【文档】两条主路径与 Typst 可选依赖见 [Rendering Text and Formulas](https://docs.manim.community/en/stable/guides/using_text.html)。

### 5.2 `Text` 与中文字体
```python
from manim import *

class ChineseText(Scene):
    def construct(self):
        t = Text("你好，Manim", font="Microsoft YaHei", font_size=48)
        self.play(Write(t))
```

- `Text` 用 Pango，官方明确支持非英文字符；`font` 是**系统字体 family 名**，`warn_missing_font=True` 时不在 `manimpango.list_fonts()`（大小写敏感）里会警告。【文档】[Text reference](https://docs.manim.community/en/stable/reference/manim.mobject.text.text_mobject.Text.html)
- 先查实际 family 名：`import manimpango; print([f for f in manimpango.list_fonts() if any(k in f for k in ("YaHei","SimHei","Noto"))])`。
- Windows 常见：`Microsoft YaHei`（微软雅黑）、`SimHei`（黑体）；`Noto Sans SC`/`Noto Sans CJK SC` 需自行安装，名字因版本而异。【社区】官方只保证 Pango 能渲染非英文，不保证某个字体名在每个系统存在；以 `list_fonts()` 为准。
- 中文显示成方块/问号：先确认字体存在，再确认 family 拼写；`Text` 不会自动找中文字体，Pango fallback 取决于系统字体配置。

### 5.3 `Tex/MathTex` 的 LaTeX 管线
```text
MathTex(r"a^2 + b^2 = c^2")
  → .tex（默认 standalone、english babel/amsmath/amssymb）
  → latex -interaction=batchmode -output-format=dvi ...
  → .dvi → dvisvgm --no-fonts --page=1 ...
  → .svg → SVGMobject → VMobject（可动画 Bézier 路径）
```

【源码】默认 `latex`/`.dvi`/preamble 见 [`tex.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/utils/tex.py)；`subprocess.run(["latex", ...])` 与 `dvisvgm` 见 [`tex_file_writing.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/utils/tex_file_writing.py)。

| 缺失 | 现象 |
|---|---|
| `latex` 不在 PATH | `subprocess.run` 抛 `FileNotFoundError: ... 'latex'`；不会自动降级 |
| `dvisvgm` 不在 PATH | `FileNotFoundError`；命令跑了但没产物则 `ValueError: Your installation does not support converting ... to SVG` |
| 缺宏包 | `latex` 非 0，打印 `.log` 错误并抛 `ValueError: latex error converting to dvi` |

【源码】+【社区】报错文本可参考 [这篇中文排错文](https://juejin.cn/post/7701511332076896256)（非官方，仅作现象参考）。

### 5.4 中文进 LaTeX：默认为什么不行
默认模板是 `\usepackage[english]{babel}` + `inputenc` 路径，编译器是 `latex`（不是 XeLaTeX）。`MathTex(r"\text{面积}")` 通常会报 `! Package inputenc Error: Unicode character 面 (U+9762) not set up for use with LaTeX.`；Manim 源码里也有 `insight_inputenc_error` 专门提示。【源码】

```python
# 方案 1（推荐）：中文给 Text，公式给 MathTex，再 VGroup 排版
title = Text("勾股定理", font="Microsoft YaHei")
eq = MathTex(r"a^2 + b^2 = c^2")

# 方案 2：整段用 ctex 模板（需 xelatex + ctex 宏包）
Tex("你好，世界 \\LaTeX", tex_template=TexTemplateLibrary.ctex)
```

【文档】`TexTemplateLibrary.ctex` 要求系统安装 `ctex`，示例见 [Using Text](https://docs.manim.community/en/stable/guides/using_text.html)；【源码】该模板 `tex_compiler="xelatex"`、`output_format=".xdv"`、preamble 含 `\usepackage[UTF8]{ctex}`，见 [`tex_templates.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/utils/tex_templates.py)。

其他 CJK 坑：`ctex` 需要 `xetex/ctex` 宏包（TinyTeX 包列表含 ctex/xetex/dvisvgm，见 [安装文档](https://docs.manim.community/en/stable/installation/uv.html)）；含中文/空格的路径、中文用户名可能让 LaTeX 子进程失败（【社区】，建议纯 ASCII 路径）；`MathTex` 里的中文字体由 TeX 模板决定，不如 `Text` 可控。

**没有 LaTeX 时的降级**：正文用 `Text`/`MarkupText`；公式可用 `Typst`/`MathTypst`（`pip install "manim[typst]"`，0.21+）；已有排版结果走 `SVGMobject`（SVG）或 `ImageMobject`（PNG）；中英混排则 `Text` + `MathTex` 分组，或 `ctex` 模板。

---
## 6. 典型使用方式
### 6.1 最小 Scene
```python
from manim import *

class SquareToCircle(Scene):
    def construct(self):
        square = Square()
        circle = Circle()
        circle.set_fill(PINK, opacity=0.5)
        self.play(Create(square))
        self.play(Transform(square, circle))
        self.play(FadeOut(square))
```

```bash
manim -pql scene.py SquareToCircle
```

【文档】逐行解释见 [Quickstart](https://docs.manim.community/en/stable/tutorials/quickstart.html)。

### 6.2 常用动画
常用动画：`Create`（按路径画）、`Write`（写字/公式）、`FadeIn`/`FadeOut`、`Transform`（把 a 插值成 b，a 仍在）、`ReplacementTransform`（用 b 替换 a）、`mob.animate.shift(...)`（对任意方法插值）。`Transform` 与 `.animate` 的差异见 [Quickstart](https://docs.manim.community/en/stable/tutorials/quickstart.html)。

### 6.3 社区推荐工作流
1. `manim init project my-project --default` 生成 `main.py` + `manim.cfg`。【文档】
2. 开发用 `manim -pql main.py SceneName` 快速迭代；只看末帧用 `-s`。
3. 定稿用 `-qh`/`-qk`；Manim 会复用未变化的 partial movie 缓存。
4. 长视频用 `self.next_section("...")` 切章，加 `--save_sections` 输出每章独立视频 + JSON。
5. 编辑器可用 VS Code Manim Sideview（官方注明非官方维护）；Jupyter 用 `%%manim`。

【文档】[Quickstart](https://docs.manim.community/en/stable/tutorials/quickstart.html)、[Output Settings](https://docs.manim.community/en/stable/tutorials/output_and_config.html)。

### 6.4 作为库被外部程序调用
```python
from manim import Scene, tempconfig

class MyScene(Scene):
    def construct(self):
        ...

with tempconfig({
    "quality": "medium_quality",
    "format": "webm",
    "transparent": True,
    "media_dir": r"D:\renders\manim",
}):
    scene = MyScene()          # 必须在 tempconfig 内构造
    scene.render()
    print(scene.renderer.file_writer.final_file_path)
```

- **Scene 必须在 `tempconfig` 内实例化**；0.22 在 `__init__` 就固化 format/encoder/路径，block 外 new Scene 会用旧配置。【文档/源码】
- **`Scene.render()` 返回 bool**（是否请求交互重跑），不返回路径；产物读 `scene.renderer.file_writer.final_file_path`，PNG sequence 时该值是目录。【源码/文档】
- `config.digest_args(args)` 接收 **`argparse.Namespace`**（Manim CLI 解析后的对象），不是字符串列表；它要求 `args.file`、`args.scene_names` 等字段。外部程序别手拼 Namespace，优先 `tempconfig`。【源码】
- **`manim.renderer` 不是“一键渲染”API**。渲染入口是 `Scene.render()`；`CairoRenderer/OpenGLRenderer` 是内部实现，0.22 与 0.30 的模块路径已变化（0.30 把相机绘制移入 renderer）。不要写 `from manim.renderer import render`。
- 子进程调用更稳：`python -m manim ...` 可避开 ManimGL 的 `manim` 冲突；用绝对 `--media_dir` + `-o` 固定输出，退出码判断成功，stdout 解析 `File ready at '...'`。
- 缓存按每次 `play()` 的调用哈希复用；改代码/参数会失效。`--disable_caching` 只禁用复用，仍写缓存文件。可复现需锁 `config.seed`、字体、LaTeX 与 Manim 版本。

---
## 7. 对“Agent 用短片段 + 透明 + 可续接”最关键的 3 个约束
### 约束 1：透明与容器必须在 `Scene` 构造前决定
0.22 在 `Scene.__init__` 就把 `format`、`transparent`、分辨率、fps、编码器解析为不可变 `session_spec`。`scene.camera.background_opacity = 0` 只会让**背景**透明，不会把已选定的 mp4/H.264 变成带 alpha 的容器。

**做法**：CLI 用 `-t --format=webm|mov`；或在 `tempconfig` 内先设 `transparent/format` 再 `MyScene()`；路径读 `scene.renderer.file_writer.final_file_path`。

### 约束 2：透明默认是 MOV+qtrle，不是 ProRes；跨平台消费选 WebM 或 PNG 序列
- `qtrle/argb`：无损、文件巨大，QuickTime 友好；Windows 播放器/部分剪辑软件可能把 alpha 显示成黑底。
- `webm/VP9/yuva420p`：浏览器 `<video>` 友好、文件小；Safari/部分工具需实测。
- `png-sequence`：合成最稳、逐帧 alpha，但文件数≈实际渲染帧数；静态 `wait()` 只写一张，hold 会丢时长（见 §4.5）。
- `mp4`：**没有 alpha**，`-t` 直接报错；任何“透明 MP4”都是转码后丢 alpha 的结果。

**做法**：Web/笔记嵌入优先 WebM；后期合成优先 PNG 序列；归档/QuickTime 用 MOV qtrle。不要假设“透明 MOV 在任何播放器都能直接看”。

### 约束 3：断点续渲靠缓存，不靠 `-n` 续写；片段末帧有 1/fps 缺口
- `-n/--from_animation_number` 是**裁剪输出范围**：从第 n 个动画开始，之前的不会出现在最终文件里；不是“往同一文件追加”。
- 真正的“续”是 **partial movie 缓存**：每次 `play()` 一个哈希 segment，未变化的 play 复用；但改分辨率/fps/编码器/代码都会让缓存失效（0.22 cache key 含 encoder 设置）。
- 需要分块独立产物时，用 `next_section()` + `--save_sections`，每段一个视频 + JSON 索引，最适合 Agent 逐段生成/替换。
- 官方文档明确最后一帧是 `run_time - 1/fps` 的状态；相邻片段首尾相接建议段末补 `self.wait(1 / config.frame_rate)` 或多留一帧重叠，否则可能 1 帧跳变。

---
## 8. 主要来源
**官方文档/元数据**

- [PyPI manim 0.22.1](https://pypi.org/project/manim/)｜[GitHub Release v0.22.1](https://github.com/ManimCommunity/manim/releases/tag/v0.22.1)｜[v0.22.0 changelog](https://docs.manim.community/en/stable/changelog/0.22.0-changelog.html)
- [FAQ: Installation](https://docs.manim.community/en/stable/faq/installation.html)｜[FAQ: General](https://docs.manim.community/en/stable/faq/general.html)｜[FAQ: OpenGL](https://docs.manim.community/en/stable/faq/opengl.html)
- [Deep dive](https://docs.manim.community/en/stable/guides/deep_dive.html)｜[Output Settings](https://docs.manim.community/en/stable/tutorials/output_and_config.html)｜[Configuration](https://docs.manim.community/en/stable/guides/configuration.html)
- [Rendering Text and Formulas](https://docs.manim.community/en/stable/guides/using_text.html)｜[Quickstart](https://docs.manim.community/en/stable/tutorials/quickstart.html)
- [Installing Manim locally（TinyTeX 包列表）](https://docs.manim.community/en/stable/installation/uv.html)｜[Text reference](https://docs.manim.community/en/stable/reference/manim.mobject.text.text_mobject.Text.html)
- [Camera reference](https://docs.manim.community/en/stable/reference/manim.camera.camera.Camera.html)｜[PyPI manimgl 1.7.2](https://pypi.org/project/manimgl/)

**v0.22.1 源码**

- [`scene.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene.py)｜[`scene_file_writer.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/scene_file_writer.py)｜[`video_segment_encoder.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/scene/video_segment_encoder.py)
- [`camera.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/camera/camera.py)｜[`_config/utils.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/utils.py)｜[`_config/output.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/output.py)
- [`render_session.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/render_session.py)｜[`video_encoder.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/video_encoder.py)｜[`output_plan.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/output_plan.py)｜[`default.cfg`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/_config/default.cfg)
- [`tex.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/utils/tex.py)｜[`tex_templates.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/utils/tex_templates.py)｜[`tex_file_writing.py`](https://github.com/ManimCommunity/manim/blob/v0.22.1/manim/utils/tex_file_writing.py)

**Issue/社区**

- [Issue #2221（qtrle → prores_ks 的用户 hack）](https://github.com/ManimCommunity/manim/issues/2221)｜[Issue #4451（透明 PNG 边缘混背景色）](https://github.com/ManimCommunity/manim/issues/4451)
- [StackOverflow：qtrle/argb 透明 MOV 的 ffprobe 输出](https://stackoverflow.com/questions/65531228/transparent-movie-with-video-format-qtrle-unplayable-in-quicktime)
- [中文排错：缺少 latex/ctex（非官方）](https://juejin.cn/post/7701511332076896256)
