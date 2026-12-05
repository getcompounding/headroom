#!/usr/bin/env node
// Regenerate the documentation imagery from demo data (never real usage):
//
//   node scripts/readme-media.mjs
//
// writes docs/screenshots/dashboard.png (the README's screenshot: desktop, dark) and
// docs/screenshots/demo.gif (Left/Used toggle, theme switch, a refresh; shown in
// docs/how-it-works.md). Needs Node 22+ (built-in WebSocket), google-chrome (or $CHROME),
// ffmpeg and `uv`, run from a checkout after `uv sync --locked`.
//
// It writes the healthy "snapshot" demo state (scripts/demo-state.py --scenario snapshot)
// into a temporary directory, serves it with headroom-web on a free 127.0.0.1 port, drives
// headless Chrome over the DevTools protocol, and stops both processes when done. /api/refresh is mocked inside the browser
// (it waits, then returns /api/usage with a fresh fetchedAt), so no collector
// runs.

import { spawn, execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const OUT = join(ROOT, "docs", "screenshots");
const CHROME = process.env.CHROME || "google-chrome";
const GIF_WIDTH = 720;
const REFRESH_DELAY_MS = 2600;

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const children = [];

function freePort() {
  return new Promise((res, rej) => {
    const srv = createServer();
    srv.once("error", rej);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => res(port));
    });
  });
}

function start(cmd, args, env) {
  // Own process group, so stop() reaches the grandchildren (uv's python, Chrome's helpers).
  const child = spawn(cmd, args, { cwd: ROOT, env, detached: true, stdio: "ignore" });
  children.push(child);
  return child;
}

function stop(child) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  try {
    process.kill(-child.pid, "SIGTERM");
  } catch {
    // already gone
  }
}

async function waitFor(check, what, timeoutMs = 20000) {
  const until = Date.now() + timeoutMs;
  while (Date.now() < until) {
    const value = await check().catch(() => null);
    if (value) return value;
    await sleep(150);
  }
  throw new Error("timed out waiting for " + what);
}

class Cdp {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.id = 0;
    this.pending = new Map();
    this.ws.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      const p = msg.id && this.pending.get(msg.id);
      if (!p) return;
      this.pending.delete(msg.id);
      msg.error ? p.rej(new Error(JSON.stringify(msg.error))) : p.res(msg.result);
    };
  }
  open() {
    return new Promise((res, rej) => {
      this.ws.onopen = res;
      this.ws.onerror = rej;
    });
  }
  send(method, params = {}, sessionId) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params, sessionId }));
    return new Promise((res, rej) => this.pending.set(id, { res, rej }));
  }
}

// Injected before the page's own script: mock /api/refresh and draw a click marker.
const PAGE_SETUP = `
(() => {
  const realFetch = window.fetch.bind(window);
  window.fetch = (input, init) => {
    const url = typeof input === "string" ? input : input.url;
    if (url.endsWith("/api/refresh")) {
      // Same snapshot, freshly fetched, so the cards keep their state.
      return new Promise((r) => setTimeout(r, ${REFRESH_DELAY_MS}))
        .then(() => realFetch("/api/usage", { cache: "no-store" }))
        .then((r) => r.json())
        .then((body) => {
          const now = new Date().toISOString();
          body.providers.forEach((p) => { p.fetchedAt = now; p.attemptedAt = now; });
          return new Response(JSON.stringify(body), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        });
    }
    return realFetch(input, init);
  };
  window.__mark = (x, y) => {
    const d = document.createElement("div");
    d.style.cssText = "position:fixed;left:" + (x - 18) + "px;top:" + (y - 18) +
      "px;width:36px;height:36px;border-radius:50%;pointer-events:none;z-index:9999;" +
      "border:3px solid #4C8DF6;background:rgba(76,141,246,.25);transition:opacity .5s";
    document.body.appendChild(d);
    setTimeout(() => { d.style.opacity = "0"; }, 350);
    setTimeout(() => d.remove(), 900);
  };
})();
`;

async function newPage(cdp, width, height, scale = 1) {
  const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" });
  const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
  const s = (method, params) => cdp.send(method, params, sessionId);
  await s("Page.enable");
  await s("Emulation.setDeviceMetricsOverride", {
    width,
    height,
    deviceScaleFactor: scale,
    mobile: width < 600,
  });
  await s("Emulation.setEmulatedMedia", {
    features: [{ name: "prefers-color-scheme", value: "dark" }],
  });
  await s("Emulation.setLocaleOverride", { locale: "en-US" });
  await s("Page.addScriptToEvaluateOnNewDocument", { source: PAGE_SETUP });
  return { s, targetId };
}

async function load(page, url) {
  await page.s("Page.navigate", { url });
  await waitFor(async () => {
    const r = await page.s("Runtime.evaluate", {
      expression: "document.fonts.status === 'loaded' && /Updated/.test(document.getElementById('subtitle').textContent)",
      returnByValue: true,
    });
    return r.result.value;
  }, "the page to load");
  await sleep(400);
}

