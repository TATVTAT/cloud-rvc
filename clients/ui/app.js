"use strict";
const $ = (id) => document.getElementById(id);
const windows = Boolean(window.__TAURI__);
document.body.className = windows ? "windows" : "android";
for (const part of document.querySelectorAll("[data-only]")) {
  if ((part.dataset.only === "windows") !== windows) part.remove();
}
const bottom = document.querySelector("body > footer");

// ---- 语言 ----

// 程序内部始终使用中文，系统语言不是中文时，显示前按 en.js 换成英文
const english = !/^zh\b/i.test(navigator.language);
// 有可变部分的条目，长的在前
const PATTERNS = Object.entries(ENGLISH).filter(([from]) => from.includes("{}"))
  .sort(([a], [b]) => b.length - a.length)
  .map(([from, to]) => [new RegExp(`^${from.replace(/[.*+?^$()|[\]\\]/g, "\\$&").replaceAll("{}", "([^]*?)")}$`), to]);
/** 按语言返回文字，没有对应的英文时返回原文。规则与 words.rs 相同。 */
function t(text) {
  if (!english) return text;
  if (Object.hasOwn(ENGLISH, text)) return ENGLISH[text];
  for (const [pattern, to] of PATTERNS) {
    const found = pattern.exec(text);
    if (found) return to.replaceAll("{}", () => t(found.splice(1, 1)[0]));
  }
  // 由逗号连接的几句，逐句转换
  const at = text.indexOf("，");
  if (at < 0) return text;
  const [first, rest] = [text.slice(0, at), text.slice(at + 1)], [one, two] = [t(first), t(rest)];
  if (one === first && two === rest) return text;
  return `${one}, ${two === rest ? two : two.replace(/^[A-Z](?=[a-z])/, (letter) => letter.toLowerCase())}`;
}
if (english) {
  document.documentElement.lang = "en";
  const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const node = texts.currentNode, text = node.data.trim();
    if (text) node.data = node.data.replace(text, () => t(text));
  }
  for (const name of ["placeholder", "aria-label", "data-empty"]) {
    for (const element of document.querySelectorAll(`[${name}]`)) element.setAttribute(name, t(element.getAttribute(name)));
  }
}

let edges; // 屏幕边距是否已取得
if (!windows) {
  document.body.style.visibility = "hidden"; // 取得边距和设置后再显示，避免跳动
  // 管理器收到这个请求后，页面延伸到状态栏和导航栏后面
  const insets = Object.assign(document.createElement("link"), { rel: "stylesheet", href: "/internal/insets.css" });
  edges = new Promise((done) => { insets.onload = insets.onerror = done; });
  document.head.append(insets);
  // APatch 切换深浅色时重建页面，首次给出的边距可能不完整
  setTimeout(() => { insets.href += "?2"; }, 800);
  // 屏幕较小，每组设置单独一页
  $("page-voices").append($("voices"));
  $("page-general").append($("general-part"));
  $("page-performance").append($("performance-part"));
  for (const part of document.querySelectorAll(".panes")) part.classList.remove("panes");
  const quit = document.createElement("button");
  Object.assign(quit, { id: "quit", type: "button", textContent: t("退出"), hidden: true });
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
/** 失败时抛出字符串，或 { message, field, relogin, stopped, changed }。 */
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
  ["performance", "block_ms", "采样长度", 0.02, 1.5, 0.01, 2, 1000],
  ["performance", "crossfade_ms", "淡入淡出长度", 0.01, 0.15, 0.01, 2, 1000],
  ["performance", "extra_ms", "额外推理时长", 0.05, 5, 0.01, 2, 1000],
];
// server：最近的服务端信息。online：null 表示尚未查询
let page = "", server = null, online = null, now = {}, busy = false, running = false, managing = false;
// offline：离线的原因。stopped：服务未运行，仅 SSH 登录时可知。failure：启动失败的原因
let offline = "", stopped = false, failure = "";

const calm = matchMedia("(prefers-reduced-motion: reduce)"), EASE = "cubic-bezier(.2, 0, 0, 1)";
/** 播放一次动画，再次调用时替换上一次。 */
function play(element, frames, duration = 200) {
  if (calm.matches) return Promise.resolve();
  for (const old of element.getAnimations()) if (old.id === "play") old.cancel();
  const { finished } = element.animate(frames, { duration, easing: EASE, id: "play" });
  // 页面不可见时动画不会结束
  return Promise.race([finished.catch(() => {}), new Promise((done) => setTimeout(done, duration + 50))]);
}
const fadeIn = (element, x = 0, y = 0, duration = 200) => play(element, [
  { opacity: 0, transform: `translate(${x}px, ${y}px)` },
  { opacity: 1, transform: "none" },
], duration);

const make = (tag, text = "", more = {}) => Object.assign(document.createElement(tag), { textContent: text }, more);
/** 更新文字。只改文字节点的内容，替换节点会使浏览器重新计算整页的样式。 */
const put = (element, text) => {
  if (element.textContent === text) return;
  if (element.childNodes.length === 1 && element.firstChild.nodeType === Node.TEXT_NODE) element.firstChild.data = text;
  else element.textContent = text;
};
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
  $("notice").textContent = t(message);
  $("notice").classList.add("open");
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(hush, 3000);
};
const hush = () => $("notice").classList.remove("open");
const act = (fn) => async (...a) => { try { await fn(...a); } catch (error) { if (!askLogin(error)) toast(words(error)); } };

// ---- 页面和返回 ----

