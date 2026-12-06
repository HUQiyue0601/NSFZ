# 南山访知 v0.1.0

> 2026-12-07 · 首个可安装的 demo 版本

## 亮点

- **在书页上框选就能讲**：导入 PDF/EPUB，框选一段，写下问题，Agent 把透明讲解动画卡片放回框选处旁边。
- **知识网络 + 教学链**：后端会先整理全书知识点与关系，再按先修顺序决定「先看什么」。
- **动画为讲解而生**：kviz 产出透明 WebM 片段链，上一段末帧就是下一段首帧，可单独重渲、循环播放。
- **知乎接入**：通过知乎开放平台 MCP 接入站内搜索、全网搜索、热榜、直答。
- **可安装、可分发**：Windows 按用户安装的 `setup.exe` + 源码 zip；不需要管理员。

## 安装

**setup.exe**

```powershell
nanshanfangzhi-0.1.0-setup.exe
```

默认安装到 `%LOCALAPPDATA%\NanshanFangzhi`。如果系统 `python` 不是 3.12：

```powershell
nanshanfangzhi-0.1.0-setup.exe /PYTHON="C:\Path\To\python.exe"
```

**zip**

解压到可写目录，运行 `packaging\install.ps1 -CheckOnly`，再运行 `packaging\install.ps1`，最后双击 `start.cmd`。

详细配置见 `packaging\POST-INSTALL.md`。

## 这次修复/改进

- **EPUB 解析内置化**：移除 AGPL 的 `ebooklib`，改用 `zipfile` + `lxml`/BeautifulSoup；按 spine 顺序读取，支持 NCX/nav 章名和相对路径/URL 编码插图。
- **安装器前置检查**：缺 Python 3.12+、Node 20.19+、ffmpeg 时在复制文件前退出，不再留下半成品。
- **安装日志**：安装过程写入 `install.log`；失败先看它。
- **`/PYTHON` 参数**：可以显式指定 Python 解释器。
- **卸载清理**：清掉三个服务的 `.venv`、`board/node_modules`、`board/dist`、`start.cmd`、`install.log`；保留 `data` 和 `.kviz`。
- **隔离验证脚本**：新增 Windows Sandbox `.wsb` 生成器、沙箱测试脚本和 VM 检查清单。

## 验证

- fz 全量测试：**70 passed**
- 真实 EPUB《追风筝的人》：31 章、229 段、197,262 字、2 张图，章名从 NCX 正确读取
- 安装器本机非隔离冒烟：前置检查能拦住缺依赖；完整安装 exit 0，生成 `start.cmd`、`install.log` 和三个 `.venv`；卸载 exit 0，安装目录被完全删除
- 真 Windows Sandbox/VM 验证：本机是 Windows 10 Home，无法执行；脚本已备好，需在 Pro/Enterprise 或 VM 上跑

## 已知限制

- 安装器仍是**引导安装**：需要本机已有 Python 3.12+、Node 20.19+、ffmpeg；TeX 可选，不是完全离线包。
- 安装包没有代码签名，Windows SmartScreen 可能提示未知发布者。
- 知识网络还没搬上白板界面；AI 还看不到自己生成的预览图；没有取消 run 的接口。
- `board` 用 Vite preview 跑，不是生产级服务器；正式部署还需要网关、HTTPS、鉴权。
- 代码元数据是 `0.1.0`，README 里仍提到 harness `v0.5`，版本口径待统一。
- 第三方许可仍需注意：tldraw 水印/授权、GPL 版 ffmpeg、TinyTeX、微软雅黑等。

## 文件

| 文件 | 大小 | SHA256 |
|---|---|---|
| `nanshanfangzhi-0.1.0-setup.exe` | 4.8 MB | `7bdd07b8317db03a48cfe08894b58aa45430b14318bbf6ebfdf78b4eb1eb3284` |
| `nanshanfangzhi-0.1.0-win64.zip` | 4.6 MB | `55e92d3669afc6d0da05eeed1e9f149554ac1a4c9a08c6492cf99a998edacb4f` |

## 升级

升级前备份 `fz-ctx-manager-repository\.env`、`fz-ctx-manager-repository\data`、`manim-modification-repository\.kviz`；覆盖安装或卸载后重装，数据目录不会被自动删除。
