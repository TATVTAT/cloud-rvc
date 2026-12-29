"use strict";
const $ = (id) => document.getElementById(id);
const windows = Boolean(window.__TAURI__);
document.body.className = windows ? "windows" : "android";
for (const part of document.querySelectorAll("[data-only]")) {
  if ((part.dataset.only === "windows") !== windows) part.remove();
}
const bottom = document.querySelector("body > footer");
if (!windows) {
  const quit = document.createElement("button");
  Object.assign(quit, { id: "quit", type: "button", textContent: "退出", hidden: true });
  bottom.append(quit, $("toggle"));
}

const dark = matchMedia("(prefers-color-scheme: dark)");
const paint = () => document.documentElement.classList.toggle("dark", dark.matches);
dark.addEventListener("change", () => { paint(); recolour(); });
paint();

// ---- 与后台程序通信 ----

const MODULE = "/data/adb/modules/cloud_rvc";
let calls = 0;
/** 手机：通过 root 管理器执行命令，`read` 逐行接收输出。 */
const shell = (command, read) => new Promise((resolve, reject) => {
  if (!window.ksu) return reject("请在 root 管理器中打开");
  const name = `cloud_rvc_${calls++}`, out = [], err = [];
  const end = (code, stdout, stderr) => {
    delete window[name];
    if (code === 0) resolve(stdout); else reject(stderr || stdout || `错误 ${code}`);
  };
  if (!window.ksu.spawn) { // 旧版管理器
    window[name] = end;
    return window.ksu.exec(command, "{}", name);
  }
  // exec 会卡住页面直到命令结束，因此用 spawn
  window[name] = {
    stdout: { emit: (_, line) => (read ? read(line) : out.push(line)) },
    stderr: { emit: (_, line) => err.push(line) },
    emit: (event, code) => { if (event === "exit") end(code, out.join("\n"), err.join("\n")); },
  };
  window.ksu.spawn(command, "[]", "{}", name);
});
/** 失败时抛出字符串，或 { message, relogin, password }。 */
async function invoke(cmd, more = {}) {
  if (windows) return window.__TAURI__.core.invoke(cmd, more);
  // 用 base64 传递，避免内容被当作命令执行
  const bytes = new TextEncoder().encode(JSON.stringify({ cmd, ...more }));
  const answer = JSON.parse(await shell(`${MODULE}/bin/cloud-rvcd ctl ${btoa(String.fromCharCode(...bytes))}`));
  if (answer && answer.error) throw answer.error;
  return answer;
}
const words = (error) => error?.message ?? String(error);

let config, saving = 0;
function save(delay = 0) {
  clearTimeout(saving);
  saving = setTimeout(act(() => invoke("set_config", { config })), delay);
}
async function saveNow() {
  clearTimeout(saving);
  await invoke("set_config", { config });
}

// 名称和范围与 RVC 的 realtime_gui.py 一致。scale：显示值到保存值的倍数
const SLIDERS = [
  ["general", "threshold", "响应阈值", -60, 0, 1, 0, 1],
  ["general", "pitch", "音调设置", -16, 16, 1, 0, 1],
  ["general", "formant", "性别因子/声线粗细", -2, 2, 0.05, 2, 1],
  ["general", "index_rate", "Index Rate", 0, 1, 0.01, 2, 1],
  ["general", "rms_mix", "响度因子", 0, 1, 0.01, 2, 1],
  ["performance", "block_ms", "采样长度", 0.1, 1, 0.02, 2, 1000],
  ["performance", "crossfade_ms", "淡入淡出长度", 0.02, 0.15, 0.01, 2, 1000],
  ["performance", "extra_ms", "额外推理时长", 0.5, 5, 0.1, 1, 1000],
];
// server：最近的服务端信息。online：null 表示尚未查询
let page = "", server = null, online = null, now = {}, busy = false, running = false, managing = false;

const calm = matchMedia("(prefers-reduced-motion: reduce)");
/** 播放一次动画，再次调用时替换上一次。 */
function play(element, frames, duration = 200) {
  if (calm.matches) return Promise.resolve();
  for (const old of element.getAnimations()) if (old.id === "play") old.cancel();
  const { finished } = element.animate(frames, { duration, easing: "cubic-bezier(.2, 0, 0, 1)", id: "play" });
  // 页面不可见时动画不会结束
  return Promise.race([finished.catch(() => {}), new Promise((done) => setTimeout(done, duration + 50))]);
}
const fadeIn = (element, x = 0, y = 0, duration = 200) => play(element, [
  { opacity: 0, transform: `translate(${x}px, ${y}px)` },
  { opacity: 1, transform: "none" },
], duration);

