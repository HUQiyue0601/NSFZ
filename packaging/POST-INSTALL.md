# 安装后配置

## 1. 找到安装目录

- 用 `setup.exe` 安装：默认在 `%LOCALAPPDATA%\NanshanFangzhi`。
- 用 zip：就是你解压出来的目录。

后面的命令都在这个目录里执行。

## 2. 配置模型（必做）

把示例配置复制成真正的 `.env`：

```powershell
Copy-Item fz-ctx-manager-repository\.env.example fz-ctx-manager-repository\.env
notepad fz-ctx-manager-repository\.env
```

至少填这三项：

```ini
FZ_DEFAULT_BASE_URL=https://你的模型服务/v1
FZ_DEFAULT_API_KEY=你的 key
FZ_DEFAULT_MODEL=你的模型名
```

再把工作区指到安装目录（把路径换成你自己的）：

```ini
FZ_WORKSPACE=C:\Users\你的用户名\AppData\Local\NanshanFangzhi
```

可选：

- `ZHIHU_TOKEN`：要用知乎搜索/直答时填；不用就留空，不影响本地书籍和动画。
- 思考模型建议把 `max_output_tokens` 设为 8000 以上，否则推理过程可能把输出预算吃光。

改完 `.env` 要重启服务。如果改了模型配置但不生效，删掉 `fz-ctx-manager-repository\data\models.json` 再启动。

## 3. 启动

双击安装目录里的 `start.cmd`，或在 PowerShell 里：

```powershell
node integration/start-all.mjs --prod
```

然后打开 `http://localhost:5173`。

启动前确认 `8300 / 8400 / 8765 / 5173` 四个端口空闲。

## 4. 第一次使用

1. 点「导入书本(PDF)」，选一本 PDF 或 EPUB。
2. 在页面上拖一个框，写下你想让它讲的内容。
3. 提交后等动画卡片出现，点开循环播放。

运行数据位置：

- `fz-ctx-manager-repository\data`：会话、书籍、插图、模型/MCP 配置
- `manim-modification-repository\.kviz`：渲染出的动画片段

这两个目录都是你的本地数据，**不要随安装包发给别人**。

## 5. 常见问题

| 现象 | 处理 |
|---|---|
| 启动时提示找不到 Python | 装 Python 3.12+，或安装时用 `/PYTHON="C:\Path\To\python.exe"` |
| 动画不生成/编码失败 | 确认 `ffmpeg` 在 PATH；没有它透明 WebM 无法编码 |
| 公式报错 | 装 TeX（TinyTeX/TeX Live）；不装只影响 MathTex |
| 模型 401/403 | 检查 `.env` 的 base URL、key、模型名；改完重启 |
| 端口被占用 | 停掉占用 8300/8400/8765/5173 的进程 |
| 页面能开但生成失败 | 先看安装目录的 `install.log` 和 `start.cmd` 窗口报错 |
| Windows 提示未知发布者 | 安装包没有代码签名；确认来源和 SHA256 后再运行 |

## 6. 更新与卸载

- 更新：先备份 `.env`、`data`、`.kviz`，再用新安装包覆盖安装。
- 卸载：Windows「设置 → 应用 → 南山访知」。
- 卸载会清掉 `.venv`、`node_modules`、`board/dist`、`start.cmd` 和 `install.log`，但**不会主动删** `data` 和 `.kviz`；不需要就手动删安装目录。

## 7. 安全提醒

`.env` 里有模型 key，`data` 里有你的书和对话。发给别人前只发安装包，不要发这两个目录；如果 key 曾经泄露，去服务商后台轮换。
