# 部署示例

三条链路：本机 `gateway`（127.0.0.1:8090）→ 本机 `frpc` → 公网 VPS `frps`（127.0.0.1:18080）→ VPS `Caddy`（443，自动证书）。

```
ops/deploy/
├── nsfz-gateway.service   # 本机 systemd 单元
├── frpc.toml              # 本机 frp 客户端
├── frps.toml              # VPS frp 服务端
└── Caddyfile              # VPS 反向代理（自动 HTTPS）
```

## 本机（Linux）

```bash
# 1. 系统依赖
sudo apt-get update
sudo apt-get install -y python3-venv python3-pip nodejs npm ffmpeg

# 2. 三个 venv（仓库内）
cd /opt/nsfz
for d in fz-ctx-manager-repository manim-modification-repository knoledge-relevancy-graph; do
  ( cd "$d" && python3 -m venv .venv && ./.venv/bin/python -m pip install -U pip && ./.venv/bin/python -m pip install -e . )
done

# 3. 前端构建（只需一次；改前端后重跑）
cd board && npm ci && npm run build && cd ..

# 4. 配置
cp fz-ctx-manager-repository/.env.example fz-ctx-manager-repository/.env
$EDITOR fz-ctx-manager-repository/.env    # 填 FZ_DEFAULT_* 与 GRAPH_RETRIEVAL_URL
# 首次运行会从 .env 播种模型表；之后改 .env 需删 data/models.json 再重启

# 5. 起网关（前台试跑，确认无误后交给 systemd）
node ops/gateway.mjs
```

systemd：

```bash
sudo cp ops/deploy/nsfz-gateway.service /etc/systemd/system/
sudo sed -i 's#/opt/nsfz#/opt/nsfz#' /etc/systemd/system/nsfz-gateway.service   # 按实际路径改
sudo systemctl daemon-reload && sudo systemctl enable --now nsfz-gateway
journalctl -u nsfz-gateway -f
```

> `ProtectHome=false` 是为了让 venv 能读到 `$HOME/.cache/manim` 与 TeX；
> 如果你的仓库不在 `/opt/nsfz`，记得同步改 `WorkingDirectory`、`ExecStart`、`ReadWritePaths`。

## VPS

```bash
# frps
sudo cp ops/deploy/frps.toml /etc/frp/frps.toml   # 改 token
sudo systemctl enable --now frps

# Caddy
sudo cp ops/deploy/Caddyfile /etc/caddy/Caddyfile   # 改域名
sudo systemctl reload caddy
```

防火墙：放行 **80/443**（Caddy 签证书）与 **7000**（frpc）；**不要**放行 18080。

## 检查

```bash
ss -ltnp | grep -E '8090|8301|8860'      # 网关与实例都在 127.0.0.1
curl -I https://<你的域名>                 # 200 + 证书链正常
curl -s http://127.0.0.1:8090/api/mcp -o /dev/null -w '%{http_code}\n'   # 403
```

## 容量

- 每实例约 240MB 常驻；一次 manim 渲染额外 0.6–1.5GB。
- **2GB 机器只跑 Caddy + frps**，实例必须留在大内存机器上；否则 `maxConcurrent` 设 1 并配 swap。