const make = (tag, text = "", more = {}) => Object.assign(document.createElement(tag), { textContent: text }, more);
const put = (element, text) => { if (element.textContent !== text) element.textContent = text; };
const drawn = {};
const changed = (place, value) => {
  const text = JSON.stringify(value), is = drawn[place] !== text;
  drawn[place] = text;
  return is;
};
const icon = (name) => {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", `#i-${name}`);
  svg.append(use);
  return svg;
};
let noticeTimer;
const toast = (message) => {
  $("notice").textContent = message;
  $("notice").classList.add("open");
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(hush, 3000);
};
const hush = () => $("notice").classList.remove("open");
const act = (fn) => async (...a) => { try { await fn(...a); } catch (error) { if (!askLogin(error)) toast(words(error)); } };

function show(name) {
  const order = ["connect", "main", "settings"], step = Math.sign(order.indexOf(name) - order.indexOf(page));
  page = name;
  for (const p of ["connect", "main", "settings"]) $(`page-${p}`).hidden = p !== name;
  $("back").hidden = name !== "settings";
  $("open-settings").hidden = name !== "main";
  $("toggle").hidden = name === "connect";
  $("trace").hidden = $("numbers").hidden = name === "connect";
  hush();
  render();
  if (name === "main") placePill(false);
  recolour();
  return step && fadeIn($(`page-${name}`), step * 12);
}

// ---- 控件 ----

function select(id, list, value, change) {
  if (!list.some(([v]) => v === value)) list = [...list, [value, `${value}（不可用）`]];
  const root = make("div", "", { className: "select" }), button = make("button", "", { type: "button", id: `${id}-button` });
  const popover = make("div"), listbox = make("div", "", { id: `${id}-list` });
  button.append(make("span", list.find(([v]) => v === value)[1]), icon("down"));
  button.setAttribute("aria-haspopup", "listbox");
  button.setAttribute("aria-expanded", "false");
  button.setAttribute("aria-controls", listbox.id);
  button.setAttribute("aria-labelledby", `${id}-label ${button.id}`);
  popover.dataset.popover = "";
  if (id === "output") popover.dataset.side = "top"; // 位于窗口底部，向上展开
  popover.setAttribute("aria-hidden", "true");
  listbox.setAttribute("role", "listbox");
  // Basecoat 把空值当作未选择，因此加上前缀
  listbox.append(...list.map(([v, text]) => {
    const option = make("div", text);
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", v === value);
    option.dataset.value = `=${v}`;
    return option;
  }));
  popover.append(listbox);
  root.append(button, popover, make("input", "", { type: "hidden", value: `=${value}` }));
  root.addEventListener("change", (event) => event.detail && change(root.value.slice(1)));
  $(id).replaceChildren(root);
}
function buildSliders() { for (const [group, name, title, min, max, step, digits, scale] of SLIDERS) {
  const value = config.settings.params[name] / scale;
  const row = make("div", "", { className: "slider" }), label = make("span", title);
  const slider = make("input", "", { type: "range", min, max, step, value });
  const number = make("input", "", { type: "number", min, max, step, value: value.toFixed(digits) });
  for (const input of [slider, number]) input.setAttribute("aria-label", title);
  const origin = min < 0 && max > 0 ? 0 : min;
  const fill = () => { // 滑块宽 12px
    const at = (v) => { const part = (v - min) / (max - min); return `calc(${part * 100}% + ${6 - part * 12}px)`; };
    slider.style.setProperty("--from", origin === min ? "0px" : at(Math.min(slider.value, origin)));
    slider.style.setProperty("--to", at(Math.max(slider.value, origin)));
  };
  fill();
  const use = () => {
    number.value = Number(slider.value).toFixed(digits);
    fill();
    config.settings.params[name] = scale === 1 ? Number(number.value) : Math.round(number.value * scale);
  };
  // 性能设置会重新加载模型，松开滑块后才保存
  slider.oninput = () => { use(); if (group === "general") save(120); };
  slider.onchange = () => { use(); save(); };
  number.onchange = () => {
    if (number.value !== "") slider.value = number.value; // 由浏览器限制范围和步进
    use();
    save();
  };
  row.append(label, number, slider);
  $(group).append(row);
} }

