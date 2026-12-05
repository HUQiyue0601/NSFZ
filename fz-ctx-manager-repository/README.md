# fz-ctx-manager

“知识梳理与可视化讲解 agent 软件”的后端 harness demo：为前端笔记软件提供会话/上下文管理、多模型并发调用、工具/MCP/子代理能力。

## 快速开始（uv，不污染主机）

```powershell
uv sync                      # 创建 .venv (Python 3.12) 并安装依赖
Copy-Item .env.example .env  # 填写真实模型凭据（可选）
uv run fz-ctx-manager        # 启动服务，默认 http://127.0.0.1:8300
```

交互式接口调试：`http://127.0.0.1:8300/docs`

## 文档

- [docs/设计方案.md](docs/设计方案.md) — 架构与已确认决策
- [docs/接口文档.md](docs/接口文档.md) — 全部 REST/SSE/WS/工具接口
- [docs/外部对接契约.md](docs/外部对接契约.md) — 建图产物 / 图检索 API / context_blocks 草案

## 测试

```powershell
uv run pytest -q
```

自动化测试使用内置 OpenAI 兼容 mock 模型 + 随机生成样本（书籍/消息），不依赖外部 key。

## 核心能力

- 一本书（txt/md/pdf/epub）= 一个会话；全文解析分章分块入库，按需注入
- 连续上下文：token 预算阈值自动摘要压缩，保留最近轮原文
- 多套 OpenAI 兼容模型配置（base_url/key/model），会话间与会话内子代理并发
- 工具：书读取、联网搜索/抓取、图检索客户端、子代理派发；MCP（HTTP/stdio）；前端 WS 注册工具反向调用
- 异步子代理与全书知识连通图构建任务（产出标准 nodes/edges JSON 供外部图程序取用）