async function screenshot(page, file) {
  const { data } = await page.s("Page.captureScreenshot", { format: "png" });
  writeFileSync(file, Buffer.from(data, "base64"));
}

async function click(page, selector) {
  const r = await page.s("Runtime.evaluate", {
    expression: `(() => { const b = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
      return [b.x + b.width / 2, b.y + b.height / 2]; })()`,
    returnByValue: true,
  });
  const [x, y] = r.result.value;
  await page.s("Runtime.evaluate", { expression: `__mark(${x}, ${y})` });
  for (const type of ["mousePressed", "mouseReleased"]) {
    await page.s("Input.dispatchMouseEvent", { type, x, y, button: "left", clickCount: 1 });
  }
}

async function record(page, dir, steps) {
  // Capture frames as fast as Chrome allows while the steps run; keep real timestamps.
  const frames = [];
  let recording = true;
  const loop = (async () => {
    while (recording) {
      const { data } = await page.s("Page.captureScreenshot", { format: "png" });
      const file = join(dir, `frame-${String(frames.length).padStart(4, "0")}.png`);
      writeFileSync(file, Buffer.from(data, "base64"));
      frames.push({ file, t: Date.now() });
    }
  })();
  for (const [action, holdMs] of steps) {
    if (action) await action();
    await sleep(holdMs);
  }
  recording = false;
  await loop;
  const lines = [];
  frames.forEach((f, i) => {
    const next = frames[i + 1] ? frames[i + 1].t : f.t + 100;
    lines.push(`file '${f.file}'`, `duration ${((next - f.t) / 1000).toFixed(3)}`);
  });
  lines.push(`file '${frames.at(-1).file}'`);
  const list = join(dir, "frames.txt");
  writeFileSync(list, lines.join("\n") + "\n");
  return list;
}

async function main() {
  const work = mkdtempSync(join(tmpdir(), "headroom-media-"));
  try {
    const state = join(work, "state");
    execFileSync("uv", ["run", "--locked", "python", "scripts/demo-state.py", "--scenario", "snapshot", state], {
      cwd: ROOT,
      stdio: "inherit",
    });

    const port = await freePort();
    const base = `http://127.0.0.1:${port}/`;
    start("uv", ["run", "--locked", "headroom-web"], {
      ...process.env,
      HEADROOM_STATE_DIR: state,
      HEADROOM_PORT: String(port),
      HEADROOM_COLLECT: "off", // demo data only: no built-in collection
    });
    await waitFor(() => fetch(base + "api/usage").then((r) => r.ok), "headroom-web");

    const profile = join(work, "chrome");
    start(CHROME, [
      "--headless=new",
      "--remote-debugging-port=0",
      `--user-data-dir=${profile}`,
      "--no-first-run",
      "--no-default-browser-check",
      "--hide-scrollbars",
      "--lang=en-US",
      "about:blank",
    ], { ...process.env, LANG: "en_US.UTF-8" });
    const portFile = join(profile, "DevToolsActivePort");
    const [devPort, wsPath] = await waitFor(async () => {
      if (!existsSync(portFile)) return null;
      const lines = readFileSync(portFile, "utf8").trim().split("\n");
      return lines.length === 2 ? lines : null;
    }, "Chrome");
    const cdp = new Cdp(`ws://127.0.0.1:${devPort}${wsPath}`);
    await cdp.open();

    // README screenshot: desktop, dark.
    const desktop = await newPage(cdp, 1280, 840);
    await load(desktop, base);
    await screenshot(desktop, join(OUT, "dashboard.png"));

    // GIF: Left/Used, theme, refresh.
    const gif = await newPage(cdp, 820, 840);
    await load(gif, base);
    const frames = join(work, "frames");
    execFileSync("mkdir", ["-p", frames]);
    const list = await record(gif, frames, [
      [null, 1300],
      [() => click(gif, "#mode-used"), 1700],
      [() => click(gif, "#mode-left"), 1100],
      [() => click(gif, "#theme-toggle"), 1600],
      [() => click(gif, "#refresh"), REFRESH_DELAY_MS + 1400],
      [() => click(gif, "#theme-toggle"), 900],
    ]);
    execFileSync("ffmpeg", [
      "-y", "-loglevel", "error",
      "-f", "concat", "-safe", "0", "-i", list,
      "-vf",
      `fps=12,scale=${GIF_WIDTH}:-1:flags=lanczos,split[a][b];` +
        "[a]palettegen=max_colors=128:stats_mode=diff[p];" +
        "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle",
      "-loop", "0",
      join(OUT, "demo.gif"),
    ]);

    await cdp.send("Browser.close").catch(() => {});
    console.log("wrote docs/screenshots/dashboard.png and docs/screenshots/demo.gif");
  } finally {
    children.forEach(stop);
    await sleep(300);
    rmSync(work, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  children.forEach(stop);
  process.exit(1);
});