// ---- 状态 ----

function say(kind, text, detail = "") {
  if ($("band").dataset.state !== kind) { $("band").dataset.state = kind; recolour(); }
  if ($("state").textContent === text && $("detail").textContent === detail) return;
  const moved = $("state").textContent !== text;
  $("state").textContent = text;
  $("detail").textContent = detail;
  if (moved) fadeIn($("status"), 0, 6);
}
const ms = (value) => (value === null || value === undefined ? "–" : `${Math.round(value)} ms`);
function render() {
  const s = now.snapshot, live = running && s?.connected && s.engine === "ready";
  put($("s-delay"), live ? ms(s.delay_ms === null ? null : s.delay_ms + 20) : "–");
  put($("s-rtt"), live ? ms(s.rtt_ms) : "–");
  put($("s-infer"), live ? ms(s.infer_ms) : "–");
  put($("s-gaps"), live ? `${s.underruns} 次` : "–");
  const label = $("toggle").querySelector("span"), name = running ? "停止音频转换" : "开始音频转换";
  if (label.textContent !== name) {
    label.textContent = name;
    $("toggle-icon").setAttribute("href", running ? "#i-stop" : "#i-play");
    $("toggle").classList.toggle("on", running);
    fadeIn(label, 0, 4, 160);
  }
  if ($("quit")) $("quit").hidden = !now.holding;
  bottom.hidden = windows || (page === "connect" && !now.holding);
  $("busy-hint").hidden = !(running && managing);
  $("upload").disabled = running || uploading || !online;
  if (managing) for (const b of document.querySelectorAll("#files button")) b.disabled = running || uploading || !online;
  if (busy) return;
  const muted = windows ? "" : "麦克风：静音", open = windows ? "" : "麦克风：原声";
  if (now.silent) return say("bad", "后台程序没有响应", now.silent);
  if (page === "connect") return now.holding ? say("wait", "已停止", muted) : say("", "未连接", open);
  if (now.audio_error) return say("bad", windows ? "音频设备异常" : "麦克风异常", now.audio_error);
  if (running && s) {
    if (!s.connected) {
      const first = s.message === "正在连接";
      return say("wait", first ? "连接中" : "重连中", first ? "已静音" : `已静音，${s.message}`);
    }
    if (s.engine === "failed") return say("bad", "变声异常，已静音", s.engine_error);
    if (s.engine === "idle") return say("wait", "请选择 .pth文件", "已静音");
    if (s.engine !== "ready") return say("wait", "加载模型", "已静音");
    return say("good", "正在变声", s.notice || s.model.replace(/\.pth$/, ""));
  }
  if (s?.fatal) return say("bad", now.holding ? "已停止，已静音" : "已停止", s.fatal);
  if (online === false) return say("wait", "服务器离线", now.holding ? `重试中，${muted}` : "重试中");
  if (server?.gpu === "") return say("bad", "显卡不可用", "未检测到 NVIDIA 显卡");
  if (now.holding) return say("wait", "已停止", muted);
  say("", "未开始", open);
}

const pause = (time) => new Promise((done) => setTimeout(done, time));
const next = () => new Promise((done) => { told.push(done); });
const told = [];
function hear(status) {
  now = status;
  running = Boolean(now.converting);
  if (now.levels) heard(now.levels);
  if (now.snapshot?.relogin && page !== "connect") askLogin({ relogin: true, message: now.snapshot.fatal });
  if (!busy || now.silent) render();
  for (const done of told.splice(0)) done();
}
// Windows 和旧版管理器需要轮询，其余由后台程序推送
const telling = !windows && Boolean(window.ksu?.spawn), POLL = windows ? 100 : telling ? 250 : 500;
async function poll() {
  for (;;) {
    const began = performance.now();
    try {
      if (document.hidden) await new Promise((done) => document.addEventListener("visibilitychange", done, { once: true }));
      else if (!telling) hear(await invoke("status"));
      else await shell(`${MODULE}/bin/cloud-rvcd watch`, (line) => { // 一分钟后结束，再重新发起
        const { status, server: answer } = JSON.parse(line);
        if (status) hear(status); else if (page !== "connect" && !uploading) act(async () => took(answer))();
      });
    } catch (error) { hear({ silent: words(error) }); }
    await pause(telling && performance.now() - began > 1000 ? 0 : POLL);
  }
}