// 每打开一层（页面、对话框、下拉框、管理）写入一条历史记录，系统返回键逐层关闭
const layers = [];
let moved = Promise.resolve(), ours = null;
function enter(layer) {
  const depth = layers.push(layer);
  moved = moved.then(() => history.pushState(depth, ""));
}
/** 由界面关闭一层，连同它上面的各层，并退回相应的记录。 */
function leave(layer) {
  const at = layers.indexOf(layer);
  if (at < 0) return;
  const closing = layers.splice(at).reverse();
  moved = moved.then(() => new Promise((done) => {
    ours = done;
    history.go(-closing.length);
    setTimeout(() => { if (ours === done) ours = null; done(); }, 500);
  }));
  for (const { close } of closing) close();
}
addEventListener("popstate", () => {
  if (ours) { ours(); ours = null; return; }
  const depth = history.state ?? 0;
  if (depth > layers.length) return history.go(layers.length - depth);
  while (layers.length > depth) layers.pop().close();
});
history.replaceState(0, "");

const TITLES = { voices: "加载模型", apps: "录音应用", general: "常规设置", performance: "性能设置", settings: "设置", connect: "更换服务器" };
const pages = [...document.querySelectorAll("main")];
/** 手机的子页面，状态带缩为一行。 */
const small = () => !windows && page !== "main" && layers.length > 0;
/** step：1 为进入，-1 为返回。 */
function show(name, step) {
  const height = $("band").offsetHeight;
  page = name;
  for (const p of pages) p.hidden = p.id !== `page-${name}`;
  $("band").classList.toggle("small", small());
  $("title").hidden = !small();
  $("title").textContent = t(TITLES[name] ?? "");
  $("back").hidden = name === "main" || !layers.length || windows && name === "connect";
  $("open-settings").hidden = name !== "main";
  $("toggle").hidden = name === "connect";
  $("trace").hidden = $("numbers").hidden = name === "connect" || small();
  if (name !== "connect") $("password").value = "";
  hush();
  render();
  if (name === (windows ? "main" : "voices")) placePill(false);
  recolour();
  if (!step) return;
  if (small()) fadeIn($("title"), step * 12);
  if (windows) return fadeIn($(`page-${name}`), step * 12);
  return fadeIn($(`page-${name}`), step * 12, stretch(height), SLIDE);
}
/** 状态带的高度改变后，播放伸缩的过程。返回高度差，页面从这个位置移入。 */
const SLIDE = 260;
function stretch(height) {
  const band = $("band"), gap = height - band.offsetHeight;
  band.style.setProperty("--gap", `${Math.abs(gap)}px`);
  band.classList.toggle("grow", gap < 0);
  if (gap && !calm.matches) {
    band.animate({ transform: ["scaleY(1)", "scaleY(0)"] }, { duration: SLIDE, easing: EASE, pseudoElement: "::after" });
  }
  return gap;
}
/** 进入下一级页面，返回时回到当前页面。 */
function visit(name) {
  const from = page;
  enter({ page: true, close: () => show(from, -1) });
  return show(name, 1);
}
/** 关闭所有层，回到连接页或主页。 */
function home(name) {
  leave(layers[0]);
  if (page !== name) show(name, name === "main" ? 1 : -1);
}
function popup(dialog) {
  const layer = { close: () => dialog.close() };
  dialog.addEventListener("close", () => leave(layer), { once: true });
  dialog.showModal();
  enter(layer);
}

// ---- 控件 ----

function select(id, list, value, change) {
  if (!list.some(([v]) => v === value)) list = [...list, [value, t(`${value}（不可用）`)]];
  const root = make("div", "", { className: "select" }), button = make("button", "", { type: "button", id: `${id}-button` });
  const popover = make("div"), listbox = make("div", "", { id: `${id}-list` });
  button.append(make("span", list.find(([v]) => v === value)[1]), icon("down"));
  button.setAttribute("aria-haspopup", "listbox");
  button.setAttribute("aria-expanded", "false");
  button.setAttribute("aria-controls", listbox.id);
  button.setAttribute("aria-labelledby", `${id}-label ${button.id}`);
  popover.dataset.popover = "";
  if (id === "output" || !windows) popover.dataset.side = "top"; // 位于底部，向上展开
  popover.setAttribute("aria-hidden", "true");
  listbox.setAttribute("role", "listbox");
  // Basecoat 把空值当作未选择，因此加上前缀
  listbox.append(...list.map(([v, text, off]) => {
    const option = make("div", text);
    if (off) option.setAttribute("aria-disabled", "true");
    option.setAttribute("role", "option");
    option.setAttribute("aria-selected", v === value);
    option.dataset.value = `=${v}`;
    return option;
  }));
  popover.append(listbox);
  root.append(button, popover, make("input", "", { type: "hidden", value: `=${value}` }));
  root.addEventListener("change", (event) => event.detail && change(root.value.slice(1)));
  leave($(id).layer);
  const layer = $(id).layer = { close: () => root.close(false) };
  new MutationObserver(() => {
    if (button.getAttribute("aria-expanded") === "true") enter(layer); else leave(layer);
  }).observe(button, { attributeFilter: ["aria-expanded"] });
  $(id).replaceChildren(root);
}
/** 按住滑块左右拖才改变数值。点击和划过轨道无效，上下滑动时交给页面滚动。 */
function makeGrip(slider) {
  const grip = make("i", "", { className: "grip" }), [min, max] = [Number(slider.min), Number(slider.max)];
  let hold = null;
  const release = (keep) => {
    const { dragging, value } = hold ?? {};
    hold = null;
    grip.classList.remove("held");
    if (!dragging) return;
    if (!keep) slider.value = value;
    slider.onchange();
  };
  grip.onpointerdown = (event) => {
    if (event.button || !event.isPrimary) return;
    grip.setPointerCapture(event.pointerId);
    hold = { x: event.clientX, y: event.clientY, value: slider.value, dragging: false };
  };
  grip.onpointermove = (event) => {
    if (!hold) return;
    if (!hold.dragging) {
      const x = event.clientX - hold.x, y = event.clientY - hold.y, slop = event.pointerType === "mouse" ? 2 : 6;
      if (Math.hypot(x, y) < slop) return;
      if (Math.abs(y) >= Math.abs(x)) { hold = null; return; }
      hold.dragging = true;
      hold.x += Math.sign(x) * slop;
      grip.classList.add("held");
    }
    const before = slider.value;
    slider.value = Number(hold.value) + (event.clientX - hold.x) / (slider.clientWidth - THUMB) * (max - min);
    if (slider.value !== before) slider.oninput();
  };
  grip.onpointerup = () => release(true);
  grip.onpointercancel = () => release(false); // 手势被系统接管，恢复原值
  return grip;
}
const THUMB = 12, refill = []; // 滑块宽度；refill：按当前设置刷新各滑块
function buildSliders() { for (const [group, name, title, min, max, step, digits, scale] of SLIDERS) {
  const value = config.settings.params[name] / scale;
  const row = make("div", "", { className: "slider" }), label = make("span", t(title));
  row.dataset.param = name;
  const slider = make("input", "", { type: "range", min, max, step, value });
  const number = make("input", "", { type: "number", min, max, step, value: value.toFixed(digits) });
  for (const input of [slider, number]) input.setAttribute("aria-label", t(title));
  const origin = min < 0 && max > 0 ? 0 : min;
  const rail = make("div", "", { className: "rail" });
  const fill = () => {
    const at = (v) => { const part = (v - min) / (max - min); return `calc(${part * 100}% + ${THUMB * (0.5 - part)}px)`; };
    rail.style.setProperty("--from", origin === min ? "0px" : at(Math.min(slider.value, origin)));
    rail.style.setProperty("--to", at(Math.max(slider.value, origin)));
    rail.style.setProperty("--at", at(slider.value));
  };
  refill.push(() => {
    slider.value = config.settings.params[name] / scale;
    number.value = Number(slider.value).toFixed(digits);
    fill();
  });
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
  number.addEventListener("wheel", () => number.blur(), { passive: true }); // 滚动页面时不改数值
  rail.append(slider, makeGrip(slider));
  row.append(label, number, rail);
  $(group).append(row);
} }

