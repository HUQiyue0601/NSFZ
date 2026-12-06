# 安装器隔离验证

这里放的是**在隔离环境里验证 setup.exe** 的辅助脚本，不会影响当前仓库的业务代码。

## Windows Sandbox（最快，需 Pro/Enterprise）

1. 生成沙箱配置（默认把 `packaging/dist` 只读挂进 `C:\installer`，把输出写到临时目录）：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\tests\make-sandbox.ps1
   ```

2. 双击生成的 `.wsb`，或在支持 Sandbox 的机器上运行：

   ```powershell
   WindowsSandbox.exe "$env:TEMP\nsfz-sandbox.wsb"
   ```

3. 看宿主输出目录里的 `result.json` / `setup.log`。

### 干净沙箱：验证“缺依赖会拦住”

干净的 Windows Sandbox 没有 Python/Node/ffmpeg。安装器应该在前置检查阶段就退出，**不复制文件、不创建安装目录**。

期望结果：

- `result.json` 里 `preflight_blocked = true`
- `install_dir_exists = false`
- `setup.log` 里能看到缺 Python/Node 的初始化失败记录

如果安装器仍然把文件复制进去了，说明前置检查没生效。

### 完整安装：先装运行时再测

在沙箱里先安装 Python 3.12+、Node 20.19+、ffmpeg（TeX 可选），然后：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File packaging\tests\make-sandbox.ps1 -FullInstall
```

或者直接在沙箱里运行：

```powershell
C:\tests\sandbox-test.ps1 -OutDir C:\out -FullInstall
```

完整安装会执行 `install.ps1`，首次需要网络，可能几分钟。若沙箱里的 `python` 不是 3.12，可在安装时加 `/PYTHON="C:\Path\To\python.exe"`。检查：

- `install_dir_exists = true`
- `start_cmd_exists = true`
- `board_dist_exists = true`
- `fz_venv_exists / kviz_venv_exists / kgraph_venv_exists = true`
- `env_created = false`（`.env` 应该由使用者手动创建）

## 一次性 Windows VM（最完整）

推荐用 Hyper-V / VirtualBox / VMware 建一台干净 Windows 10/11，先打快照：

1. 不装 Python/Node/ffmpeg，跑 setup，确认前置检查拦住且没有半成品目录。
2. 装运行时，再跑 setup，确认依赖安装、前端构建、`start.cmd`、快捷方式。
3. 启动应用，打开 `http://localhost:5173`，确认能导入 PDF/EPUB。
4. 卸载，确认 `.venv` / `node_modules` / `dist` 被清掉，`data` 按预期保留。
5. 回滚快照。

## 在非隔离机器上做冒烟测试

如果只想验证文件复制和安装脚本，可以在当前机器用临时目录：

```powershell
setup.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /NOICONS /DIR="$env:TEMP\nsfz-smoke" /LOG="$env:TEMP\nsfz-smoke.log"
```

这会使用本机已装的 Python/Node/ffmpeg，**不能证明干净机器可用**；测完记得运行安装目录里的 `unins000.exe` 卸载，并删除临时目录。

## 限制

- 安装器默认是 Inno Setup 英文向导（自定义任务/状态文本为中文）；要中文向导需补语言文件。
- 没有代码签名，SmartScreen 可能提示。
- 当前安装器不捆绑 Python/Node/ffmpeg/TeX；干净机器上必须先装这些。
- 没有自动更新。