// ---- 声音轨迹：上方为输入，下方为输出 ----

const canvas = document.querySelector("canvas"), levels = [], EVERY = 50, STEP = 4;
// quiet：静音的采样数。ink：文字颜色，变色期间为空
let sampled = 0, quiet = Infinity, filling = true, frame = 0, ink = "", inkUntil = 0;
// 成批到达，逐个显示
const waiting = [], BATCH = POLL / EVERY + (windows ? 1 : 4);
const height = (peak) => (peak < 33 ? 0 : Math.max(0, 1 + Math.log10(peak / 32768) / 3)); // -60 至 0 dB
function heard(batch) {
  waiting.push(...batch.map((pair) => pair.map(height)));
  if (waiting.length > BATCH * 3) waiting.splice(0, waiting.length - BATCH);
}
setInterval(() => {
  if (!running) {
    waiting.length = 0;
    if (quiet > 600) return;
  } else {
    if (!waiting.length) filling = true;
    if (waiting.length >= BATCH) filling = false;
    if (filling) return;
  }
  const pair = waiting.shift() ?? [0, 0];
  levels.push(pair);
  if (levels.length > 600) levels.shift();
  sampled = performance.now();
  quiet = pair[0] || pair[1] ? 0 : quiet + 1;
  if (!quiet) draw();
}, EVERY);
function draw() { frame ||= requestAnimationFrame(drawTrace); }
function recolour() { ink = ""; inkUntil = performance.now() + 600; draw(); }
function drawTrace() {
  frame = 0;
  // 两个采样之间平滑移动
  const glide = calm.matches ? 0 : Math.min(1, (performance.now() - sampled) / EVERY) * STEP;
  const width = canvas.clientWidth, height = canvas.clientHeight, scale = devicePixelRatio || 1;
  if (!width) return;
  if (!ink || quiet * STEP < width + 2 * STEP) draw();
  const colour = ink || getComputedStyle(canvas).color;
  if (performance.now() > inkUntil) ink = colour;
  if (canvas.width !== Math.round(width * scale)) {
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
  }
  const pen = canvas.getContext("2d"), middle = height / 2;
  pen.setTransform(scale, 0, 0, scale, 0, 0);
  pen.clearRect(0, 0, width, height);
  pen.fillStyle = colour;
  const fade = (x) => Math.max(0, Math.min(1, x / (width * 0.18))); // 左侧渐隐
  for (let x = 0; x < width; x += 8) { pen.globalAlpha = 0.3 * fade(x + 4); pen.fillRect(x, middle - 0.5, 8, 1); }
  for (let i = 1; i <= levels.length && width - i * STEP - glide > -STEP; i++) {
    const [heard, sent] = levels[levels.length - i], x = width - (i - 1) * STEP - glide;
    if (!heard && !sent) continue;
    pen.globalAlpha = 0.5 * fade(x);
    pen.fillRect(x, middle - 2 - heard * (middle - 3), 2, heard * (middle - 3));
    pen.globalAlpha = fade(x);
    pen.fillRect(x, middle + 2, 2, sent * (middle - 3));
  }
}

function ask(title, text, yes, fn) {
  $("confirm-title").textContent = title;
  $("confirm-text").textContent = text;
  $("confirm-ok").textContent = yes;
  $("confirm-ok").onclick = () => { $("confirm").close(); act(fn)(); };
  $("confirm").showModal();
}

/** 用于开始、停止等按钮：执行期间不能重复点击。 */
const change = (text, fn) => act(async () => {
  busy = $("toggle").disabled = true;
  $("toggle").setAttribute("aria-busy", true);
  say("wait", text);
  try {
    await fn();
    now = await invoke("status").catch(() => now);
    running = now.converting;
  } finally { busy = $("toggle").disabled = false; $("toggle").removeAttribute("aria-busy"); render(); }
});

// ---- 连接页 ----