const DENOISERS = { torchgate: "TorchGate", dpdfnet: "DPDFNet" };
const has = (param) => !server || param in server.params;
/** 实际使用的降噪算法，空为关闭。旧版服务端只有 TorchGate。 */
const denoiser = (name, { params } = config.settings) => !params[name] ? "" : has(`${name}r`) ? params[`${name}r`] : "torchgate";
/** 降噪设置，立即生效。 */
function denoisers() { for (const name of ["input_denoise", "output_denoise"]) {
  const old = !has(`${name}r`), value = denoiser(name);
  if (changed(name, [value, old])) {
    const items = Object.entries(DENOISERS).map(([key, text]) => key === "dpdfnet" && old ? [key, t(`${text}（需更新服务端）`), true] : [key, text]);
    select(name, [["", t("关闭")], ...items], value, (chosen) => {
      const { params } = config.settings;
      params[name] = Boolean(chosen);
      if (chosen) params[`${name}r`] = chosen;
      changed(name, [chosen, old]);
      save();
    });
  }
  $(`${name}-button`).disabled = !has(name); // 更早的服务端没有降噪
} }

const EFFECTS = { aec: "回声消除", ns: "降噪", agc: "自动增益" };
/** 系统声明支持的录音处理：读取完成前为 undefined，无法识别时为 null。 */
let effects;
/** 录音方式，立即生效。 */
function recorders() {
  const { recorder } = config;
  document.querySelector(`#recorder [value=${recorder}]`).checked = true;
  if (!changed("effects", [recorder, effects])) return;
  const list = $("effects"), hint = (text) => list.replaceChildren(make("p", t(text), { className: "hint" }));
  const appear = list.hidden;
  list.hidden = recorder !== "call" || effects === undefined;
  if (list.hidden) return;
  if (!effects) hint("未识别到系统处理");
  else if (!effects.some((e) => e.kind === "aec")) hint("系统未提供回声消除");
  else {
    // 提供者的名称由厂商填写，原样显示
    list.replaceChildren(...[...new Set(effects.map((e) => e.by))].map((by) => {
      const group = make("div");
      for (const effect of effects.filter((e) => e.by === by)) {
        const item = make("span");
        item.append(icon("check"), t(EFFECTS[effect.kind]));
        group.append(item);
      }
      group.append(make("small", by));
      return group;
    }));
  }
  if (appear) fadeIn(list, 0, -6);
}
async function loadEffects() {
  effects = await invoke("effects").catch(() => null);
  recorders();
}

// ---- 状态 ----

