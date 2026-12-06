# knowledge-relevancy-graph

「知识梳理与可视化讲解 agent 软件」的**后端知识连通图组件**。一本书 = 一个会话。

harness（`fz-ctx-manager`，同仓兄弟目录）负责书籍解析、LLM 建图抽取、上下文与模型调用；
本程序负责**图存储索引、分层筛选、用户状态标注、算法检索与教学链生成**。

## 快速开始（uv，不污染主机）

```powershell
uv sync                        # 创建 .venv (Python 3.12) 并安装依赖
Copy-Item .env.example .env    # 按需修改 KG_HARNESS_URL
uv run knowledge-graph         # http://127.0.0.1:8400
```

启动后自动连 harness `WS /ws/frontend` 注册 7 个 agent 工具，harness 侧**无需改配置**。
若要用 harness 内置 `graph_query`，在其 `.env` 设 `GRAPH_RETRIEVAL_URL=http://127.0.0.1:8400`。

交互式接口调试：`http://127.0.0.1:8400/docs`

## 文档

- **[docs/算法详解.md](docs/算法详解.md) — 算法完整说明：六阶段流水线、公式推导、可复现数值示例、参数总表、设计取舍**
- [docs/设计方案.md](docs/设计方案.md) — 架构、决策背景与已确认事项
- [docs/接口文档.md](docs/接口文档.md) — 全部 REST / agent 工具接口
- [docs/对接契约.md](docs/对接契约.md) — 与 harness 的职责划分与差异处理

想理解算法怎么工作，从 **算法详解** 读起；想调用接口，看 **接口文档**。

## 核心能力

| 类别 | 能力 |
|---|---|
| 存储 | networkx 内存多重图 + JSON 落盘；契约图以 harness 为单一真相源 |
| 帮助 | `kg_help` 明确辨析易混淆功能（list vs retrieve、mastery vs quality、四种 mode） |
| 罗列筛选 | 章节列表 / 章内知识点 / 按掌握度·复习价值·生僻度·到期状态筛选 |
| 节点标注 | 掌握程度 / 复习价值 / 生僻程度 / 已复习次数 + SM-2 复习调度 |
| 算法检索 | 语义距离延伸 → 就绪度排序 → 先修闭包 → 拓扑成链 → 每环教学建议 |

## 算法特色

**距离不是步数**：单跳代价 `(ε + (-ln w)/κ_rel) × terrain(m) × ρ^[逆向] × hub_pen`，
一条强边显著近于三条弱边；关系类型折算传导系数，`contrast_value` 传不远以防语义漂移。

**就绪度 × 收益双因子**：`priority = readiness^1.5 × gain`，体现"前导掌握优先、后继未掌握优先"。
单一 gap 打分会让先修未学的深层后继误排到前面——这是本算法与普通图检索的关键区别。

**先修 AND-闭包**：Dijkstra 是 OR 语义会绕过未掌握先修，故独立递归补齐硬先修（穿透已掌握节点），保证链的可学性。

**K-最短路多讲法**：保留显著不同的备选路线（"先修链讲法" vs "类比+应用讲法"），而非取 min 丢弃。

**枢纽罚密度自适应**：加权聚类系数 + 度数分位 + 饱和封顶，紧密知识簇豁免、真枢纽抑制，跨稠密度尺度一致。

## 测试

```powershell
uv run pytest -q
```

以**随机生成样本**为主（书籍/图/标注），覆盖空图/单节点/环状先修/非法档位/全已掌握等边界；
另含少量**确定性对抗样本**（长链、大环、易碰撞文件名、低分兜底），用于锁定随机采样难以命中的回归点。

## 已知限制

- WS 通道注册的工具**不参与子代理**（harness 侧 `allowed_for_subagents=False`）。子代理需要图信息时由主 agent 查好写进 task 描述。
- 本程序不实现鉴权（demo 范围，与 harness 一致）。