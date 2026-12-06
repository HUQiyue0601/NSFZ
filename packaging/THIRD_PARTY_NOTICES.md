# 第三方依赖与许可提示

这份清单只覆盖打包时最需要留意的依赖，不是完整法律意见。真正对外分发前，建议做一次依赖许可证扫描并让法务确认。

## 需要优先处理

| 依赖 | 许可证 | 影响 |
|---|---|---|
| **ebooklib**（fz 的 EPUB 解析） | **AGPL-3.0-or-later** | 分发包含它的程序可能触发 AGPL 的源码提供义务。发布前建议改为可选依赖、替换实现，或做合规确认。 |
| **tldraw**（白板） | **tldraw license**（商业授权） | 生产/商用需要 license key；开发模式带水印。demo 可以，正式商业发行要单独授权。 |
| **FFmpeg**（当前本机 9.0.2-full_build） | **GPLv3**（该构建启用了 `--enable-gpl --enable-version3`） | 不要直接把这份二进制塞进安装包；需要 GPL 合规，或改用 LGPL 构建。 |
| **TinyTeX / TeX Live** | LPPL | 只随 TeX 发行版分发，注意保留其许可文件。 |
| **Microsoft YaHei** | 微软专有字体 | 系统字体，不能随作品再分发；跨机器或商用建议换思源黑体/Noto Sans CJK。 |

## 主要运行依赖

| 依赖 | 许可证 |
|---|---|
| React、React DOM | MIT |
| Vite | MIT |
| TypeScript | Apache-2.0 |
| pdfjs-dist | Apache-2.0 |
| react-markdown、remark-gfm | MIT |
| lightningcss（构建期） | MPL-2.0 |
| FastAPI | MIT |
| Starlette、Uvicorn | BSD-3-Clause |
| HTTPX、websockets | BSD-3-Clause |
| pypdf | BSD-3-Clause |
| networkx | BSD-3-Clause |
| BeautifulSoup4 | MIT |
| lxml | BSD-3-Clause |
| tiktoken | MIT |
| Pillow | MIT-CMU |
| python-dotenv | BSD-3-Clause |
| python-multipart | Apache-2.0 |
| fonttools | MIT |
| mcp（Python SDK） | MIT |
| manim | MIT |
| ManimPango | MIT |
| PyAV | BSD-3-Clause |

## 其他资产

- `board/public/demo.webm` 来自 MDN 的 CC0 示例视频。
- 仓库内的示例动画、截图和 `docs/images` 由本项目生成；截图里出现的 tldraw 界面仍受 tldraw 许可约束。
- 书籍 PDF、知乎问答与模型输出不属于本仓库的 MIT 授权范围，各有自己的版权/服务条款。

## 与根 LICENSE 的关系

根目录 `LICENSE` 的 MIT 只覆盖**本项目自己写的代码**。上面这些第三方依赖、字体、二进制和内容仍按各自许可证或条款使用；MIT 不会自动改变它们的授权。