function say(kind, text, detail = "") {
  [text, detail] = [t(text), t(detail)];
  if ($("band").dataset.state !== kind) { $("band").dataset.state = kind; recolour(); }
  if ($("state").textContent === text && $("detail").textContent === detail) return;
  const moved = $("state").textContent !== text;
  put($("state"), text);
  put($("detail"), detail);
  if (moved) fadeIn($("status"), 0, 6);
}
const ms = (value) => (value === null || value === undefined ? "–" : `${Math.round(value)} ms`);
function render() {
  const s = now.snapshot, live = running && s?.connected && s.engine === "ready";
  const delay = ms(s?.delay_ms === null ? null : s?.delay_ms + 20);
  put($("s-delay"), live ? delay : "–");
  put($("s-rtt"), live ? ms(s.rtt_ms) : "–");
  put($("s-infer"), live ? ms(s.infer_ms) : "–");
  put($("s-gaps"), live ? t(`${s.underruns} 次`) : "–");
  const label = $("toggle").querySelector("span"), name = t(running ? "停止音频转换" : stopped ? "启动服务" : "开始音频转换");
  if (label.textContent !== name) {
    put(label, name);
    $("toggle-icon").setAttribute("href", running ? "#i-stop" : "#i-play");
    $("toggle").classList.toggle("on", running);
    fadeIn(label, 0, 4, 160);
  }
  if ($("quit")) $("quit").hidden = !now.holding;
  bottom.hidden = windows || !(page === "main" || page === "connect" && now.holding);
  if (!windows && page === "main") entries();
  if (!windows && page === "settings") pinned();
  $("busy-hint").hidden = !(running && managing);
  $("erase").disabled = running || busy || uploading;
  $("erase-hint").hidden = !running;
  $("upload").disabled = running || uploading || !online;
  if (managing) for (const b of document.querySelectorAll("#files button")) b.disabled = running || uploading || !online || b.dataset.used === "true";
  serviceState();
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
    if (s.engine !== "ready") return say("wait", "正在加载模型", "已静音");
    return say("good", "正在变声", s.notice || (s.slow ? "推理较慢，请增大采样长度" : small() ? delay : s.model.replace(/\.pth$/, "")));
  }
  if (s?.fatal) return say("bad", now.holding ? "已停止，已静音" : "已停止", s.fatal);
  if (stopped && failure) return say("bad", "启动失败", failure);
  if (stopped) return say("wait", "服务未运行", now.holding ? muted : open);
  if (online && full()) return say("wait", "人数已满", [`${server.clients.limit} 个客户端正在使用`, now.holding ? muted : open].filter(Boolean).join("，"));
  if (online === false) return say("wait", "服务器离线", [offline, "重试中", ...(now.holding ? [muted] : [])].join("，"));
  if (server?.gpu === "") return say("bad", "显卡不可用", "未检测到 NVIDIA 显卡");
  if (now.holding) return say("wait", "已停止", muted);
  say("", "未开始", open);
}

/** 按设置显示各开关。 */
function switches() {
  $("pinned").checked = config.notice;
  $("logging").checked = !config.silent;
}

/** 常驻通知的开关。 */
function pinned() {
  const { notice_error: failed } = now;
  put($("pinned-hint"), t(config.notice && failed || "运行时显示，可切换模型和音调"));
  $("pinned-hint").classList.toggle("wrong", Boolean(config.notice && failed));
}

/** 手机主页各入口的当前值。 */
function entries() {
  const { model, params } = config.settings, { upload } = now, set = { general: [], performance: [] };
  for (const [group, name, title, , , , digits, scale] of SLIDERS) {
    if (params[name] !== config.defaults[name]) set[group].push(`${t(title)} ${(params[name] / scale).toFixed(digits)}`);
  }
  for (const [name, title] of [["input_denoise", "输入降噪"], ["output_denoise", "输出降噪"]]) {
    if (params[name]) set.performance.push(`${t(title)} ${DENOISERS[denoiser(name)]}`);
  }
  if (config.recorder === "call") set.performance.push(t("通话录音"));
  const empty = server && !server.files.some((f) => f.name.toLowerCase().endsWith(".pth"));
  fillEntry("voices", upload?.active ? t(`上传中 ${upload.percent ?? 0}%`) : empty ? t("暂无模型") : model || t("未选择"), !model);
  fillEntry("apps", appNames() || t("未选择"), !config.apps.length);
  if (changed("chosen", config.apps)) $("e-icons").replaceChildren(...config.apps.slice(0, 3).map(appIcon));
  for (const group in set) fillEntry(group, set[group].join(english ? ", " : "，") || t("默认"));
}
/** need：开始前需要设置。 */
function fillEntry(name, text, need = false) {
  put($(`e-${name}`), text);
  $(`e-${name}`).classList.toggle("need", need);
}

/** 其他客户端已占满全部名额。 */
const full = () => !running && Boolean(server?.clients?.full);
const pause = (time) => new Promise((done) => setTimeout(done, time));
const next = () => new Promise((done) => { told.push(done); });
const told = [];
let edits;
/** 在通知中修改了设置，重新读取。 */
const reread = act(async () => {
  config = await invoke("get_config");
  for (const fn of refill) fn();
  load();
  render();
});
function hear(status) {
  if (edits !== undefined && status.edits !== undefined && status.edits !== edits) reread();
  edits = status.edits ?? edits;
  now = status;
  running = Boolean(now.converting);
  if (now.levels) heard(now.levels);
  if (changed("linked", running && now.snapshot?.connected) && page === "settings") refresh(); // 可能从通知开始或停止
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
      // 一分钟后结束。提前发起新的，旧的随即结束，中间不断开
      else await Promise.race([pause(50_000), shell(`${MODULE}/bin/cloud-rvcd watch`, (line) => {
        const { status, server: answer } = JSON.parse(line);
        if (status) hear(status); else if (page !== "connect" && !uploading) act(async () => took(answer))();
      })]);
    } catch (error) { hear({ silent: words(error) }); }
    await pause(telling && performance.now() - began > 1000 ? 0 : POLL);
  }
}

// ---- 声音轨迹：上方为输入，下方为输出 ----