/** 登录信息失效时回到连接页，手机上的应用保持静音。 */
function askLogin(error) {
  if (!error?.relogin) return false;
  online = false;
  $("address").value = config?.address ?? "";
  $("connect-cancel").hidden = true;
  mark("address");
  mark("password", error.message);
  if (page !== "connect") show("connect");
  return true;
}
function mark(field, text = "") {
  const help = $(`${field}-help`);
  if (text && help.textContent !== text) fadeIn(help, 0, -4, 160);
  help.textContent = text;
  $(field).closest(".field").classList.toggle("wrong", Boolean(text));
  $(field).setAttribute("aria-invalid", Boolean(text));
}
for (const field of ["address", "password"]) { mark(field); $(field).addEventListener("input", () => mark(field)); }
$("reveal").onclick = () => {
  const open = $("password").type === "password";
  $("password").type = open ? "text" : "password";
  $("reveal").textContent = open ? "隐藏" : "显示";
  $("reveal").setAttribute("aria-pressed", open);
};
$("connect-form").onsubmit = async (event) => {
  event.preventDefault();
  if ($("connect").disabled) return;
  const address = $("address").value.trim(), password = $("password").value.trim();
  mark("address", address ? "" : "请输入地址");
  mark("password", password ? "" : "请输入密码");
  if (!address || !password) return $(address ? "password" : "address").focus();
  $("connect").disabled = true;
  $("connect").setAttribute("aria-busy", true);
  try {
    await invoke("login", { address, password });
    config.address = (await invoke("get_config")).address;
    $("password").value = "";
    server = online = null;
    now = { ...now, converting: false, snapshot: null };
    running = false;
    await refresh();
    show("main");
  } catch (error) {
    const field = error?.password ? "password" : "address";
    mark(field, words(error));
    $(field).focus();
  } finally { $("connect").disabled = false; $("connect").removeAttribute("aria-busy"); }
};
$("connect-cancel").onclick = () => { $("password").value = ""; show("main"); };

// ---- 主页 ----

function indexSelect(names) {
  const items = [["auto", "自动匹配"], ["", "不使用"], ...names.map((i) => [i, i])];
  select("index", items, config.settings.index, (value) => { config.settings.index = value; save(); });
}

/** 当前模型的底色，切换时滑动到新位置。 */
function placePill(slide = true) {
  const list = $("models"), row = list.querySelector("label:has(:checked)");
  list.classList.toggle("slide", slide && list.classList.contains("chosen"));
  list.classList.toggle("chosen", Boolean(row));
  if (!row) return;
  list.style.setProperty("--y", `${row.offsetTop}px`);
  list.style.setProperty("--h", `${row.offsetHeight}px`);
}
addEventListener("resize", () => { placePill(false); draw(); });

// 模型较多时默认只显示当前模型
const LIMIT = windows ? 8 : 4;
let opened = null; // null 表示按数量自动决定
async function fold(slide = true) {
  const list = $("models"), view = $("models-view"), row = list.querySelector("label:has(:checked)");
  const count = list.querySelectorAll("label").length, open = !row || count < 2 || (opened ?? count <= LIMIT);
  $("fold").hidden = managing || !row || count < 2;
  put($("fold").querySelector("span"), open ? "收起" : `全部模型（${count}）`);
  $("fold").setAttribute("aria-expanded", open);
  if (slide && row && open === list.classList.contains("folded")) {
    list.classList.remove("folded");
    placePill(false);
    const [all, one] = [{ height: `${view.scrollHeight}px` }, { height: `${row.offsetHeight}px` }];
    const [whole, moved] = [{ transform: "none" }, { transform: `translateY(${-row.offsetTop}px)` }];
    if (open) { play(view, [one, all]); play(list, [moved, whole]); return; }
    await Promise.all([play(view, [all, one]), play(list, [whole, moved])]);
    if (opened) return;
  }
  list.classList.toggle("folded", !open);
  placePill(false);
}
$("fold").onclick = () => { opened = $("fold").getAttribute("aria-expanded") !== "true"; fold(); };

const refresh = async () => took(await invoke("server_state").catch((error) => ({ error })));
function took(answer) {
  online = !answer.error;
  if (!answer.error) server = answer;
  else if (askLogin(answer.error)) return;
  load();
  if (page) render();
}
const two = "2-digit";
const when = (seconds) => new Date(seconds * 1000)
  .toLocaleString("zh-CN", { month: two, day: two, hour: two, minute: two, second: two, hour12: false })
  .replace("/", "-");
