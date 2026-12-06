# 打包与安装说明

这个目录负责把「南山访知」做成可分发、可安装的 Windows 演示包。它不改变业务代码，只负责**收什么、排除什么、怎么校验、怎么装**。

最短路径见 [QUICKSTART.md](QUICKSTART.md)；装好后的模型配置、启动和卸载见 [POST-INSTALL.md](POST-INSTALL.md)。

## 构建分发包

```powershell
node packaging/build.mjs
```

可选参数：

| 参数 | 作用 |
|---|---|
| `--fresh` | 先 `npm ci` 再构建前端 |
| `--no-install` | 不安装依赖，直接用现有 `node_modules` 构建 |
| `--skip-build` | 复用已有的 `board/dist` |
| `--keep-stage` | 保留 `packaging/stage/` 便于检查 |

产物：

```text
packaging/dist/nanshanfangzhi-0.1.0-win64.zip
packaging/dist/SHA256SUMS.txt
```

构建流程是：复制白名单目录 → `npm run build` → 放入 `board/dist` → 预检 → 打 zip → 生成 SHA256。

## 安装程序（Inno Setup）

装了 Inno Setup 6 之后：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build-installer.ps1
```

产物：

```text
packaging/dist/nanshanfangzhi-0.1.0-setup.exe
packaging/dist/SETUP-SHA256.txt
```

安装器按用户安装到 `%LOCALAPPDATA%\NanshanFangzhi`，不需要管理员；安装时会自动运行 `install.ps1`，所以仍然需要 Python / Node / ffmpeg（TeX 可选），并且首次需要网络。

如果 `python` 不在 PATH 或不是 3.12，可以显式指定：

```powershell
nanshanfangzhi-0.1.0-setup.exe /PYTHON="C:\Path\To\python.exe"
```

安装脚本的完整输出会写到安装目录下的 `install.log`，失败时先看这个文件。

## 用 zip 包安装

在目标 Windows 机器上解压后，用 PowerShell 运行。请解压到**普通用户可写的目录**（例如 `D:\Apps\nanshanfangzhi`），不要放 `Program Files`；安装脚本会在这里创建 `.venv`、`node_modules` 和 `start.cmd`。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\install.ps1 -CheckOnly
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\install.ps1
```

| 参数 | 作用 |
|---|---|
| `-CheckOnly` | 只检查 Python / Node / npm / uv / ffmpeg / TeX，不安装 |
| `-SkipBoard` | 跳过 `npm ci` 与前端构建（需要已有 `board/dist`） |
| `-Fresh` | 强制重新 `npm ci` |
| `-Python <path>` | 指定 Python 解释器 |

> `install.ps1` 含中文，必须保存为 **UTF-8 with BOM**。Windows PowerShell 5.1 在没有 BOM 时会按 ANSI 读取，导致中文和引号解析失败。

安装脚本会：

1. 检查 Python 3.12+、Node 20.19+（或 22.12+）、npm；缺 `uv` 时回退到 `venv + pip`。
2. 为 fz / kviz / kgraph 创建 `.venv` 并安装依赖。
3. 在 `board/` 执行 `npm ci` 和 `npm run build`。
4. 生成根目录 `start.cmd`。

`.env` 不会被创建、复制或覆盖；模型凭据需要手动从 `.env.example` 复制后填写。

## 运行

```powershell
.\start.cmd
```

等价于：

```powershell
node integration/start-all.mjs --prod
```

`--prod` 使用已构建的 `board/dist`（Vite preview），开发时仍然可以用 `node integration/start-all.mjs` 走 Vite dev。

## 目标机器要求

- Windows 10/11 x64
- Python 3.12+
- Node.js 20.19+（或 22.12+）与 npm
- ffmpeg（透明 WebM 编码必需）
- TeX（仅 MathTex 公式需要，可选）
- 首次安装需要网络（`uv sync` / `npm ci`）

## 包内包含

- 根 `LICENSE`、`README.md`、`VERSION`
- `integration/` 启动、MCP 注册、联调脚本
- `board/` 源码、配置与构建后的 `dist`
- `fz-ctx-manager-repository/` 源码、测试、文档、`uv.lock`
- `manim-modification-repository/` 源码、测试、示例、`web/`、`uv.lock`
- `knoledge-relevancy-graph/` 源码、测试、文档、`uv.lock`
- `packaging/` 构建与安装脚本

## 明确排除

- `.env`、`.env.local`：凭据由使用者手动配置
- `data/`、`.kviz/`、`media/`：运行时会话、书籍、渲染产物
- `.venv/`、`node_modules/`、`.tools/`：本机依赖与工具链
- `__pycache__/`、`.pytest_cache/`、`*.pyc`、日志与临时文件
- `COMMIT_MSG*`：开发草稿
- `manim-modification-repository/docs/05-提交说明.md`：内部提交说明，含本机路径
- 根目录 `docs/`、`产品说明计划书.md`、`南山访知-项目介绍.md`：仍在编辑的介绍材料，暂不进包

## 发布前必须处理

> EPUB 解析已改为项目内实现（`zipfile` + `lxml`/BeautifulSoup），不再依赖 AGPL 的 `ebooklib`；这条阻塞项已消除。

1. **tldraw 是商业授权**：生产/商用需要 license key；开发模式带水印。demo 可以，正式商业发行不行。
2. **ffmpeg / TinyTeX / 微软雅黑**：各有自己的许可，不能简单按 MIT 再分发；如果安装包要捆绑二进制或字体，需要单独做 notices 与合规确认。
3. **版本口径**：代码元数据是 `0.1.0`，README 里仍提到 harness `v0.5`；发布前统一。
4. **Vite preview 不是生产服务器**：它只适合本地演示。正式对外部署仍需要等价网关（`/api`、`/ws`、`/kviz`）、HTTPS、鉴权与进程守护。

## 还没做

- 代码签名与 SmartScreen 处理
- 把 Python / Node / ffmpeg / TeX 一起塞进安装包
- 自动更新
- 中文安装界面（当前用 Inno Setup 默认英文框架，自定义任务/状态文本是中文）
- 干净机器上的完整安装回归

这一版已经产出**可复现的源码包 + Inno Setup 安装器**；上面几项是正式发布前还要补的。
