/**
 * kviz-player.js — minimal transparent-clip player for hosts that cannot (or do
 * not want to) rely on WebM alpha.
 *
 * Usage:
 *   <div id="stage"></div>
 *   <script src="/web/kviz-player.js"></script>
 *   <script>mountKvizPlayer("#stage", "/.kviz/sessions/demo/clips/0001");</script>
 *
 * Behavior: prefers clip.webm (native alpha), falls back to frames/timeline.json
 * drawn on a <canvas>, so it works in any Chromium/WebKit/Gecko host.
 */
(function (global) {
  "use strict";

  function el(tag, attrs) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => node.setAttribute(k, v));
    return node;
  }

  async function loadJson(url) {
    const response = await fetch(url);
    if (!response.ok) throw new Error(`kviz: cannot load ${url} (${response.status})`);
    return response.json();
  }

  async function mountCanvas(container, clipDir, manifest) {
    const timeline = await loadJson(`${clipDir}/frames/timeline.json`);
    const canvas = el("canvas", {
      width: timeline.width,
      height: timeline.height,
      class: "kviz-canvas",
    });
    canvas.style.width = "100%";
    canvas.style.height = "auto";
    container.appendChild(canvas);
    const ctx = canvas.getContext("2d");

    const images = await Promise.all(
      timeline.frames.map(
        (name) =>
          new Promise((resolve, reject) => {
            const image = new Image();
            image.onload = () => resolve(image);
            image.onerror = () => reject(new Error(`kviz: frame failed ${name}`));
            image.src = `${clipDir}/frames/${name}`;
          })
      )
    );

    let index = 0;
    let last = performance.now();
    const frameMs = 1000 / timeline.fps;
    const loop = timeline.loop !== false;

    function draw() {
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(images[index], 0, 0);
    }

    function tick(now) {
      const elapsed = now - last;
      if (elapsed >= frameMs) {
        const advance = Math.floor(elapsed / frameMs);
        index += advance;
        last += advance * frameMs;
        if (index >= images.length) {
          if (!loop) {
            index = images.length - 1;
            draw();
            return;
          }
          index %= images.length;
        }
        draw();
      }
      requestAnimationFrame(tick);
    }

    draw();
    requestAnimationFrame(tick);
    return { mode: "png", timeline };
  }

  function mountVideo(container, clipDir, manifest) {
    const video = el("video", {
      src: `${clipDir}/clip.webm`,
      autoplay: "",
      muted: "",
      loop: "",
      playsinline: "",
      width: manifest.pixel.width,
    });
    video.style.width = "100%";
    video.style.height = "auto";
    container.appendChild(video);
    return { mode: "webm", video };
  }

  async function mountKvizPlayer(target, clipDir, options) {
    const container = typeof target === "string" ? document.querySelector(target) : target;
    if (!container) throw new Error(`kviz: container ${target} not found`);
    container.innerHTML = "";
    const manifest = await loadJson(`${clipDir}/clip.json`);
    const preferred = (options && options.format) || (manifest.formats.webm ? "webm" : "png");
    const result =
      preferred === "webm" && manifest.formats.webm
        ? mountVideo(container, clipDir, manifest)
        : await mountCanvas(container, clipDir, manifest);
    container.dataset.kvizMode = result.mode;
    return result;
  }

  global.mountKvizPlayer = mountKvizPlayer;
})(window);