const size = (bytes) => (bytes ? `${Math.max(1, Math.round(bytes / 1e6))} MB` : "");
function load() {
  const chosen = config.settings, all = server?.files ?? (chosen.model ? [{ name: chosen.model }] : []);
  const files = (end) => all.filter((f) => f.name.toLowerCase().endsWith(end));
  const models = files(".pth"), indexes = files(".index").map((f) => f.name);
  if (server) {
    const old = JSON.stringify(chosen);
    if (!models.some((f) => f.name === chosen.model)) {
      [chosen.model, chosen.index] = [server.model, server.model ? server.index : "auto"];
    }
    if (!["", "auto"].includes(chosen.index) && !indexes.includes(chosen.index)) chosen.index = "auto";
    if (JSON.stringify(chosen) !== old) save();
  } else if (!["", "auto"].includes(chosen.index)) indexes.push(chosen.index);
  if (!all.length) managing = false;
  $("manage").hidden = !server?.files.length;
  $("manage").textContent = managing ? "完成" : "管理";
  $("models-view").hidden = managing;
  $("files").hidden = !managing;
  $("index-row").hidden = managing || !models.length;
  const shown = () => [models, indexes, config.settings.model, config.settings.index, !server];
  if (changed("models", shown())) {
    const focused = $("models").contains(document.activeElement);
    $("models").replaceChildren(...models.map((f) => {
      const row = make("label"), checked = f.name === config.settings.model;
      const radio = make("input", "", { type: "radio", name: "model", value: f.name, checked });
      radio.onchange = () => {
        [config.settings.model, config.settings.index] = [f.name, "auto"];
        hush();
        save();
        indexSelect(indexes);
        placePill();
        changed("models", shown());
        if (models.length > LIMIT) pause(250).then(() => { opened = null; fold(); }); else fold(false);
      };
      row.append(radio, make("span", f.name), make("small", size(f.size)));
      return row;
    }));
    if (!models.length) $("models").append(make("p", server ? "暂无模型" : "–"));
    if (focused) $("models").querySelector(":checked")?.focus({ preventScroll: true });
    $("upload").dataset.variant = models.length || !server ? "outline" : "primary";
    indexSelect(indexes);
  }
  fold(false);
  put($("f-address"), config.address ?? "");
  put($("f-gpu"), !server ? "–" : server.gpu === "" ? "未检测到" : server.gpu ?? "检测中");
  put($("f-server"), server?.version ?? "–");
  put($("f-client"), config.version);
  if (changed("errors", server?.errors)) $("errors").replaceChildren(...(server?.errors ?? []).map((e) => {
    const row = make("li");
    row.append(make("time", when(e.time)), make("span", e.text));
    return row;
  }));
  if (changed("files", server?.files)) $("files").replaceChildren(...(server?.files ?? []).map((f) => {
    const row = make("li"), button = make("button", "", { type: "button", className: "icon" });
    button.setAttribute("aria-label", `删除 ${f.name}`);
    button.append(icon("delete"));
    button.onclick = () => {
      ask(`删除 ${f.name}？`, "删除后不可恢复", "删除", async () => {
        await invoke("delete_file", { name: f.name });
        row.style.overflow = "hidden";
        await play(row, [
          { height: `${row.offsetHeight}px`, minHeight: 0, opacity: 1 },
          { height: 0, minHeight: 0, opacity: 0 },
        ]);
        await refresh();
      });
    };
    row.append(make("span", f.name), make("small", size(f.size)), button);
    return row;
  }));
}
$("manage").onclick = act(async () => {
  managing = !managing;
  load();
  render();
  fadeIn($(managing ? "files" : "models"), managing ? 8 : -8);
});
$("open-settings").onclick = async () => { await show("settings"); if (running || !telling) refresh(); };
$("back").onclick = () => show("main");
$("toggle").onclick = () => {
  if (running) return change("停止中", () => invoke("stop"))();
  if (server && !server.files.some((f) => f.name.endsWith(".pth"))) return toast("请上传模型");
  if (!config.settings.model) return toast("请选择 .pth文件");
  if (!windows && !config.apps.length) return toast("请选择应用");
  hush();
  change("启动中", async () => { await saveNow(); await invoke("start"); })();
};
$("switch").onclick = () => {
  $("address").value = config.address;
  mark("address"); mark("password");
  $("connect-cancel").hidden = false;
  // 手机上停止后应用保持静音
  change("停止中", async () => { if (running) await invoke("stop"); show("connect"); })();
};

// ---- 模型管理 ----