const canvas = document.querySelector("canvas"), levels = [], EVERY = 50, STEP = 4;
// quiet：静音的采样数。phase：下一个采样移入的比例。ink：文字颜色，变色期间为空
let quiet = Infinity, filling = true, frame = 0, shifted = 0, phase = 0, ink = "", inkUntil = 0;
// 成批到达，逐个显示。lead：预留的数量，不够用过一次后增加
const waiting = [];
let lead = POLL / EVERY + (windows ? 1 : 4);
const height = (peak) => (peak < 33 ? 0 : Math.max(0, 1 + Math.log10(peak / 32768) / 3)); // -60 至 0 dB
function heard(batch) {
  waiting.push(...batch.map((pair) => pair.map(height)));
  const shown = canvas.clientWidth > 0;
  if (!shown || waiting.length > lead * 4) keep(waiting.splice(0, waiting.length - lead));
  if (frame || !shown) return;
  // 画面静止时只留最近的静音，有声音再开始滚动
  if (!waiting.some((pair) => pair[0] || pair[1])) return void waiting.splice(0, waiting.length - lead);
  [quiet, filling] = [0, true];
  draw();
}
function keep(pairs) {
  levels.push(...pairs);
  levels.splice(0, levels.length - 600);
  for (const pair of pairs) quiet = pair[0] || pair[1] ? 0 : quiet + 1;
}
/** 向左移动。声卡与屏幕的时钟略有偏差，按积压的数量微调速度，避免滚动中途停顿。 */
function advance() {
  const at = performance.now(), passed = at - shifted < 200 ? at - shifted : 0; // 重新开始滚动时从当前位置继续
  shifted = at;
  if (!running) waiting.length = 0;
  else if (filling && waiting.length < lead) return;
  filling = false;
  const speed = running ? Math.max(0.8, Math.min(1.5, 1 + (waiting.length - lead) * 0.03)) : 1;
  for (phase += passed / EVERY * speed; phase >= 1; phase--) {
    const pair = waiting.shift() ?? (running ? null : [0, 0]);
    if (!pair) { [phase, filling, lead] = [1, true, Math.min(lead + 4, 20)]; return; }
    keep([pair]);
  }
}
function draw() { frame ||= requestAnimationFrame(drawTrace); }
function recolour() { ink = ""; inkUntil = performance.now() + 600; draw(); }
function drawTrace() {
  frame = 0;
  advance();
  if ($("trace").hidden) return; // 换页时由 recolour 重新开始
  const glide = calm.matches ? 0 : Math.min(1, phase) * STEP;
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
  $("confirm-title").textContent = t(title);
  $("confirm-text").textContent = t(text);
  $("confirm-ok").textContent = t(yes);
  $("confirm-ok").onclick = () => { $("confirm").close(); act(fn)(); };
  popup($("confirm"));
}

/** 等待用户确认，取消时返回 false。 */
const sure = (title, text, yes) => new Promise((done) => {
  ask(title, text, yes, () => done(true));
  $("confirm").addEventListener("close", () => setTimeout(done, 0, false), { once: true });
});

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
  fillStored();
  $("connect-cancel").hidden = true;
  mark("password", error.message);
  if (page !== "connect" || layers.length) home("connect");
  return true;
}
function mark(field, text = "") {
  text = t(text);
  const help = $(`${field}-help`);
  if (text && help.textContent !== text) fadeIn(help, 0, -4, 160);
  help.textContent = text;
  $(field).closest(".field").classList.toggle("wrong", Boolean(text));
  $(field).setAttribute("aria-invalid", Boolean(text));
}
const WAYS = {
  password: { title: "密码登录", hint: "IP 或域名，默认端口 8443", password: "密码" },
  ssh: { title: "SSH 登录", hint: "IP、域名或 ssh 指令", password: "SSH 密码" },
};
const BLANK = { address: "", port: "22", user: "root", password: "" };
const FIELDS = Object.keys(BLANK);
let way = "password";
const typed = {};
const read = () => Object.fromEntries(FIELDS.map((field) => [field, $(field).value.trim()]));
function fill(values) {
  for (const field in values) { $(field).value = values[field]; mark(field); }
}
fill(BLANK);
for (const field of FIELDS) $(field).addEventListener("input", () => mark(field));
/** 从 ssh 指令或 用户名@地址:端口 中取出各项，省略没有写的项。 */
function split(text) {
  const words = text.trim().replace(/^ssh\s+/, "").split(/\s+/), found = {};
  let target = "";
  while (words.length) {
    // 需要参数的选项，参数紧跟在后面，或是下一个词
    const word = words.shift(), [, flag, rest] = /^-\w*?([BbcDEeFIiJLlmOoPpQRSWw])(.*)/.exec(word) ?? [];
    const value = flag && (rest || words.shift() || "");
    if (flag === "p") found.port = value;
    else if (flag === "l") found.user = value;
    else if (!word.startsWith("-")) target ||= word;
  }
  const [, user, address, port] = /^(?:ssh:\/\/)?(?:(.+)@)?(\[.*\]|[^:]*:[^:]*:.*|[^:/]*)(?::(\d+))?/.exec(target);
  return { ...(user && { user }), ...found, ...(port && { port }), address };
}
/** 地址框里是 ssh 指令，或带有用户名、端口时，拆分到各框。 */
function tidy() {
  const text = $("address").value.trim(), command = /^ssh\s/.test(text), found = split(text);
  if (!found.address || way !== "ssh" && !command) return;
  if (way !== "ssh") { $("address").value = ""; setWay("ssh"); }
  fill({ ...(command && { port: BLANK.port, user: BLANK.user }), ...found });
}
/** 填入上次的登录信息，密码留空。 */
function fillStored() {
  setWay(config?.way ?? "password");
  const address = config?.address ?? "";
  fill({ ...BLANK, ...(way === "ssh" ? split(address) : { address }) });
}
/** 清空连接页。 */
function forget() {
  setWay("password");
  typed.password = typed.ssh = undefined;
  fill(BLANK);
  $("connect-cancel").hidden = true;
}
/** 切换登录方式，两边填过的内容各自保留。 */
function setWay(name) {
  if (name === way) return;
  typed[way] = read();
  way = name;
  fill(typed[way] ?? BLANK);
  document.querySelector(`#ways [value=${way}]`).checked = true;
  $("address").placeholder = t(WAYS[way].hint);
  $("account").hidden = way !== "ssh";
  if (way === "ssh") fadeIn($("account"), 0, -8);
  const label = document.querySelector("label[for=password]");
  label.textContent = t(WAYS[way].password);
  fadeIn(label, 0, 0, 160);
}
for (const radio of document.querySelectorAll("#ways input")) radio.onchange = () => setWay(radio.value);
$("address").addEventListener("change", tidy);
$("address").addEventListener("input", (event) => {
  // 输入法组字时不能改动内容，离开输入框时再拆分
  if (event.isComposing || !/^\s*ssh\s.*@\S/.test($("address").value)) return;
  tidy();
  if ($("address").value.includes(".")) $("password").select(); // 粘贴了完整的指令
});
// 手机上用普通输入框加圆点遮挡：密码类型会换成安全键盘，不能从输入法剪贴板粘贴
if (windows) $("password").type = "password";
$("reveal").onclick = () => {
  const open = !$("password").classList.toggle("masked");
  if (windows) $("password").type = open ? "text" : "password";
  $("reveal").textContent = t(open ? "隐藏" : "显示");
  $("reveal").setAttribute("aria-pressed", open);
};
$("connect-form").onsubmit = async (event) => {
  event.preventDefault();
  if ($("connect").disabled) return;
  tidy();
  const form = read(), port = Number(form.port);
  const wrong = {
    address: form.address ? "" : "请输入地址",
    port: !form.port ? "请输入端口" : /^\d+$/.test(form.port) && port > 0 && port < 65536 ? "" : "端口不正确",
    user: form.user ? "" : "请输入用户名",
    password: form.password ? "" : `请输入${way === "ssh" ? " " : ""}${WAYS[way].password}`,
  };
  for (const field of FIELDS) mark(field, wrong[field]);
  const first = FIELDS.find((field) => wrong[field]);
  if (first) return $(first).select();
  $("connect").disabled = true;
  $("connect").setAttribute("aria-busy", true);
  busy = true;
  try {
    const login = (trust) => invoke("login", { form: { ...form, way, port, trust } });
    say("wait", "连接中", way === "ssh" ? "正在登录 SSH" : "正在登录");
    try { await login(false); } catch (error) {
      if (!error?.changed) throw error;
      if (!await sure("服务器身份已变更", "如已重装系统或更换实例，可继续连接，否则请先核实", "继续连接")) return;
      await login(true);
    }
    ({ address: config.address, way: config.way } = await invoke("get_config"));
    if (way === "ssh") say("wait", "连接中", "正在连接服务");
    server = online = null;
    [stopped, failure] = [false, ""];
    now = { ...now, converting: false, snapshot: null };
    running = false;
    await refresh();
    home("main");
  } catch (error) {
    const field = error?.field ?? "address";
    mark(field, words(error));
    $(field).select(); // 直接输入即可替换
  } finally { busy = false; $("connect").disabled = false; $("connect").removeAttribute("aria-busy"); render(); }
};
$("connect-cancel").onclick = () => leave(layers.at(-1));

