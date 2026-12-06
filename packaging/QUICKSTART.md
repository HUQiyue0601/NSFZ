# 南山访知 · 快速使用

## 先确认你拿到的是哪个文件

- `nanshanfangzhi-0.1.0-win64.zip`：源码包，需要先跑安装脚本准备 Python/Node 依赖。
- `nanshanfangzhi-0.1.0-setup.exe`：Inno Setup 安装程序，双击安装；安装过程中会自动跑同一套安装脚本。

两种方式都需要：**Python 3.12+、Node.js 20.19+（或 22.12+）、ffmpeg**。TeX 可选，只影响 MathTex 公式。

## 用 zip 包

1. 解压到普通用户可写的目录，例如 `D:\Apps\nanshanfangzhi`，不要放 `Program Files`。
2. 打开 PowerShell，进入解压后的目录：
   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\install.ps1 -CheckOnly
   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\install.ps1
   ```
   `-CheckOnly` 只检查环境；第二条会创建 `.venv`、`npm ci`、构建前端，首次需要网络。
3. 把 `fz-ctx-manager-repository\.env.example` 复制为 `.env`，填入模型凭据；知乎 token 可选。
4. 双击生成的 `start.cmd`，浏览器打开 `http://localhost:5173`。

## 用 setup.exe

1. 双击 `setup.exe`，安装到默认的 `%LOCALAPPDATA%\NanshanFangzhi`（按用户安装，不需要管理员）。
2. 安装器会复制文件并运行 `install.ps1`；首次需要网络。如果系统 `python` 不是 3.12，可用 `setup.exe /PYTHON="C:\Path\To\python.exe"` 指定。
3. 安装完从开始菜单/桌面启动。
4. 仍然需要手动配置 `fz-ctx-manager-repository\.env`（安装器不会创建/覆盖它）。

## 常见问题

- 端口 `8300 / 8400 / 8765 / 5173` 必须空闲。
- ffmpeg 必须在 PATH，或放在 `.tools\ffmpeg\bin`。
- 没装 TeX 也能用，只是 `MathTex` 公式会受限。
- 模型 key 写错时，board 能打开，但生成会失败；先看 `start.cmd` 窗口里的报错。
- 更详细的构建、排除范围和许可说明见 [README.md](README.md) 与 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 装好之后的模型配置、启动、数据位置和卸载说明见 [POST-INSTALL.md](POST-INSTALL.md)。