let uploading = false;
async function follow() {
  uploading = true;
  hush();
  let status;
  try {
    hear(await invoke("status"));
    for (;;) {
      status = now.upload ?? { active: true, ...status };
      put($("up-name"), status.name ?? "");
      put($("up-part"), `${status.percent ?? 0}%`);
      $("up-bar").value = status.percent ?? 0;
      $("progress").classList.add("open");
      render();
      if (!status.active) break;
      await next();
    }
    const model = status.done.find((name) => name.toLowerCase().endsWith(".pth"));
    if (!config.settings.model && model) { config.settings.model = model; save(); } // 第一个模型自动选中
    await refresh();
    toast(status.failure ?? (status.done.length ? "已上传" : "上传中断"));
  } finally {
    uploading = false;
    $("progress").classList.remove("open");
    render();
  }
}
const chosen = (list) => [...$(list).querySelectorAll("input:checked")].map((box) => box.item);
function pickRow(item, title, more, checked, onchange) {
  const row = make("label"), text = make("span", title);
  const box = make("input", "", { type: "checkbox", className: "input", checked, item, onchange });
  text.append(make("small", more));
  row.append(box, text);
  return row;
}
$("upload").onclick = act(async () => {
  if (windows) return (await invoke("upload")) && follow();
  const files = await invoke("downloads");
  $("download-list").replaceChildren(...files.map((f) => pickRow(f, f.name, size(f.size), false, null)));
  $("downloads").showModal();
});
$("up-cancel").onclick = act(() => invoke("upload_cancel"));
for (const button of document.querySelectorAll("[data-close]")) button.onclick = () => button.closest("dialog").close();

// ---- Windows ----

async function loadDevices() {
  const { inputs, outputs } = await invoke("get_devices");
  for (const [id, devices] of [["input", inputs], ["output", outputs]]) {
    const items = [["", "系统默认"], ...devices.map((d) => [d.id, d.name])];
    select(id, items, config[id], (value) => { config[id] = value; save(); });
  }
}
if (windows) { $("reload").onclick = act(loadDevices); }

// ---- Android ----

let installed = null;
function showAppNames() {
  const name = (id) => installed?.find((a) => a.id === id)?.name || id;
  $("app-names").textContent = config.apps.map(name).join("、") || "未选择";
}
async function loadApps() {
  installed = await invoke("apps");
  installed.sort((a, b) => a.name.localeCompare(b.name, "zh"));
  showAppNames();
}
function listApps() {
  const word = $("search").value.trim().toLowerCase();
  const chosen = (app) => config.apps.includes(app.id);
  const found = installed.filter((app) => (chosen(app) || $("system").checked || !app.system)
    && (app.name + app.id).toLowerCase().includes(word));
  $("app-list").replaceChildren(...found.map((app) => pickRow(app, app.name, app.id, chosen(app), (event) => {
    config.apps = config.apps.filter((id) => id !== app.id);
    if (event.target.checked) config.apps.push(app.id);
  })));
}
if (!windows) {
  // 会恢复原声，需要确认
  $("quit").onclick = () => ask("恢复真实麦克风？", "所选应用将收到原声", "恢复", change("退出中", () => invoke("quit")));
  $("choose").onclick = act(async () => {
    $("choose").disabled = true;
    try { if (!installed) await loadApps(); } finally { $("choose").disabled = false; }
    $("search").value = "";
    listApps();
    $("apps").showModal();
  });
  $("search").oninput = $("system").onchange = listApps;
  $("apps").onclose = () => { showAppNames(); save(); };
  $("down-ok").onclick = act(async () => {
    const files = chosen("download-list");
    if (!files.length) return;
    $("downloads").close();
    await invoke("upload", { files: files.map((f) => f.name) });
    await follow();
  });
  $("export").onclick = act(async () => {
    $("export").disabled = true;
    try { await shell(`sh ${MODULE}/log.sh`); } finally { $("export").disabled = false; }
    toast("已保存到“下载”文件夹");
  });
}

async function start() {
  config = await invoke("get_config");
  $("address").value = config.address ?? "";
  buildSliders();
  load();
  show(config.address ? "main" : "connect");
  poll();
  // 变声时由音频连接反映服务器状态
  if (!telling) setInterval(() => {
    if (config.address && page !== "connect" && !running && !uploading && !document.hidden) refresh();
  }, 5000);
  if (windows) await loadDevices(); else showAppNames();
  if (config.address) await refresh();
  if (!windows) await loadApps();
  if (!now.upload) await next();
  if (now.upload?.active) await follow();
}
start().catch((error) => say("bad", "后台程序没有响应", words(error)));