// ---- 主页 ----

const fileOf = (name) => server?.files.find((f) => f.name === name);
const fits = (index, model) => !index?.version || !model?.version || index.version === model.version;
function indexSelect(names) {
  const model = fileOf(config.settings.model);
  const items = [["auto", t("自动匹配")], ["", t("不使用")], ...names.map((name) => {
    const index = fileOf(name), ok = fits(index, model);
    return [name, ok ? name : t(`${name}（${index.version}，不适用）`), !ok];
  })];
  select("index", items, config.settings.index, (value) => { config.settings.index = value; save(); indexNote(); });
  indexNote();
}
/** 显示实际使用的索引。没有可用索引时，Index Rate 不起作用，因此禁用。 */
function indexNote() {
  const { model: name, index: choice } = config.settings, model = fileOf(name);
  const used = choice === "auto" ? model?.match : choice, wrong = choice === "auto" && !used && fileOf(model?.unfit);
  put($("index-note"), !model || choice !== "auto" ? "" : used || t(wrong ? `${wrong.name} 为 ${wrong.version} 格式，模型为 ${model.version}` : "未匹配到索引"));
  $("index-note").hidden = !$("index-note").textContent;
  const row = document.querySelector("[data-param=index_rate]"), off = Boolean(model) && !used;
  row?.classList.toggle("off", off);
  for (const input of row?.querySelectorAll("input") ?? []) input.disabled = off;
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
const LIMIT = 8;
let opened = null; // null 表示按数量自动决定
async function fold(slide = true) {
  if (!windows) return placePill(false); // 手机上模型单独一页，全部显示
  const list = $("models"), view = $("models-view"), row = list.querySelector("label:has(:checked)");
  const count = list.querySelectorAll("label").length, open = !row || count < 2 || (opened ?? count <= LIMIT);
  $("fold").hidden = managing || !row || count < 2;
  put($("fold").querySelector("span"), t(open ? "收起" : `全部模型（${count}）`));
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

/** 查询服务器状态。期间更换了服务器或清除了数据时，丢弃结果。 */
const refresh = async () => {
  const { address } = config, answer = await invoke("server_state").catch((error) => ({ error }));
  if (address === config.address) took(answer);
};
function took(answer) {
  online = !answer.error;
  offline = words(answer.error ?? "").split("，")[0];
  stopped = Boolean(answer.error?.stopped);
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
  if (!all.length) leave(manager);
  $("voices-title").textContent = t(windows ? "加载模型" : managing ? "全部文件" : ".pth文件");
  $("manage").hidden = !server?.files.length;
  $("manage").textContent = t(managing ? "完成" : "管理");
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
    if (!models.length) $("models").append(make("p", server ? t("暂无模型") : "–"));
    if (focused) $("models").querySelector(":checked")?.focus({ preventScroll: true });
    $("upload").dataset.variant = models.length || !server ? "outline" : "primary";
    indexSelect(indexes);
  }
  fold(false);
  put($("f-way"), t(WAYS[config.way]?.title ?? "–"));
  const address = config.address ?? "", line = $("f-address"); // 过长时在 @ 和 . 之后换行
  if (line.textContent !== address) line.replaceChildren(...address.split(/(?<=[@.])/).flatMap((part) => [part, make("wbr")]));
  put($("f-protocol"), running && now.snapshot?.connected ? now.snapshot.protocol : "–");
  put($("f-gpu"), !server ? "–" : server.gpu === "" ? t("未检测到") : server.gpu ?? t("检测中"));
  denoisers();
  put($("f-clients"), server?.clients ? `${server.clients.used} / ${server.clients.limit}` : "–");
  put($("f-server"), server?.version ?? "–");
  put($("f-client"), config.version);
  const errors = server?.errors?.filter((e) => e.time > (config.cleared ?? 0));
  if (changed("errors", errors)) $("errors").replaceChildren(...(errors ?? []).map((e) => {
    const row = make("li");
    row.append(make("time", when(e.time)), make("span", t(e.text)));
    return row;
  }));
  if (changed("files", server?.files)) $("files").replaceChildren(...(server?.files ?? []).map((f) => {
    const row = make("li"), button = make("button", "", { type: "button", className: "icon" });
    button.setAttribute("aria-label", t(`删除 ${f.name}`));
    button.dataset.used = Boolean(f.used); // 其他客户端正在使用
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
    row.append(make("span", f.name), make("small", f.used ? t("使用中") : size(f.size)), button);
    return row;
  }));
}
function manage(on) {
  managing = on;
  load();
  render();
  fadeIn($(managing ? "files" : "models"), managing ? 8 : -8);
}
const manager = { page: true, close: () => manage(false) };
$("manage").onclick = () => { if (managing) return leave(manager); enter(manager); manage(true); };
$("open-settings").onclick = async () => { if (page !== "main") return; await visit("settings"); if (running || !telling) refresh(); };
$("back").onclick = () => leave(layers.findLast((layer) => layer.page));
$("toggle").onclick = () => {
  if (running) return change("停止中", () => invoke("stop"))();
  if (stopped) return service("start", "正在启动服务");
  if (full()) return toast("人数已满");
  if (server && !server.files.some((f) => f.name.endsWith(".pth"))) return toast("请上传模型");
  if (!config.settings.model) return toast("请选择 .pth文件");
  if (!windows && !config.apps.length) return toast("请选择应用");
  hush();
  change("启动中", async () => { await saveNow(); await invoke("start"); })();
};
/** SSH 登录时可用，变声中禁用。 */
const service = (action, text) => change(text, async () => {
  failure = "";
  const error = await invoke("service", { action }).catch((error) => error);
  await refresh();
  if (!error || error.relogin) return;
  if (!stopped) toast(words(error));
  else if (action !== "stop") failure = words(error);
})();
function serviceState() {
  for (const part of document.querySelectorAll("[data-ssh]")) part.hidden = config?.way !== "ssh";
  put($("f-service"), t(online === null ? "–" : stopped ? "未运行" : online ? "运行中" : "无响应"));
  if (stopped) $("service").hidden = true; // 主按钮已是“启动服务”
  $("service-hint").hidden = !running;
  for (const button of document.querySelectorAll("#service button")) button.disabled = running || busy;
}
$("defaults").onclick = () => ask("恢复默认设置？", "常规设置和性能设置将恢复为默认值", "恢复", async () => {
  Object.assign(config.settings.params, config.defaults);
  if (!windows) config.recorder = "mic";
  for (const fn of refill) fn();
  await saveNow();
  toast("已恢复默认设置");
});
$("erase").onclick = () => ask("清除所有数据？",
  windows ? "登录信息和所有设置将被清除，服务器上的模型不受影响"
    : "登录信息、所选应用和所有设置将被清除，应用将收到原声，服务器上的模型不受影响", "清除", change("清除中", async () => {
    clearTimeout(saving);
    await invoke("reset");
    config = await invoke("get_config");
    for (const fn of refill) fn();
    [server, online, stopped, failure, opened] = [null, null, false, "", null];
    forget();
    load();
    if (windows) await loadDevices();
    home("connect");
    toast("已清除");
  }));
$("service-restart").onclick = () => {
  const go = () => service("restart", "正在重启服务"), others = server?.clients?.used;
  if (others) ask("重启服务？", `${others} 个客户端正在使用，重启期间静音`, "重启", go); else go();
};
$("service-stop").onclick = () => {
  const others = server?.clients?.used;
  ask("停止服务？", others ? `${others} 个客户端正在使用，停止后变声将中断` : "仅停止变声服务，不会关闭服务器", "停止", () => service("stop", "正在停止服务"));
};
$("switch").onclick = () => {
  fillStored();
  $("connect-cancel").hidden = !windows; // 手机用返回
  // 手机上停止后应用保持静音
  change("停止中", async () => { if (running) await invoke("stop"); visit("connect"); })();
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
  const picked = await pick();
  if (picked) return send(picked);
  const files = await invoke("downloads");
  $("download-list").replaceChildren(...files.map((f) => pickRow(f, f.name, size(f.size), false, null)));
  popup($("downloads"));
});
/** 打开系统文件选择器。旧版管理器没有反应，此时返回 null。 */
let pickable = true;
const pick = () => new Promise((done) => {
  if (!pickable) return done(null);
  const input = $("picker"), wait = new AbortController();
  const timer = setTimeout(() => { wait.abort(); pickable = false; done(null); }, 1200);
  // 选择器打开时页面会失去焦点
  for (const [target, name] of [[window, "blur"], [document, "visibilitychange"]]) {
    target.addEventListener(name, () => { clearTimeout(timer); wait.abort(); }, { signal: wait.signal });
  }
  input.value = "";
  input.onchange = () => { clearTimeout(timer); wait.abort(); done([...input.files]); };
  input.click();
});
/** 把选中的文件发给后台程序，由后台上传到服务器。 */
async function send(files) {
  if (files.some((file) => !/\.(pth|index)$/i.test(file.name))) return toast("仅支持 .pth 和 .index");
  const url = await invoke("receive", { files: files.map((file) => file.name) });
  const sent = (async () => {
    for (const [n, file] of files.entries()) await fetch(`${url}/${n}`, { method: "POST", body: new Blob([file]) });
  })().catch(() => {}); // 失败原因由后台程序给出
  await follow();
  await sent;
}
$("up-cancel").onclick = act(() => invoke("upload_cancel"));
for (const button of document.querySelectorAll("[data-close]")) button.onclick = () => button.closest("dialog").close();

