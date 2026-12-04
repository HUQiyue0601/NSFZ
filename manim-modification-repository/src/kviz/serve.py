"""A tiny static gallery server so humans (and whiteboard prototypes) can watch clips.

Serves the sessions directory plus a JSON API:

    GET /               -> gallery HTML
    GET /api/sessions   -> [{name, clips, ...}]
    GET /api/session/<n>-> session summary
    GET /<session>/clips/0001/clip.webm  (static)

Run with ``kviz serve --port 8765`` and open http://127.0.0.1:8765/.
"""

from __future__ import annotations

import json
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from .session import Session, list_sessions_in, sessions_dir

GALLERY_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>kviz · 片段画廊</title>
<style>
  :root { color-scheme: light; }
  body { margin: 0; font: 14px/1.5 -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
         background: #f5f6f8; color: #1f2937; }
  header { padding: 18px 24px; background: #fff; border-bottom: 1px solid #e5e7eb;
           display: flex; gap: 16px; align-items: baseline; flex-wrap: wrap; }
  h1 { font-size: 18px; margin: 0; }
  .hint { color: #6b7280; }
  main { padding: 24px; display: grid; gap: 24px; }
  .session { background: #fff; border: 1px solid #e5e7eb; border-radius: 10px; overflow: hidden; }
  .session h2 { font-size: 15px; margin: 0; padding: 12px 16px; border-bottom: 1px solid #eef0f3; }
  .clips { display: flex; gap: 16px; padding: 16px; overflow-x: auto; }
  .clip { flex: 0 0 auto; width: 320px; }
  .clip .meta { color: #6b7280; font-size: 12px; margin-top: 4px; }
  .clip video { width: 320px; height: auto; border-radius: 6px; display: block;
                background: repeating-conic-gradient(#e9edf2 0% 25%, #fff 0% 50%) 50% / 16px 16px; }
  .clip video.dark { background: repeating-conic-gradient(#1f2937 0% 25%, #111827 0% 50%) 50% / 16px 16px; }
  .controls { display: flex; gap: 10px; align-items: center; }
  button { border: 1px solid #d1d5db; background: #fff; border-radius: 6px; padding: 4px 10px; cursor: pointer; }
</style>
</head>
<body>
<header>
  <h1>kviz · 片段画廊</h1>
  <span class="hint">透明视频请用 Chromium/Electron 查看；棋盘格表示透明区域</span>
  <span class="controls"><label><input type="checkbox" id="dark" /> 深色棋盘</label>
  <button id="reload">刷新</button></span>
</header>
<main id="app"></main>
<script>
const app = document.getElementById('app');
const dark = document.getElementById('dark');
dark.addEventListener('change', () => {
  document.querySelectorAll('video').forEach(v => v.classList.toggle('dark', dark.checked));
});
document.getElementById('reload').addEventListener('click', load);

async function load() {
  app.innerHTML = '<p>加载中…</p>';
  const sessions = await fetch('/api/sessions').then(r => r.json());
  if (!sessions.length) { app.innerHTML = '<p>还没有会话。先运行 <code>kviz init demo</code>。</p>'; return; }
  app.innerHTML = '';
  for (const s of sessions) {
    const info = await fetch(`/api/session/${encodeURIComponent(s.name)}`).then(r => r.json());
    const box = document.createElement('section');
    box.className = 'session';
    box.innerHTML = `<h2>${s.name} · ${info.canvas.width}×${info.canvas.height} @ ${info.canvas.fps}fps ·
      ${info.clip_count} clips · ${info.total_duration.toFixed(2)}s · chain ${info.chain_ok ? 'OK' : 'BROKEN'}</h2>`;
    const row = document.createElement('div');
    row.className = 'clips';
    for (const clip of info.clips) {
      const card = document.createElement('div');
      card.className = 'clip';
      const base = `/${encodeURIComponent(s.name)}/clips/${clip.id}`;
      const hasWebm = clip.formats.includes('webm');
      card.innerHTML = hasWebm
        ? `<video src="${base}/clip.webm" poster="${base}/poster.png" autoplay muted loop playsinline></video>`
        : `<img src="${base}/poster.png" style="width:320px" />`;
      const meta = document.createElement('div');
      meta.className = 'meta';
      meta.textContent = `${clip.id} · ${clip.duration.toFixed(2)}s · ${clip.formats.join(', ')} · chain ${clip.chain.status}`;
      card.appendChild(meta);
      row.appendChild(card);
    }
    box.appendChild(row);
    app.appendChild(box);
  }
}
load();
</script>
</body>
</html>
"""


class Handler(SimpleHTTPRequestHandler):
    server_version = "kviz-gallery"

    def __init__(self, *args, root: Path, **kwargs):
        super().__init__(*args, directory=str(root), **kwargs)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        path = urlparse(self.path).path
        if path == "/":
            self._send_html(GALLERY_HTML)
            return
        if path == "/api/sessions":
            # ``self.directory`` is the served sessions directory (set by
            # SimpleHTTPRequestHandler from the ``--root`` argument), so the API
            # must read from it rather than from KVIZ_HOME.
            self._send_json(list_sessions_in(self.directory))
            return
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path.startswith("/api/session/"):
            name = path[len("/api/session/"):].strip("/")
            try:
                self._send_json(Session.open_in(self.directory, name).summary())
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=404)
            return
        super().do_GET()

    def _send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:  # keep the console quiet
        return


def serve(port: int = 8765, host: str = "127.0.0.1", root: str | Path | None = None):
    base = Path(root) if root else sessions_dir()
    base.mkdir(parents=True, exist_ok=True)

    def handler(*args, **kwargs):
        return Handler(*args, root=base, **kwargs)

    httpd = ThreadingHTTPServer((host, port), handler)
    url = f"http://{host}:{port}/"
    print(f"kviz gallery: {url}  (serving {base})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def serve_background(port: int = 8765, host: str = "127.0.0.1",
                     root: str | Path | None = None) -> threading.Thread:
    thread = threading.Thread(target=serve, args=(port, host, root), daemon=True)
    thread.start()
    return thread