// ---- Windows ----

async function loadDevices() {
  const { inputs, outputs } = await invoke("get_devices");
  for (const [id, devices] of [["input", inputs], ["output", outputs]]) {
    const items = [["", t("系统默认")], ...devices.map((d) => [d.id, d.name])];
    select(id, items, config[id], (value) => { config[id] = value; save(); });
  }
}
if (windows) { $("reload").onclick = act(loadDevices); }

// ---- Android ----

let installed = null;
/** 应用列表读取完成前只显示数量。 */
const appNames = () => (!installed ? config.apps.length && t(`${config.apps.length} 个应用`)
  : config.apps.map((id) => installed.find((app) => app.id === id)?.name || id).join(english ? ", " : "、"));
function appIcon(id) {
  const picture = make("img", "", { src: `ksu://icon/${id}`, alt: "", loading: "lazy" });
  picture.onerror = () => picture.remove(); // 旧版管理器不支持
  return picture;
}
async function loadApps() {
  const found = await invoke("apps");
  if (!changed("installed", found)) return;
  installed = found;
  sortApps();
  listApps(); // 提前生成，打开页面时不卡顿
  render();
}
/** 已选的在前。 */
const { compare } = new Intl.Collator(english ? "en" : "zh");
function sortApps() {
  const rank = (app) => (config.apps.includes(app.id) ? 0 : 1);
  installed?.sort((a, b) => rank(a) - rank(b) || compare(a.name, b.name));
}
function listApps() {
  $("app-list").dataset.empty = t(installed ? "无匹配应用" : "正在读取");
  if (!installed) return;
  const word = $("search").value.trim().toLowerCase();
  const chosen = (app) => config.apps.includes(app.id);
  const found = installed.filter((app) => (chosen(app) || $("system").checked || !app.system)
    && (app.name + app.id).toLowerCase().includes(word));
  if (!changed("apps", found.map((app) => [app.id, chosen(app)]))) return;
  $("app-list").replaceChildren(...found.map((app) => {
    const row = pickRow(app, app.name, app.id, chosen(app), (event) => {
      config.apps = config.apps.filter((id) => id !== app.id);
      if (event.target.checked) config.apps.push(app.id);
      save(300);
    });
    row.querySelector("span").before(appIcon(app.id));
    return row;
  }));
}
if (!windows) {
  // 会恢复原声，需要确认
  $("quit").onclick = () => ask("恢复真实麦克风？", "所选应用将收到原声", "恢复", change("退出中", () => invoke("quit")));
  for (const entry of document.querySelectorAll("#entries button")) entry.onclick = () => {
    const name = entry.dataset.page;
    if (page !== "main") return; // 正在换页
    if (name === "apps") {
      $("search").value = "";
      sortApps();
      listApps();
    }
    const shown = visit(name);
    if (name === "apps") shown.then(act(loadApps)); // 可能刚安装了应用，动画结束后再读取
    $(`page-${name}`).scrollTop = 0;
    if (name === "voices") $("models").querySelector(":checked")?.scrollIntoView({ block: "center" });
  };
  $("search").oninput = $("system").onchange = listApps;
  refill.push(switches, recorders);
  $("recorder").onchange = (event) => {
    config.recorder = event.target.value;
    recorders();
    $("effects").scrollIntoView({ block: "nearest", behavior: calm.matches ? "auto" : "smooth" });
    save();
  };
  $("pinned").onchange = () => { config.notice = $("pinned").checked; save(); };
  $("logging").onchange = () => { config.silent = !$("logging").checked; save(); };
  $("clear-log").onclick = () => ask("清空日志？", "运行日志将被删除，已导出的文件保留", "清空", async () => {
    const last = Math.max(0, ...(server?.errors ?? []).map((e) => e.time));
    await invoke("clear_log", { last });
    config.cleared = Math.max(config.cleared, last);
    render();
    toast("已清空");
  });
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
  fillStored();
  buildSliders();
  refill.push(denoisers);
  denoisers();
  if (!windows) { switches(); recorders(); }
  load();
  await edges;
  document.body.style.visibility = "";
  show(config.address ? "main" : "connect", 0);
  poll();
  // 变声时由音频连接反映服务器状态
  if (!telling) setInterval(() => {
    if (config.address && page !== "connect" && !running && !uploading && !document.hidden) refresh();
  }, 5000);
  if (windows) await loadDevices();
  if (config.address) await refresh();
  if (!windows) { await loadApps(); await loadEffects(); }
  if (!now.upload) await next();
  if (now.upload?.active) await follow();
}
start().catch((error) => {
  document.body.style.visibility = "";
  say("bad", "后台程序没有响应", words(error));
});
