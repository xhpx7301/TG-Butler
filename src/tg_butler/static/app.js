"use strict";

let csrf = "";
let state = null;
let currentPage = "overview";
let currentRunsFilter = "all";
let currentSettingsTab = "runtime";
let runtimeLogsPayload = null;
let currentRuntimeModule = "all";
let currentRuntimeSubview = null;
let runtimeLevelFilter = "all";
let runtimeSearchQuery = "";
let runtimeAutoPoll = false;
let runtimeLogsPollTimer = null;
let lastSyncAt = null;
let loginCountdownTimer = null;
let loginExpiresAt = 0;

const dirtyPages = { groups: false, checkins: false };
const aiModelsMem = new Map();
let currentLookupView = null;
let backupsLoaded = false;
let cacheStatsLoaded = false;

/* Workbench Draft State */
let draftGroups = [];
let selectedGroupIdx = -1;
let groupStatusFilter = "all";
let groupSearchQuery = "";

let draftCheckins = [];
let selectedCheckinIdx = -1;
let checkinSearchQuery = "";

const $ = (id) => document.getElementById(id);

const VALID_PAGES = new Set([
  "overview",
  "logs",
  "groups",
  "checkins",
  "nodeseek",
  "summary",
  "media",
  "telegram",
  "lookup",
  "settings",
]);

const PAGE_TITLES = {
  overview: "运行概览",
  logs: "运行日志与状态",
  groups: "监控群组",
  checkins: "定时签到",
  nodeseek: "NodeSeek",
  summary: "日报与 AI",
  media: "媒体与 Emby",
  telegram: "Telegram 账号",
  lookup: "群组与 ID 库",
  settings: "系统设置",
};

const PAGE_SUMMARIES = {
  overview: "服务状态、配置就绪度与最近执行记录",
  logs: "全功能模块实时健康状态、活跃任务与统一运行日志中心",
  groups: "在工作台内直接选取群组、群成员或解析 @用户名",
  checkins: "管理每日定时签到命令、时间与回复确认",
  nodeseek: "管理论坛账号、每日签到时间和签到结果",
  summary: "配置每日群聊摘要、AI 模型缓存与测试发送",
  media: "管理 TG 视频自动下载、专属媒体机器人与 Emby 暂存目录",
  telegram: "管理多账号 Telethon 会话、应用凭据与历史消息导入",
  lookup: "集中浏览群组、读取成员与解析公开链接",
  settings: "管理运行参数、通知机器人、备份恢复与缓存",
};

const RUN_KIND_LABELS = {
  checkin: "定时签到",
  summary: "每日日报",
};

const RUN_STATUS_META = {
  confirmed: { label: "已确认成功", tone: "ok" },
  ok: { label: "已完成", tone: "ok" },
  sent: { label: "已发送", tone: "info" },
  claimed: { label: "执行中", tone: "info" },
  timeout: { label: "等待超时", tone: "warn" },
  uncertain: { label: "结果未确认", tone: "warn" },
  rejected: { label: "收到失败回复", tone: "err" },
  error: { label: "执行失败", tone: "err" },
};

const STORAGE_KEYS = {
  theme: "tg_butler_theme",
  accounts: "tg_butler_selected_accounts",
  lookup: "tg_butler_lookup_cache_v1",
  aiModels: "tg_butler_ai_models_v1",
  entityDir: "tg_butler_entity_dir_v1",
};

const SVG_NS = "http://www.w3.org/2000/svg";

function createSvg(paths, className = "") {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  if (className) svg.setAttribute("class", className);
  for (const spec of paths) {
    const el = document.createElementNS(SVG_NS, spec.tag || "path");
    for (const [k, v] of Object.entries(spec)) {
      if (k !== "tag") el.setAttribute(k, String(v));
    }
    svg.append(el);
  }
  return svg;
}

const ICONS = {
  sun: [
    { tag: "circle", cx: 12, cy: 12, r: 4 },
    { d: "M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41" },
  ],
  moon: [{ d: "M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z" }],
  eye: [
    { d: "M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z" },
    { tag: "circle", cx: 12, cy: 12, r: 3 },
  ],
  eyeOff: [
    { d: "M17.94 17.94A10.94 10.94 0 0 1 12 19c-6.5 0-10-7-10-7a21.8 21.8 0 0 1 5.06-5.94" },
    { d: "M9.9 4.24A10.9 10.9 0 0 1 12 5c6.5 0 10 7 10 7a21.8 21.8 0 0 1-3.17 4.35" },
    { d: "M1 1l22 22" },
  ],
  checkCircle: [
    { tag: "circle", cx: 12, cy: 12, r: 9 },
    { d: "m9 12 2 2 4-4" },
  ],
  alertCircle: [
    { tag: "circle", cx: 12, cy: 12, r: 9 },
    { d: "M12 8v4M12 16h.01" },
  ],
  infoCircle: [
    { tag: "circle", cx: 12, cy: 12, r: 9 },
    { d: "M12 16v-4M12 8h.01" },
  ],
  close: [{ d: "m6 6 12 12M18 6 6 18" }],
};

/* ---------- Theme ---------- */
function getInitialTheme() {
  try {
    const saved = localStorage.getItem(STORAGE_KEYS.theme);
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    /* ignore */
  }
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  const label = theme === "dark" ? "切换到浅色主题" : "切换到深色主题";
  for (const id of ["theme-toggle", "login-theme-toggle"]) {
    const btn = $(id);
    if (!btn) continue;
    btn.replaceChildren(createSvg(theme === "dark" ? ICONS.sun : ICONS.moon));
    btn.title = label;
    btn.setAttribute("aria-label", label);
  }
}

function toggleTheme() {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(next);
  try {
    localStorage.setItem(STORAGE_KEYS.theme, next);
  } catch {
    /* ignore */
  }
}

applyTheme(getInitialTheme());
$("theme-toggle")?.addEventListener("click", toggleTheme);
$("login-theme-toggle")?.addEventListener("click", toggleTheme);

/* ---------- Password Visibility ---------- */
function initPasswordToggles(root = document) {
  for (const btn of root.querySelectorAll("[data-password-toggle]")) {
    if (btn.dataset.bound === "1") continue;
    btn.dataset.bound = "1";
    const input = btn.parentElement.querySelector("input");
    const sync = () => {
      const visible = input.type === "text";
      btn.replaceChildren(createSvg(visible ? ICONS.eyeOff : ICONS.eye));
      btn.setAttribute("aria-label", visible ? "隐藏密码" : "显示密码");
      btn.title = visible ? "隐藏输入" : "显示输入";
    };
    btn.addEventListener("click", () => {
      input.type = input.type === "password" ? "text" : "password";
      sync();
      input.focus();
    });
    sync();
  }
}
initPasswordToggles();

/* ---------- Session Storage & Entity Directory ---------- */
function readSessionJson(key, fallback) {
  try {
    const raw = sessionStorage.getItem(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
}

function writeSessionJson(key, value) {
  try {
    sessionStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* ignore */
  }
}

let entityDirCache = readSessionJson(STORAGE_KEYS.entityDir, {});

function indexEntities(accountId, kind, items) {
  if (!Array.isArray(items) || !items.length) return;
  const acc = accountId || "default";
  let changed = false;
  for (const item of items) {
    if (!item || item.error || item.id === undefined || item.id === null) continue;
    const idStr = String(item.id);
    const key = `${acc}:${kind}:${idStr}`;
    entityDirCache[key] = {
      id: item.id,
      name: item.name || "",
      username: item.username || "",
      kind,
    };
    changed = true;
  }
  if (changed) writeSessionJson(STORAGE_KEYS.entityDir, entityDirCache);
}

function lookupEntity(accountId, kind, id) {
  const idStr = String(id).trim();
  if (!idStr) return null;
  const acc = accountId || "default";
  const direct = entityDirCache[`${acc}:${kind}:${idStr}`];
  if (direct) return direct;
  const prefix = `:${kind}:${idStr}`;
  for (const [k, v] of Object.entries(entityDirCache)) {
    if (k.endsWith(prefix)) return v;
  }
  return null;
}

function getLookupStore() {
  return readSessionJson(STORAGE_KEYS.lookup, {});
}

function saveLookupEntry(accountId, mode, entry) {
  const store = getLookupStore();
  store[accountId] = store[accountId] || {};
  store[accountId][mode] = entry;
  writeSessionJson(STORAGE_KEYS.lookup, store);
  if (mode === "dialogs") indexEntities(accountId, "group", entry.items || []);
  else if (mode.startsWith("members:")) indexEntities(accountId, "user", entry.items || []);
}

function getLookupEntry(accountId, mode) {
  const store = getLookupStore();
  return store[accountId]?.[mode] || null;
}

function clearBrowserCaches() {
  aiModelsMem.clear();
  currentLookupView = null;
  entityDirCache = {};
  try {
    sessionStorage.removeItem(STORAGE_KEYS.lookup);
    sessionStorage.removeItem(STORAGE_KEYS.aiModels);
    sessionStorage.removeItem(STORAGE_KEYS.entityDir);
  } catch {
    /* ignore */
  }
  if ($("lookup-results-panel")) $("lookup-results-panel").hidden = true;
  if ($("lookup-cache-badge")) $("lookup-cache-badge").hidden = true;
  if ($("ai-models-cache-badge")) $("ai-models-cache-badge").hidden = true;
}

/* ---------- Toast ---------- */
function toast(message, variant = "info") {
  const type = variant === true ? "error" : variant === false ? "info" : variant;
  const stack = $("toast-stack");
  const item = document.createElement("div");
  item.className = `toast-item${type === "error" ? " is-error" : type === "success" ? " is-success" : ""}`;
  item.setAttribute("role", type === "error" ? "alert" : "status");

  const iconDef =
    type === "error" ? ICONS.alertCircle : type === "success" ? ICONS.checkCircle : ICONS.infoCircle;
  const text = document.createElement("div");
  text.className = "toast-text";
  text.textContent = message;

  const close = document.createElement("button");
  close.type = "button";
  close.className = "toast-close";
  close.setAttribute("aria-label", "关闭提示");
  close.append(createSvg(ICONS.close));

  const dismiss = () => {
    clearTimeout(timer);
    item.remove();
  };
  close.addEventListener("click", dismiss);

  item.append(createSvg(iconDef, "toast-icon"), text, close);
  stack.append(item);
  while (stack.children.length > 4) {
    stack.firstElementChild.remove();
  }
  const timer = window.setTimeout(dismiss, type === "error" ? 9000 : 5000);
}

/* ---------- Accessible Modal ---------- */
let activeModalResolver = null;
let previousFocus = null;

function closeModal(value) {
  const backdrop = $("modal-backdrop");
  if (backdrop.hidden) return;
  backdrop.hidden = true;
  $("modal-dialog").classList.remove("is-picker", "is-wide");
  $("modal-body").replaceChildren();
  $("modal-footer").replaceChildren();
  const resolver = activeModalResolver;
  activeModalResolver = null;
  if (previousFocus && typeof previousFocus.focus === "function") {
    previousFocus.focus();
  }
  previousFocus = null;
  if (resolver) resolver(value);
}

$("modal-close").addEventListener("click", () => closeModal(null));
$("modal-backdrop").addEventListener("click", (event) => {
  if (event.target === $("modal-backdrop")) closeModal(null);
});

function openModal({
  title,
  bodyNodes,
  confirmText = "确认",
  cancelText = "取消",
  danger = false,
  wide = false,
  extraWide = false,
  hideFooter = false,
  onConfirm,
}) {
  previousFocus = document.activeElement;
  $("modal-title").textContent = title;
  $("modal-dialog").classList.toggle("is-picker", Boolean(wide));
  $("modal-dialog").classList.toggle("is-wide", Boolean(extraWide));
  const body = $("modal-body");
  body.replaceChildren(...bodyNodes);
  const footer = $("modal-footer");
  footer.replaceChildren();
  footer.hidden = Boolean(hideFooter);

  return new Promise((resolve) => {
    activeModalResolver = resolve;
    if (!hideFooter) {
      const cancelBtn = document.createElement("button");
      cancelBtn.type = "button";
      cancelBtn.className = "btn-secondary";
      cancelBtn.textContent = cancelText;
      cancelBtn.addEventListener("click", () => closeModal(null));

      const confirmBtn = document.createElement("button");
      confirmBtn.type = "button";
      confirmBtn.id = "modal-confirm-btn";
      confirmBtn.className = danger ? "btn-danger" : "btn-primary";
      confirmBtn.textContent = confirmText;
      confirmBtn.addEventListener("click", () => {
        const value = onConfirm ? onConfirm() : true;
        if (value === undefined) return;
        closeModal(value);
      });

      footer.append(cancelBtn, confirmBtn);
    }
    $("modal-backdrop").hidden = false;
    const focusable = body.querySelector("input, select") || footer.querySelector("#modal-confirm-btn");
    focusable?.focus();
  });
}

function modalConfirm(title, message, { confirmText = "确认继续", danger = false } = {}) {
  const p = document.createElement("p");
  p.textContent = message;
  return openModal({ title, bodyNodes: [p], confirmText, danger }).then((res) => Boolean(res));
}

function modalPrompt(title, labelText, { defaultValue = "", placeholder = "", confirmText = "确定" } = {}) {
  const label = document.createElement("label");
  label.textContent = labelText;
  const input = document.createElement("input");
  input.value = defaultValue;
  input.placeholder = placeholder;
  label.append(input);

  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      const val = input.value.trim();
      if (val) closeModal(val);
    }
  });

  return openModal({
    title,
    bodyNodes: [label],
    confirmText,
    onConfirm: () => {
      const val = input.value.trim();
      if (!val) {
        toast("请填写内容", "error");
        input.focus();
        return undefined;
      }
      return val;
    },
  });
}

function modalPickGroupForUser(userItem) {
  if (!draftGroups.length) {
    toast("还没有监控群组，请先添加监控群组。", "error");
    return Promise.resolve(null);
  }
  const desc = document.createElement("p");
  desc.textContent = `将用户「${userItem.name || userItem.id}」（ID: ${userItem.id}）添加到哪个监控群组的关注列表？`;
  const label = document.createElement("label");
  label.textContent = "选择监控群组";
  const select = document.createElement("select");
  draftGroups.forEach((g, idx) => {
    const opt = document.createElement("option");
    opt.value = String(idx);
    opt.textContent = `${g.name || "未命名群组"} (${g.id || "未填 ID"})`;
    select.append(opt);
  });
  label.append(select);
  return openModal({
    title: "添加到群组关注用户",
    bodyNodes: [desc, label],
    confirmText: "添加关注",
    onConfirm: () => Number(select.value),
  });
}

/* ---------- Network / API ---------- */
async function apiWithMeta(path, data) {
  const response = await fetch("/api/" + path, {
    method: data === undefined ? "GET" : "POST",
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: data === undefined ? undefined : JSON.stringify(data),
  });
  let result = {};
  try {
    result = await response.json();
  } catch {
    result = { error: `服务器返回异常状态 (${response.status})` };
  }
  if (!response.ok) {
    if (response.status === 401 && path !== "login") showLogin();
    throw Error(result.error || "请求失败");
  }
  const cacheHeader = response.headers.get("X-Cache");
  const cacheAtRaw = response.headers.get("X-Cache-At");
  return {
    data: result,
    cache: cacheHeader || null,
    cachedAt: cacheAtRaw ? Number(cacheAtRaw) * 1000 : null,
  };
}

async function api(path, data) {
  const { data: result } = await apiWithMeta(path, data);
  return result;
}

/* ---------- Helpers ---------- */
function formatTime(ts) {
  if (!ts) return "";
  try {
    return new Date(ts).toLocaleTimeString(undefined, { hour12: false });
  } catch {
    return "";
  }
}

function formatBytes(value) {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(0)} KB`;
  return `${(value / 1024 / 1024).toFixed(1)} MB`;
}

async function copyText(text, label = "内容") {
  try {
    await navigator.clipboard.writeText(String(text));
    toast(`已复制${label}：${text}`, "success");
  } catch {
    const area = document.createElement("textarea");
    area.value = String(text);
    area.className = "state-input";
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
    toast(`已复制${label}：${text}`, "success");
  }
}

function fields(form) {
  return Object.fromEntries(new FormData(form));
}

function integer(value, label) {
  if (!/^-?\d+$/.test(String(value).trim())) throw Error(`${label}需要填写整数`);
  const result = Number(String(value).trim());
  if (!Number.isSafeInteger(result)) throw Error(`${label}超出支持范围`);
  return result;
}

function parseIntList(raw, label) {
  const items = String(raw || "")
    .replaceAll("，", ",")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean)
    .map((s) => integer(s, label));
  return [...new Set(items)];
}

function parseStringList(raw) {
  return String(raw || "")
    .replaceAll("，", ",")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function accountNameById(accountId) {
  const accounts = state?.config?.accounts || [{ id: "default", name: "默认账号" }];
  return accounts.find((a) => a.id === (accountId || "default"))?.name || accountId || "默认账号";
}

function getAccounts() {
  return state?.config?.accounts || [{ id: "default", name: "默认账号" }];
}

function setCachePill(el, cacheStatus, cachedAt) {
  if (!el) return;
  if (!cacheStatus && !cachedAt) {
    el.hidden = true;
    return;
  }
  const timeText = cachedAt ? ` · ${formatTime(cachedAt)}` : "";
  if (cacheStatus === "HIT") {
    el.textContent = `来自缓存${timeText}`;
    el.classList.remove("is-live");
  } else {
    el.textContent = `实时拉取${timeText}`;
    el.classList.add("is-live");
  }
  el.hidden = false;
}

/* ---------- Switch Toggle Helpers ---------- */
function syncStateToggle(input) {
  const key = input.name || input.dataset.key;
  const button = input.parentElement?.querySelector(`[data-toggle-for="${key}"]`);
  if (!button) return;
  const active = input.checked;
  button.setAttribute("aria-checked", String(active));
  button.classList.toggle("is-active", active);
  const labelNode = button.querySelector(".switch-label");
  if (labelNode) labelNode.textContent = active ? "已启用" : "已停用";
}

function addStateToggle(input) {
  if (input.dataset.enhanced === "1") {
    syncStateToggle(input);
    return;
  }
  input.dataset.enhanced = "1";
  const button = document.createElement("button");
  button.type = "button";
  button.className = "state-toggle";
  button.dataset.toggleFor = input.name || input.dataset.key;
  button.setAttribute("role", "switch");
  button.setAttribute("aria-label", input.closest("label")?.textContent?.trim() || "切换状态");

  const track = document.createElement("span");
  track.className = "switch-track";
  const thumb = document.createElement("span");
  thumb.className = "switch-thumb";
  track.append(thumb);

  const labelSpan = document.createElement("span");
  labelSpan.className = "switch-label";

  button.append(track, labelSpan);
  input.insertAdjacentElement("afterend", button);
  input.classList.add("state-input");

  button.addEventListener("click", () => {
    input.checked = !input.checked;
    syncStateToggle(input);
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });
  syncStateToggle(input);
  return button;
}

function makeSwitchLabel(text, checked, key, help = "") {
  const label = document.createElement("label");
  label.className = "check";
  const span = document.createElement("span");
  span.textContent = text;
  const input = document.createElement("input");
  input.type = "checkbox";
  input.dataset.key = key;
  input.checked = Boolean(checked);
  label.append(span, input);
  addStateToggle(input);
  if (help) {
    const small = document.createElement("small");
    small.textContent = help;
    label.append(small);
  }
  return { label, input };
}

function fill(id, data) {
  const form = $(id);
  if (!form) return;
  for (const [key, value] of Object.entries(data)) {
    const field = form.elements.namedItem(key);
    if (!field) continue;
    if (field.type === "checkbox") {
      field.checked = Boolean(value);
      syncStateToggle(field);
    } else {
      field.value = value ?? "";
    }
  }
}

function bindForm(id, handler) {
  const form = $(id);
  if (!form) return;
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const buttons = [...form.querySelectorAll('button:not([data-password-toggle])')];
    buttons.forEach((b) => (b.disabled = true));
    try {
      await handler(fields(form), form);
    } catch (error) {
      toast(error.message, "error");
    } finally {
      buttons.forEach((b) => (b.disabled = false));
    }
  });
}

async function withLoading(button, fn) {
  button.disabled = true;
  try {
    return await fn();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
  }
}

function bindButton(id, handler) {
  const button = $(id);
  if (!button) return;
  button.addEventListener("click", () => withLoading(button, () => handler(button)));
}

/* ---------- Navigation & Mobile Drawer ---------- */
const mobileNavigation = window.matchMedia("(max-width:760px)");

function setMenuOpen(open, restoreFocus = true) {
  const sidebar = $("sidebar");
  const mobile = mobileNavigation.matches;
  open = mobile && open;
  const wasOpen = document.body.classList.contains("menu-open");
  document.body.classList.toggle("menu-open", open);
  $("menu-toggle").setAttribute("aria-expanded", String(open));
  $("nav-backdrop").hidden = !open;
  $("main-content").inert = open;
  sidebar.inert = mobile && !open;
  if (mobile) sidebar.setAttribute("aria-hidden", String(!open));
  else sidebar.removeAttribute("aria-hidden");
  if (open) {
    sidebar.setAttribute("role", "dialog");
    sidebar.setAttribute("aria-modal", "true");
    $("menu-close").focus();
  } else {
    sidebar.removeAttribute("role");
    sidebar.removeAttribute("aria-modal");
    if (wasOpen && restoreFocus && mobile) $("menu-toggle").focus();
  }
}

$("menu-toggle").addEventListener("click", () => setMenuOpen(true));
$("menu-close").addEventListener("click", () => setMenuOpen(false));
$("nav-backdrop").addEventListener("click", () => setMenuOpen(false));
mobileNavigation.addEventListener("change", () => setMenuOpen(false, false));
setMenuOpen(false, false);

function showLogin() {
  setMenuOpen(false, false);
  closeModal(null);
  closeNodeSeekEditor();
  stopRuntimeLogsPoll();
  $("dirty-bar").hidden = true;
  $("login").hidden = false;
  $("dashboard").hidden = true;
}

function syncDirtyBar() {
  const bar = $("dirty-bar");
  const isDirty = (currentPage === "groups" && dirtyPages.groups) || (currentPage === "checkins" && dirtyPages.checkins);
  bar.hidden = !isDirty;
  if (isDirty) {
    $("dirty-message").textContent =
      currentPage === "groups" ? "监控群组有未保存的更改" : "定时签到任务有未保存的更改";
  }
}

function markDirty(page, dirty = true) {
  if (page in dirtyPages) {
    dirtyPages[page] = dirty;
    syncDirtyBar();
  }
}

function navigate(page, { pushHash = true } = {}) {
  if (!VALID_PAGES.has(page)) page = "overview";
  currentPage = page;
  document.querySelectorAll("[data-section]").forEach((s) => {
    s.hidden = s.dataset.section !== page;
  });
  document.querySelectorAll("[data-page]").forEach((b) => {
    const selected = b.dataset.page === page;
    b.classList.toggle("selected", selected);
    if (b.closest("nav")) {
      if (selected) b.setAttribute("aria-current", "page");
      else b.removeAttribute("aria-current");
    }
  });
  $("page-title").textContent = PAGE_TITLES[page];
  $("page-summary").textContent = PAGE_SUMMARIES[page] || "";
  setMenuOpen(false);
  syncDirtyBar();

  if (pushHash && location.hash !== `#${page}`) {
    history.replaceState(null, "", `#${page}`);
  }
  if (mobileNavigation.matches) window.scrollTo({ top: 0, behavior: "instant" });

  if (page === "settings" && state) {
    if (!backupsLoaded) loadBackups().catch(() => {});
    if (!cacheStatsLoaded) loadCacheStats().catch(() => {});
  }
  if (page === "lookup" && state) {
    restoreLookupForSelectedAccount();
  }
  if (page === "nodeseek" && state) {
    loadNodeSeek().catch((error) => toast(error.message, "error"));
  } else {
    closeNodeSeekEditor();
  }
  if (page === "logs" && state) {
    loadRuntimeLogs().catch((error) => toast(error.message, "error"));
  } else if (page === "media" && state) {
    loadDriveRules().catch(() => {});
    loadMediaHealthSummary().catch(() => {});
  } else {
    stopRuntimeLogsPoll();
  }
}

function parseHashTarget(rawHash) {
  const cleaned = String(rawHash || "").replace(/^#/, "");
  if (cleaned.startsWith("logs/")) {
    const mod = cleaned.slice("logs/".length).trim();
    return { page: "logs", module: mod || "all" };
  }
  return { page: VALID_PAGES.has(cleaned) ? cleaned : "overview", module: null };
}

window.addEventListener("hashchange", () => {
  const target = parseHashTarget(location.hash);
  if (target.module) {
    currentRuntimeModule = target.module;
    currentRuntimeSubview = null;
  }
  if (VALID_PAGES.has(target.page) && !$("dashboard").hidden) {
    if (target.page !== currentPage) {
      navigate(target.page, { pushHash: false });
    } else if (target.page === "logs") {
      renderRuntimeLogsCenter();
    }
  }
});

document.addEventListener("keydown", (event) => {
  if (!$("modal-backdrop").hidden && event.key === "Escape") {
    event.preventDefault();
    closeModal(null);
    return;
  }
  if (document.body.classList.contains("menu-open")) {
    if (event.key === "Escape") {
      event.preventDefault();
      setMenuOpen(false);
      return;
    }
    if (event.key === "Tab") {
      const controls = [...$("sidebar").querySelectorAll("a[href],button:not(:disabled)")].filter(
        (el) => el.getClientRects().length
      );
      const first = controls[0];
      const last = controls[controls.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault();
        last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault();
        first.focus();
      }
      return;
    }
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s" && !$("dashboard").hidden) {
    if (currentPage === "groups" && dirtyPages.groups) {
      event.preventDefault();
      $("save-groups").click();
    } else if (currentPage === "checkins" && dirtyPages.checkins) {
      event.preventDefault();
      $("save-checkins").click();
    } else if (currentPage === "summary") {
      event.preventDefault();
      $("summary-form").requestSubmit();
    } else if (currentPage === "media") {
      event.preventDefault();
      $("media-download-form").requestSubmit();
    }
  }
});

/* ---------- Inline Entity Pickers (Group Picker & Member Picker) ---------- */
async function fetchDialogsData(accountId, refresh = false) {
  if (!refresh) {
    const cached = getLookupEntry(accountId, "dialogs");
    if (cached?.items) {
      return { items: cached.items, cache: cached.cache || "HIT", cachedAt: cached.cachedAt };
    }
  }
  const { data, cache, cachedAt } = await apiWithMeta("telegram/dialogs", {
    account_id: accountId,
    refresh,
  });
  const items = data.items || [];
  const entry = {
    mode: "dialogs",
    itemKind: "group",
    accountId,
    title: "账号已加入的群组 / 频道",
    items,
    cache: cache || "MISS",
    cachedAt: cachedAt || Date.now(),
  };
  saveLookupEntry(accountId, "dialogs", entry);
  return { items, cache: entry.cache, cachedAt: entry.cachedAt };
}

async function fetchMembersData(accountId, chatId, refresh = false) {
  const numId = integer(chatId, "群组 ID");
  if (!refresh) {
    const cached = getLookupEntry(accountId, `members:${numId}`);
    if (cached?.items) {
      return { items: cached.items, cache: cached.cache || "HIT", cachedAt: cached.cachedAt };
    }
  }
  const { data, cache, cachedAt } = await apiWithMeta("telegram/members", {
    account_id: accountId,
    chat_id: numId,
    refresh,
  });
  const items = data.items || [];
  const entry = {
    mode: "members",
    itemKind: "user",
    accountId,
    chatId: numId,
    title: `群组 ${numId} 的成员列表（前 200 位）`,
    items,
    cache: cache || "MISS",
    cachedAt: cachedAt || Date.now(),
  };
  saveLookupEntry(accountId, `members:${numId}`, entry);
  return { items, cache: entry.cache, cachedAt: entry.cachedAt };
}

/**
 * Reusable Group Picker Modal
 * mode: "single" -> clicking an item resolves immediately with { accountId, item }
 * mode: "multi"  -> checkboxes + confirm button resolves with { accountId, items }
 */
function openGroupPicker({
  accountId = "default",
  mode = "single",
  initialSelectedIds = [],
  existingGroupIds = [],
  allowAccountSwitch = true,
  title = "选择群组 / 频道",
  confirmLabel = "添加所选",
}) {
  let activeAccountId = accountId || "default";
  let activeTab = "dialogs";
  let loadedItems = [];
  const selectedMap = new Map();
  for (const id of initialSelectedIds) {
    const known = lookupEntity(activeAccountId, "group", id);
    selectedMap.set(String(id), known || { id: Number(id) || id, name: "" });
  }
  const existingSet = new Set(existingGroupIds.map((x) => String(x)));

  const wrap = document.createElement("div");
  wrap.className = "form-stack";

  // Top bar: account selector + mode tabs + cache pill
  const topBar = document.createElement("div");
  topBar.className = "picker-top-bar";

  const tabBar = document.createElement("div");
  tabBar.className = "segmented";
  const btnTabDialogs = document.createElement("button");
  btnTabDialogs.type = "button";
  btnTabDialogs.className = "is-active";
  btnTabDialogs.textContent = "已加入群组";
  const btnTabResolve = document.createElement("button");
  btnTabResolve.type = "button";
  btnTabResolve.textContent = "链接 / @用户名";
  tabBar.append(btnTabDialogs, btnTabResolve);

  const accWrap = document.createElement("div");
  accWrap.className = "picker-account-wrap";
  const accSel = document.createElement("select");
  for (const acc of getAccounts()) {
    const opt = document.createElement("option");
    opt.value = acc.id;
    opt.textContent = acc.name;
    accSel.append(opt);
  }
  accSel.value = activeAccountId;
  accSel.disabled = !allowAccountSwitch;

  const cacheBadge = document.createElement("span");
  cacheBadge.className = "cache-pill";
  cacheBadge.hidden = true;
  accWrap.append(accSel, cacheBadge);
  topBar.append(tabBar, accWrap);

  // Dialogs pane
  const dialogsPane = document.createElement("div");
  dialogsPane.className = "form-stack";

  const searchRow = document.createElement("div");
  searchRow.className = "picker-search-row";
  const searchInput = document.createElement("input");
  searchInput.type = "search";
  searchInput.placeholder = "搜索群名称或数字 ID…";
  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "btn-secondary btn-sm";
  refreshBtn.textContent = "实时刷新";
  searchRow.append(searchInput, refreshBtn);

  const listEl = document.createElement("div");
  listEl.className = "picker-list";
  dialogsPane.append(searchRow, listEl);

  // Resolve pane
  const resolvePane = document.createElement("div");
  resolvePane.className = "picker-resolve-box";
  resolvePane.hidden = true;
  const resolveLabel = document.createElement("label");
  resolveLabel.textContent = "公开群组链接或 @用户名";
  const resolveRow = document.createElement("div");
  resolveRow.className = "field-action";
  const resolveInput = document.createElement("input");
  resolveInput.placeholder = "https://t.me/example 或 @example";
  const resolveBtn = document.createElement("button");
  resolveBtn.type = "button";
  resolveBtn.className = "btn-primary btn-sm";
  resolveBtn.textContent = "解析群组";
  resolveRow.append(resolveInput, resolveBtn);
  resolveLabel.append(resolveRow);
  const resolveHint = document.createElement("small");
  resolveHint.textContent = "私密邀请链接（+xxx）无法直接解析，请先在 Telegram 加入该群后再在「已加入群组」中选取。";
  const resolveResultBox = document.createElement("div");
  resolveResultBox.hidden = true;
  resolvePane.append(resolveLabel, resolveHint, resolveResultBox);

  wrap.append(topBar, dialogsPane, resolvePane);

  const syncConfirmText = () => {
    const confirmBtn = $("modal-confirm-btn");
    if (confirmBtn && mode === "multi") {
      confirmBtn.textContent = `${confirmLabel} (${selectedMap.size})`;
    }
  };

  const renderDialogsList = () => {
    const q = searchInput.value.trim().toLowerCase();
    const filtered = loadedItems.filter((item) => {
      if (!q) return true;
      return `${item.name || ""} ${item.id}`.toLowerCase().includes(q);
    });
    listEl.replaceChildren();
    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = q ? "没有匹配的群组。" : "该账号暂无已加入的群组或频道。";
      listEl.append(empty);
      return;
    }
    for (const item of filtered) {
      const idStr = String(item.id);
      const isSelected = selectedMap.has(idStr);
      const isExisting = existingSet.has(idStr);
      const row = document.createElement("div");
      row.className = `picker-row${isSelected ? " is-selected" : ""}`;

      if (mode === "multi") {
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = isSelected;
        row.append(cb);
      }

      const main = document.createElement("div");
      main.className = "picker-row-main";
      const rowTitle = document.createElement("div");
      rowTitle.className = "picker-row-title";
      const nameSpan = document.createElement("span");
      nameSpan.textContent = item.name || "（无名称群组）";
      rowTitle.append(nameSpan);
      if (isExisting) {
        const tag = document.createElement("span");
        tag.className = "badge-chip ok";
        tag.textContent = "已添加";
        rowTitle.append(tag);
      }
      const sub = document.createElement("div");
      sub.className = "picker-row-sub";
      const idChip = document.createElement("span");
      idChip.className = "mono-id";
      idChip.textContent = idStr;
      sub.append(idChip);
      main.append(rowTitle, sub);
      row.append(main);

      if (mode === "single") {
        const pickTag = document.createElement("span");
        pickTag.className = "btn-soft btn-xs";
        pickTag.textContent = "选择";
        row.append(pickTag);
        row.addEventListener("click", () => {
          closeModal({ accountId: activeAccountId, item });
        });
      } else {
        row.addEventListener("click", (e) => {
          const cb = row.querySelector("input[type=checkbox]");
          if (e.target !== cb) cb.checked = !cb.checked;
          if (cb.checked) selectedMap.set(idStr, item);
          else selectedMap.delete(idStr);
          row.classList.toggle("is-selected", cb.checked);
          syncConfirmText();
        });
      }
      listEl.append(row);
    }
  };

  const loadDialogs = async (refresh = false) => {
    refreshBtn.disabled = true;
    listEl.replaceChildren(
      Object.assign(document.createElement("div"), {
        className: "empty-state",
        textContent: refresh ? "正在连接 Telegram 刷新群组列表…" : "正在读取群组列表…",
      })
    );
    try {
      const res = await fetchDialogsData(activeAccountId, refresh);
      loadedItems = res.items;
      setCachePill(cacheBadge, res.cache, res.cachedAt);
      renderDialogsList();
    } catch (error) {
      listEl.replaceChildren(
        Object.assign(document.createElement("div"), {
          className: "empty-state",
          textContent: error.message || "读取失败，请先确认账号已登录且应用凭据已保存。",
        })
      );
    } finally {
      refreshBtn.disabled = false;
    }
  };

  btnTabDialogs.addEventListener("click", () => {
    activeTab = "dialogs";
    btnTabDialogs.classList.add("is-active");
    btnTabResolve.classList.remove("is-active");
    dialogsPane.hidden = false;
    resolvePane.hidden = true;
  });

  btnTabResolve.addEventListener("click", () => {
    activeTab = "resolve";
    btnTabResolve.classList.add("is-active");
    btnTabDialogs.classList.remove("is-active");
    dialogsPane.hidden = true;
    resolvePane.hidden = false;
    resolveInput.focus();
  });

  accSel.addEventListener("change", () => {
    activeAccountId = accSel.value || "default";
    if (activeTab === "dialogs") loadDialogs(false);
  });

  searchInput.addEventListener("input", renderDialogsList);
  refreshBtn.addEventListener("click", () => loadDialogs(true));

  const runResolve = async () => {
    const ref = resolveInput.value.trim();
    if (!ref) return;
    resolveBtn.disabled = true;
    try {
      const { data: result, cache } = await apiWithMeta("telegram/resolve", {
        account_id: activeAccountId,
        kind: "group",
        reference: ref,
      });
      indexEntities(activeAccountId, "group", [result]);
      resolveResultBox.hidden = false;
      resolveResultBox.className = "picker-resolve-result";
      const info = document.createElement("div");
      const b = document.createElement("strong");
      b.textContent = result.name || "（无名称群组）";
      const meta = document.createElement("small");
      meta.textContent = `${result.id}${result.username ? ` · @${result.username}` : ""}${cache === "HIT" ? " · 来自缓存" : ""}`;
      info.append(b, meta);

      const useBtn = document.createElement("button");
      useBtn.type = "button";
      useBtn.className = "btn-primary btn-sm";
      useBtn.textContent = mode === "single" ? "使用此群组" : "加入已选";
      useBtn.addEventListener("click", () => {
        if (mode === "single") {
          closeModal({ accountId: activeAccountId, item: result });
        } else {
          selectedMap.set(String(result.id), result);
          syncConfirmText();
          toast(`已将「${result.name || result.id}」加入待添加列表`, "success");
        }
      });
      resolveResultBox.replaceChildren(info, useBtn);
    } catch (error) {
      toast(error.message, "error");
    } finally {
      resolveBtn.disabled = false;
    }
  };
  resolveBtn.addEventListener("click", runResolve);
  resolveInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      runResolve();
    }
  });

  const promise = openModal({
    title,
    bodyNodes: [wrap],
    wide: true,
    hideFooter: mode === "single",
    confirmText: `${confirmLabel} (${selectedMap.size})`,
    onConfirm: () => ({
      accountId: activeAccountId,
      items: [...selectedMap.values()],
    }),
  });
  loadDialogs(false);
  return promise;
}

/**
 * Reusable Member Picker Modal
 * mode: "multi" -> checkboxes for watch_users; "single" -> 1-click pick for responder_id
 */
function openMemberPicker({
  accountId = "default",
  chatId = "",
  mode = "multi",
  existingIds = [],
  title = "从群成员选取",
  confirmLabel = "添加所选成员",
}) {
  const activeAccountId = accountId || "default";
  const hasValidChatId = /^-?\d+$/.test(String(chatId || "").trim());
  let activeTab = hasValidChatId ? "members" : "resolve";
  let loadedItems = [];
  const selectedMap = new Map();
  const existingSet = new Set(existingIds.map((x) => String(x)));

  const wrap = document.createElement("div");
  wrap.className = "form-stack";

  const topBar = document.createElement("div");
  topBar.className = "picker-top-bar";

  const tabBar = document.createElement("div");
  tabBar.className = "segmented";
  const btnTabMembers = document.createElement("button");
  btnTabMembers.type = "button";
  btnTabMembers.className = activeTab === "members" ? "is-active" : "";
  btnTabMembers.textContent = "群成员列表 (前200位)";
  const btnTabResolve = document.createElement("button");
  btnTabResolve.type = "button";
  btnTabResolve.className = activeTab === "resolve" ? "is-active" : "";
  btnTabResolve.textContent = "通过 @用户名 解析";
  tabBar.append(btnTabMembers, btnTabResolve);

  const cacheBadge = document.createElement("span");
  cacheBadge.className = "cache-pill";
  cacheBadge.hidden = true;
  topBar.append(tabBar, cacheBadge);

  // Members pane
  const membersPane = document.createElement("div");
  membersPane.className = "form-stack";
  membersPane.hidden = activeTab !== "members";

  const searchRow = document.createElement("div");
  searchRow.className = "picker-search-row";
  const searchInput = document.createElement("input");
  searchInput.type = "search";
  searchInput.placeholder = "搜索成员昵称、@用户名或 ID…";
  const refreshBtn = document.createElement("button");
  refreshBtn.type = "button";
  refreshBtn.className = "btn-secondary btn-sm";
  refreshBtn.textContent = "实时刷新";
  searchRow.append(searchInput, refreshBtn);

  const listEl = document.createElement("div");
  listEl.className = "picker-list";
  membersPane.append(searchRow, listEl);

  // Resolve pane
  const resolvePane = document.createElement("div");
  resolvePane.className = "picker-resolve-box";
  resolvePane.hidden = activeTab !== "resolve";
  const resolveLabel = document.createElement("label");
  resolveLabel.textContent = "输入用户或机器人的 @用户名 / t.me 链接";
  const resolveRow = document.createElement("div");
  resolveRow.className = "field-action";
  const resolveInput = document.createElement("input");
  resolveInput.placeholder = "@username 或 https://t.me/username";
  const resolveBtn = document.createElement("button");
  resolveBtn.type = "button";
  resolveBtn.className = "btn-primary btn-sm";
  resolveBtn.textContent = "解析用户";
  resolveRow.append(resolveInput, resolveBtn);
  resolveLabel.append(resolveRow);
  const resolveResultBox = document.createElement("div");
  resolveResultBox.hidden = true;
  resolvePane.append(resolveLabel, resolveResultBox);

  wrap.append(topBar, membersPane, resolvePane);

  const syncConfirmText = () => {
    const confirmBtn = $("modal-confirm-btn");
    if (confirmBtn && mode === "multi") {
      confirmBtn.textContent = `${confirmLabel} (${selectedMap.size})`;
    }
  };

  const renderMembersList = () => {
    const q = searchInput.value.trim().toLowerCase();
    const filtered = loadedItems.filter((item) => {
      if (!q) return true;
      return `${item.name || ""} ${item.username || ""} ${item.id}`.toLowerCase().includes(q);
    });
    listEl.replaceChildren();
    if (!filtered.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = q ? "没有匹配的成员。" : "暂无可显示的群成员（部分大群可能隐藏了成员列表，可改用「通过 @用户名 解析」）。";
      listEl.append(empty);
      return;
    }
    for (const item of filtered) {
      const idStr = String(item.id);
      const isSelected = selectedMap.has(idStr);
      const isExisting = existingSet.has(idStr);
      const row = document.createElement("div");
      row.className = `picker-row${isSelected ? " is-selected" : ""}`;

      if (mode === "multi") {
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = isSelected;
        row.append(cb);
      }

      const main = document.createElement("div");
      main.className = "picker-row-main";
      const rowTitle = document.createElement("div");
      rowTitle.className = "picker-row-title";
      const nameSpan = document.createElement("span");
      nameSpan.textContent = item.name || "（未设置昵称）";
      rowTitle.append(nameSpan);
      if (item.username) {
        const uTag = document.createElement("span");
        uTag.className = "badge-chip neutral";
        uTag.textContent = `@${item.username}`;
        rowTitle.append(uTag);
      }
      if (isExisting) {
        const exTag = document.createElement("span");
        exTag.className = "badge-chip ok";
        exTag.textContent = "已关注";
        rowTitle.append(exTag);
      }
      const sub = document.createElement("div");
      sub.className = "picker-row-sub";
      const idChip = document.createElement("span");
      idChip.className = "mono-id";
      idChip.textContent = idStr;
      sub.append(idChip);
      main.append(rowTitle, sub);
      row.append(main);

      if (mode === "single") {
        const pickTag = document.createElement("span");
        pickTag.className = "btn-soft btn-xs";
        pickTag.textContent = "选择";
        row.append(pickTag);
        row.addEventListener("click", () => closeModal({ item }));
      } else {
        row.addEventListener("click", (e) => {
          const cb = row.querySelector("input[type=checkbox]");
          if (e.target !== cb) cb.checked = !cb.checked;
          if (cb.checked) selectedMap.set(idStr, item);
          else selectedMap.delete(idStr);
          row.classList.toggle("is-selected", cb.checked);
          syncConfirmText();
        });
      }
      listEl.append(row);
    }
  };

  const loadMembers = async (refresh = false) => {
    if (!hasValidChatId) {
      listEl.replaceChildren(
        Object.assign(document.createElement("div"), {
          className: "empty-state",
          textContent: "当前未填写有效的群组数字 ID，请先选择群组或切换到「通过 @用户名 解析」。",
        })
      );
      return;
    }
    refreshBtn.disabled = true;
    listEl.replaceChildren(
      Object.assign(document.createElement("div"), {
        className: "empty-state",
        textContent: refresh ? "正在刷新群成员列表…" : "正在读取群成员…",
      })
    );
    try {
      const res = await fetchMembersData(activeAccountId, chatId, refresh);
      loadedItems = res.items;
      setCachePill(cacheBadge, res.cache, res.cachedAt);
      renderMembersList();
    } catch (error) {
      listEl.replaceChildren(
        Object.assign(document.createElement("div"), {
          className: "empty-state",
          textContent: error.message || "读取成员失败，请确认账号已在群内。",
        })
      );
    } finally {
      refreshBtn.disabled = false;
    }
  };

  btnTabMembers.addEventListener("click", () => {
    activeTab = "members";
    btnTabMembers.classList.add("is-active");
    btnTabResolve.classList.remove("is-active");
    membersPane.hidden = false;
    resolvePane.hidden = true;
    if (!loadedItems.length) loadMembers(false);
  });

  btnTabResolve.addEventListener("click", () => {
    activeTab = "resolve";
    btnTabResolve.classList.add("is-active");
    btnTabMembers.classList.remove("is-active");
    membersPane.hidden = true;
    resolvePane.hidden = false;
    resolveInput.focus();
  });

  searchInput.addEventListener("input", renderMembersList);
  refreshBtn.addEventListener("click", () => loadMembers(true));

  const runResolve = async () => {
    const ref = resolveInput.value.trim();
    if (!ref) return;
    resolveBtn.disabled = true;
    try {
      const { data: result, cache } = await apiWithMeta("telegram/resolve", {
        account_id: activeAccountId,
        kind: "user",
        reference: ref,
      });
      indexEntities(activeAccountId, "user", [result]);
      resolveResultBox.hidden = false;
      resolveResultBox.className = "picker-resolve-result";
      const info = document.createElement("div");
      const b = document.createElement("strong");
      b.textContent = result.name || "（未设置昵称）";
      const meta = document.createElement("small");
      meta.textContent = `${result.id}${result.username ? ` · @${result.username}` : ""}${cache === "HIT" ? " · 来自缓存" : ""}`;
      info.append(b, meta);

      const useBtn = document.createElement("button");
      useBtn.type = "button";
      useBtn.className = "btn-primary btn-sm";
      useBtn.textContent = mode === "single" ? "使用此用户" : "加入已选";
      useBtn.addEventListener("click", () => {
        if (mode === "single") {
          closeModal({ item: result });
        } else {
          selectedMap.set(String(result.id), result);
          syncConfirmText();
          toast(`已将「${result.name || result.id}」加入待添加列表`, "success");
        }
      });
      resolveResultBox.replaceChildren(info, useBtn);
    } catch (error) {
      toast(error.message, "error");
    } finally {
      resolveBtn.disabled = false;
    }
  };
  resolveBtn.addEventListener("click", runResolve);
  resolveInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      runResolve();
    }
  });

  const promise = openModal({
    title,
    bodyNodes: [wrap],
    wide: true,
    hideFooter: mode === "single",
    confirmText: `${confirmLabel} (${selectedMap.size})`,
    onConfirm: () => ({
      items: [...selectedMap.values()],
    }),
  });
  if (hasValidChatId) loadMembers(false);
  else {
    listEl.replaceChildren();
  }
  return promise;
}

/* ---------- Overview Rendering ---------- */
function renderReadiness() {
  const strip = $("readiness-strip");
  if (!state) return;
  const hasAppCreds = Boolean(state.credentials?.TG_API_ID && state.configured?.TG_API_HASH);
  const hasAuthAccount = (state.accounts || []).some((a) => a.authorized);
  const hasBot = Boolean(
    (state.configured?.TG_MONITOR_BOT_TOKEN || state.configured?.TG_BOT_TOKEN) &&
      (state.credentials?.TG_MONITOR_NOTIFY_CHAT_ID || state.credentials?.TG_NOTIFY_CHAT_ID)
  );
  const hasGroups = (state.config?.groups || []).length > 0;

  const checks = [
    { label: "应用凭据", done: hasAppCreds, page: "telegram" },
    { label: "账号登录", done: hasAuthAccount, page: "telegram" },
    { label: "通知机器人", done: hasBot, page: "settings" },
    { label: "监控群组", done: hasGroups, page: "groups" },
  ];

  const allDone = checks.every((c) => c.done);
  strip.hidden = allDone;
  if (allDone) return;

  strip.replaceChildren();
  const title = document.createElement("span");
  title.className = "readiness-label";
  title.textContent = "配置检查：";
  strip.append(title);

  for (const check of checks) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `readiness-pill${check.done ? " is-done" : ""}`;
    const dot = document.createElement("span");
    dot.className = "dot";
    const text = document.createElement("span");
    text.textContent = `${check.label}${check.done ? " · 已就绪" : " · 待配置"}`;
    btn.append(dot, text);
    btn.addEventListener("click", () => navigate(check.page));
    strip.append(btn);
  }
}

function renderOverviewAccounts() {
  const container = $("overview-accounts");
  if (!container) return;
  const accounts = getAccounts();
  container.replaceChildren();
  for (const acc of accounts) {
    const auth = Boolean(state.accounts?.find((item) => item.id === acc.id)?.authorized);
    const row = document.createElement("div");
    row.className = "mini-account-row";
    const name = document.createElement("strong");
    name.textContent = acc.name;
    const chip = document.createElement("span");
    chip.className = `badge-chip ${auth ? "ok" : "warn"}`;
    chip.textContent = auth ? "已登录" : "未登录";
    row.append(name, chip);
    container.append(row);
  }
}

function renderRuns() {
  const tbody = $("runs");
  tbody.replaceChildren();
  const rows = (state?.runs || []).filter(
    (row) => currentRunsFilter === "all" || row.kind === currentRunsFilter
  );
  if (!rows.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "empty-state";
    td.textContent = currentRunsFilter === "all" ? "暂无执行记录，启动任务服务后会在此展示。" : "当前筛选条件下暂无记录。";
    tr.append(td);
    tbody.append(tr);
    return;
  }
  for (const row of rows) {
    const tr = document.createElement("tr");

    const tdDay = document.createElement("td");
    tdDay.textContent = row.day || "—";

    const tdKind = document.createElement("td");
    const kindChip = document.createElement("span");
    kindChip.className = "badge-chip neutral";
    kindChip.textContent = RUN_KIND_LABELS[row.kind] || row.kind;
    tdKind.append(kindChip);

    const tdName = document.createElement("td");
    tdName.textContent = row.name || "—";

    const tdStatus = document.createElement("td");
    const meta = RUN_STATUS_META[row.status] || { label: row.status || "未知", tone: "neutral" };
    const statusChip = document.createElement("span");
    statusChip.className = `badge-chip ${meta.tone}`;
    statusChip.textContent = meta.label;
    tdStatus.append(statusChip);

    const tdDetail = document.createElement("td");
    tdDetail.className = "muted";
    tdDetail.textContent = row.detail || "—";

    tr.append(tdDay, tdKind, tdName, tdStatus, tdDetail);
    tbody.append(tr);
  }
}

/* ---------- Groups Master-Detail Workbench ---------- */
function normalizeGroupDraft(raw = {}) {
  const legacyFilter =
    raw.report_filter_enabled === undefined &&
    Boolean((raw.report_keywords || []).length || raw.report_images || raw.report_links);
  return {
    id: raw.id !== undefined && raw.id !== null ? String(raw.id) : "",
    enabled: raw.enabled !== false,
    account_id: raw.account_id || "default",
    name: raw.name || "",
    daily_summary: raw.daily_summary !== false,
    notify_all: Boolean(raw.notify_all),
    watch_users: Array.isArray(raw.watch_users) ? raw.watch_users.map((x) => Number(x)) : [],
    report_filter_enabled: raw.report_filter_enabled === true || legacyFilter,
    report_keywords: Array.isArray(raw.report_keywords) ? [...raw.report_keywords] : [],
    report_match_mode: raw.report_match_mode === "all" ? "all" : "any",
    report_images: Boolean(raw.report_images),
    report_links: Boolean(raw.report_links),
    report_coupon_codes: Boolean(raw.report_coupon_codes),
  };
}

function serializeGroupPayload(draft) {
  return {
    id: integer(draft.id, "群组 ID"),
    enabled: Boolean(draft.enabled),
    account_id: String(draft.account_id || "default"),
    name: String(draft.name || "").trim(),
    daily_summary: Boolean(draft.daily_summary),
    notify_all: Boolean(draft.notify_all),
    watch_users: [...new Set((draft.watch_users || []).map((x) => integer(x, "关注用户 ID")))],
    report_filter_enabled: Boolean(draft.report_filter_enabled),
    report_keywords: (draft.report_keywords || []).map((s) => String(s).trim()).filter(Boolean),
    report_match_mode: draft.report_match_mode === "all" ? "all" : "any",
    report_images: Boolean(draft.report_images),
    report_links: Boolean(draft.report_links),
    report_coupon_codes: Boolean(draft.report_coupon_codes),
  };
}

function renderGroupsWorkbench({ mobileShowDetail = false } = {}) {
  const split = $("groups-workbench");
  if (mobileShowDetail && selectedGroupIdx >= 0) {
    split.classList.add("is-mobile-detail");
  } else if (selectedGroupIdx < 0) {
    split.classList.remove("is-mobile-detail");
  }
  renderGroupListPane();
  renderGroupEditorPane();
}

function renderGroupListPane() {
  const listEl = $("group-list");
  listEl.replaceChildren();
  const q = groupSearchQuery.trim().toLowerCase();

  const matches = draftGroups
    .map((g, idx) => ({ g, idx }))
    .filter(({ g }) => {
      if (groupStatusFilter === "enabled" && !g.enabled) return false;
      if (groupStatusFilter === "disabled" && g.enabled) return false;
      if (!q) return true;
      const entity = g.id ? lookupEntity(g.account_id, "group", g.id) : null;
      const hay = `${g.name || ""} ${entity?.name || ""} ${g.id || ""} ${(g.watch_users || []).join(" ")}`.toLowerCase();
      return hay.includes(q);
    });

  if (!draftGroups.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "还没有监控群组，点击上方「＋ 从账号群组添加」立即开始。";
    listEl.append(empty);
    return;
  }

  if (!matches.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "没有匹配当前筛选条件的群组。";
    listEl.append(empty);
    return;
  }

  for (const { g, idx } of matches) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `workbench-item${idx === selectedGroupIdx ? " is-selected" : ""}`;

    const top = document.createElement("div");
    top.className = "wb-item-top";
    const dot = document.createElement("span");
    dot.className = `wb-status-dot${g.enabled ? " is-on" : ""}`;
    const title = document.createElement("span");
    title.className = "wb-item-title";
    const cachedGroup = g.id ? lookupEntity(g.account_id, "group", g.id) : null;
    title.textContent = g.name || cachedGroup?.name || "未命名群组";
    top.append(dot, title);

    const meta = document.createElement("div");
    meta.className = "wb-item-meta";
    const idSpan = document.createElement("span");
    idSpan.className = "mono-id";
    idSpan.textContent = g.id || "未填 ID";
    meta.append(idSpan);

    const accTag = document.createElement("span");
    accTag.className = "wb-tag";
    accTag.textContent = accountNameById(g.account_id);
    meta.append(accTag);

    if (g.watch_users.length) {
      const watchTag = document.createElement("span");
      watchTag.className = "wb-tag";
      watchTag.textContent = `关注 ${g.watch_users.length} 人`;
      meta.append(watchTag);
    }
    if (g.report_filter_enabled) {
      const fTag = document.createElement("span");
      fTag.className = "wb-tag";
      fTag.textContent = "筛选";
      meta.append(fTag);
    }
    if (g.notify_all) {
      const allTag = document.createElement("span");
      allTag.className = "wb-tag";
      allTag.textContent = "全群";
      meta.append(allTag);
    }

    btn.append(top, meta);
    btn.addEventListener("click", () => {
      selectedGroupIdx = idx;
      $("groups-workbench").classList.add("is-mobile-detail");
      renderGroupListPane();
      renderGroupEditorPane();
    });
    listEl.append(btn);
  }
}

function renderGroupEditorPane() {
  const mount = $("group-editor-mount");
  mount.replaceChildren();

  if (selectedGroupIdx < 0 || selectedGroupIdx >= draftGroups.length) {
    const emptyWrap = document.createElement("div");
    emptyWrap.className = "inspector-empty";
    const box = document.createElement("div");
    box.className = "inspector-empty-box";
    const h3 = document.createElement("h3");
    h3.textContent = draftGroups.length ? "在左侧选择一个群组进行编辑" : "开始添加你的第一个监控群组";
    const p = document.createElement("p");
    p.textContent = "支持直接从已登录账号读取群组列表并批量加入，无需在页面之间反复跳转。";
    const actions = document.createElement("div");
    actions.className = "form-actions";
    const btnPick = document.createElement("button");
    btnPick.type = "button";
    btnPick.className = "btn-primary btn-sm";
    btnPick.textContent = "＋ 从账号群组添加";
    btnPick.addEventListener("click", () => $("add-group-from-dialogs").click());
    const btnManual = document.createElement("button");
    btnManual.type = "button";
    btnManual.className = "btn-secondary btn-sm";
    btnManual.textContent = "手动填写新建";
    btnManual.addEventListener("click", () => $("add-group").click());
    actions.append(btnPick, btnManual);
    box.append(h3, p, actions);
    emptyWrap.append(box);
    mount.append(emptyWrap);
    return;
  }

  const g = draftGroups[selectedGroupIdx];
  const idx = selectedGroupIdx;

  // Mobile back bar
  const mobileBar = document.createElement("div");
  mobileBar.className = "mobile-back-bar";
  const backBtn = document.createElement("button");
  backBtn.type = "button";
  backBtn.className = "btn-ghost btn-sm";
  backBtn.textContent = "← 返回群组列表";
  backBtn.addEventListener("click", () => {
    $("groups-workbench").classList.remove("is-mobile-detail");
  });
  mobileBar.append(backBtn);

  const inspector = document.createElement("div");
  inspector.className = "inspector";

  // Header
  const head = document.createElement("div");
  head.className = "inspector-head";
  const titleBlock = document.createElement("div");
  titleBlock.className = "inspector-title-block";
  const titleEl = document.createElement("h3");
  const cachedGrp = g.id ? lookupEntity(g.account_id, "group", g.id) : null;
  titleEl.textContent = g.name || cachedGrp?.name || "未命名群组";

  const submeta = document.createElement("div");
  submeta.className = "inspector-submeta";
  const idBadge = document.createElement("span");
  idBadge.className = "mono-id";
  idBadge.textContent = g.id || "未填群 ID";
  const accBadge = document.createElement("span");
  accBadge.className = "badge-chip info";
  accBadge.textContent = accountNameById(g.account_id);
  submeta.append(idBadge, accBadge);
  titleBlock.append(titleEl, submeta);

  const headActions = document.createElement("div");
  headActions.className = "inspector-head-actions";
  const { label: enabledToggleLabel, input: enabledInput } = makeSwitchLabel("监控开关", g.enabled, "enabled");
  enabledInput.addEventListener("change", () => {
    g.enabled = enabledInput.checked;
    markDirty("groups", true);
    renderGroupListPane();
  });
  headActions.append(enabledToggleLabel);
  head.append(titleBlock, headActions);

  // Section A: Identity & Account
  const secBase = document.createElement("div");
  secBase.className = "inspector-section";
  const secBaseHead = document.createElement("div");
  secBaseHead.className = "inspector-section-head";
  const secBaseTitle = document.createElement("h4");
  secBaseTitle.textContent = "基础信息与群组绑定";
  secBaseHead.append(secBaseTitle);

  const baseGrid = document.createElement("div");
  baseGrid.className = "form-grid";

  const accLabel = document.createElement("label");
  accLabel.textContent = "负责账号";
  const accSel = document.createElement("select");
  for (const acc of getAccounts()) {
    const opt = document.createElement("option");
    opt.value = acc.id;
    opt.textContent = acc.name;
    accSel.append(opt);
  }
  accSel.value = g.account_id || "default";
  accSel.addEventListener("change", () => {
    g.account_id = accSel.value;
    accBadge.textContent = accountNameById(g.account_id);
    markDirty("groups", true);
    renderGroupListPane();
  });
  accLabel.append(accSel);

  const nameLabel = document.createElement("label");
  nameLabel.textContent = "备注名称";
  const nameInput = document.createElement("input");
  nameInput.dataset.field = "name";
  nameInput.value = g.name;
  nameInput.placeholder = "例如 核心交流群（选取群组时自动填入）";
  nameInput.addEventListener("input", () => {
    g.name = nameInput.value;
    titleEl.textContent = g.name.trim() || "未命名群组";
    markDirty("groups", true);
    renderGroupListPane();
  });
  nameLabel.append(nameInput);

  const idLabel = document.createElement("label");
  idLabel.className = "span-2";
  idLabel.textContent = "群组数字 ID";
  const idRow = document.createElement("div");
  idRow.className = "field-action";
  const idInput = document.createElement("input");
  idInput.dataset.field = "id";
  idInput.value = g.id;
  idInput.placeholder = "-1001234567890（也可点击右侧直接从群列表选取）";
  const pickGroupBtn = document.createElement("button");
  pickGroupBtn.type = "button";
  pickGroupBtn.className = "btn-soft";
  pickGroupBtn.textContent = "选择 / 更换群组";
  const verifyGroupBtn = document.createElement("button");
  verifyGroupBtn.type = "button";
  verifyGroupBtn.className = "btn-secondary";
  verifyGroupBtn.textContent = "核对";
  idRow.append(idInput, pickGroupBtn, verifyGroupBtn);

  const idHint = document.createElement("div");
  idHint.className = "id-resolve-hint";
  if (cachedGrp?.name) {
    idHint.textContent = `已匹配群组：${cachedGrp.name}${cachedGrp.username ? ` (@${cachedGrp.username})` : ""}`;
  }
  idLabel.append(idRow, idHint);

  idInput.addEventListener("input", () => {
    g.id = idInput.value.trim();
    idBadge.textContent = g.id || "未填群 ID";
    markDirty("groups", true);
    renderGroupListPane();
  });

  pickGroupBtn.addEventListener("click", async () => {
    const picked = await openGroupPicker({
      accountId: g.account_id,
      mode: "single",
      existingGroupIds: draftGroups.map((x) => x.id).filter(Boolean),
      allowAccountSwitch: false,
      title: `为监控项选择群组（${accountNameById(g.account_id)}）`,
    });
    if (!picked?.item) return;
    g.id = String(picked.item.id);
    idInput.value = g.id;
    idBadge.textContent = g.id;
    if (!g.name.trim() && picked.item.name) {
      g.name = picked.item.name;
      nameInput.value = g.name;
      titleEl.textContent = g.name;
    }
    idHint.textContent = `已选择：${picked.item.name || picked.item.id}${picked.item.username ? ` (@${picked.item.username})` : ""}`;
    markDirty("groups", true);
    renderGroupListPane();
  });

  verifyGroupBtn.addEventListener("click", async () => {
    if (!g.id.trim()) {
      toast("请先填写群组 ID", "error");
      return;
    }
    verifyGroupBtn.disabled = true;
    idHint.textContent = "正在核对群组…";
    try {
      const { data, cache } = await apiWithMeta("telegram/identify", {
        account_id: g.account_id,
        kind: "group",
        ids: [g.id.trim()],
      });
      indexEntities(g.account_id, "group", data.items || []);
      const first = data.items?.[0];
      if (!first) idHint.textContent = "未返回群组信息";
      else if (first.error) idHint.textContent = `${first.id}：${first.error}`;
      else {
        idHint.textContent = `已确认：${first.name || "（无名称）"}${first.username ? ` (@${first.username})` : ""}${cache === "HIT" ? " · 来自缓存" : ""}`;
        if (!g.name.trim() && first.name) {
          g.name = first.name;
          nameInput.value = g.name;
          titleEl.textContent = g.name;
          renderGroupListPane();
        }
      }
    } catch (error) {
      idHint.textContent = error.message;
    } finally {
      verifyGroupBtn.disabled = false;
    }
  });

  baseGrid.append(accLabel, nameLabel, idLabel);
  secBase.append(secBaseHead, baseGrid);

  // Section B: Watch Users (Chips + Inline Member Picker + @username resolver)
  const secWatch = document.createElement("div");
  secWatch.className = "inspector-section";
  const secWatchHead = document.createElement("div");
  secWatchHead.className = "inspector-section-head";
  const watchTitle = document.createElement("h4");
  const syncWatchTitle = () => {
    watchTitle.textContent = `关注用户 (${g.watch_users.length})`;
  };
  syncWatchTitle();

  const watchHeaderActions = document.createElement("div");
  watchHeaderActions.className = "inspector-section-actions";
  const pickMembersBtn = document.createElement("button");
  pickMembersBtn.type = "button";
  pickMembersBtn.className = "btn-soft btn-sm";
  pickMembersBtn.textContent = "从群成员选取";
  const resolveAllBtn = document.createElement("button");
  resolveAllBtn.type = "button";
  resolveAllBtn.className = "btn-secondary btn-sm";
  resolveAllBtn.textContent = "解析昵称";
  watchHeaderActions.append(pickMembersBtn, resolveAllBtn);
  secWatchHead.append(watchTitle, watchHeaderActions);

  const chipCloud = document.createElement("div");
  chipCloud.className = "chip-list";

  const renderWatchChips = () => {
    chipCloud.replaceChildren();
    syncWatchTitle();
    const hasUnresolved = g.watch_users.some((uid) => !lookupEntity(g.account_id, "user", uid));
    resolveAllBtn.hidden = !g.watch_users.length || !hasUnresolved;

    if (!g.watch_users.length) {
      const empty = document.createElement("span");
      empty.className = "chip-empty";
      empty.textContent = "暂未指定关注用户，可点击右上角「从群成员选取」或在下方直接输入 ID / @用户名。";
      chipCloud.append(empty);
      return;
    }

    for (const uid of g.watch_users) {
      const chip = document.createElement("span");
      chip.className = "entity-chip";
      const entity = lookupEntity(g.account_id, "user", uid);

      const nameEl = document.createElement("span");
      nameEl.className = "entity-chip-name";
      nameEl.textContent = entity?.name || (entity?.username ? `@${entity.username}` : `用户 ${uid}`);

      const idEl = document.createElement("span");
      idEl.className = "entity-chip-id";
      idEl.textContent = entity?.username ? `@${entity.username} · ${uid}` : String(uid);
      idEl.title = "点击复制用户 ID";
      idEl.addEventListener("click", () => copyText(uid, "用户 ID"));

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "chip-remove";
      rmBtn.setAttribute("aria-label", `移除关注用户 ${uid}`);
      rmBtn.textContent = "×";
      rmBtn.addEventListener("click", () => {
        g.watch_users = g.watch_users.filter((x) => x !== uid);
        markDirty("groups", true);
        renderWatchChips();
        renderGroupListPane();
      });

      chip.append(nameEl, idEl, rmBtn);
      chipCloud.append(chip);
    }
  };

  const quickAddRow = document.createElement("div");
  quickAddRow.className = "quick-add-row";
  const quickInput = document.createElement("input");
  quickInput.placeholder = "输入数字 ID（支持逗号批量）或 @用户名 / t.me 链接，回车添加…";
  const quickBtn = document.createElement("button");
  quickBtn.type = "button";
  quickBtn.className = "btn-secondary btn-sm";
  quickBtn.textContent = "添加关注";
  quickAddRow.append(quickInput, quickBtn);

  const handleQuickAddUser = async () => {
    const raw = quickInput.value.trim();
    if (!raw) return;
    // Check if @username or t.me link
    if (raw.startsWith("@") || /t\.me\/|telegram\.me\//i.test(raw) || !/^[\d,\s，-]+$/.test(raw)) {
      quickBtn.disabled = true;
      try {
        const { data: resolved, cache } = await apiWithMeta("telegram/resolve", {
          account_id: g.account_id,
          kind: "user",
          reference: raw,
        });
        indexEntities(g.account_id, "user", [resolved]);
        if (!g.watch_users.includes(resolved.id)) {
          g.watch_users.push(resolved.id);
          markDirty("groups", true);
          renderWatchChips();
          renderGroupListPane();
        }
        quickInput.value = "";
        toast(
          `已添加关注：${resolved.name || resolved.id} (${resolved.id})${cache === "HIT" ? " · 来自缓存" : ""}`,
          "success"
        );
      } catch (error) {
        toast(error.message, "error");
      } finally {
        quickBtn.disabled = false;
      }
      return;
    }

    // Numeric ID(s)
    try {
      const ids = parseIntList(raw, "关注用户 ID");
      let added = 0;
      for (const uid of ids) {
        if (!g.watch_users.includes(uid)) {
          g.watch_users.push(uid);
          added += 1;
        }
      }
      quickInput.value = "";
      if (added) {
        markDirty("groups", true);
        renderWatchChips();
        renderGroupListPane();
        toast(`已添加 ${added} 位关注用户，点击保存配置生效。`, "success");
      } else {
        toast("这些用户已在关注列表中。", "info");
      }
    } catch (error) {
      toast(error.message, "error");
    }
  };

  quickBtn.addEventListener("click", handleQuickAddUser);
  quickInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      handleQuickAddUser();
    }
  });

  pickMembersBtn.addEventListener("click", async () => {
    const picked = await openMemberPicker({
      accountId: g.account_id,
      chatId: g.id,
      mode: "multi",
      existingIds: g.watch_users,
      title: `从群成员添加关注用户（${g.name || g.id || "未选群组"}）`,
      confirmLabel: "添加到关注",
    });
    if (!picked?.items?.length) return;
    indexEntities(g.account_id, "user", picked.items);
    let added = 0;
    for (const item of picked.items) {
      const uid = Number(item.id);
      if (Number.isSafeInteger(uid) && !g.watch_users.includes(uid)) {
        g.watch_users.push(uid);
        added += 1;
      }
    }
    if (added) {
      markDirty("groups", true);
      renderWatchChips();
      renderGroupListPane();
      toast(`已加入 ${added} 位关注用户`, "success");
    }
  });

  resolveAllBtn.addEventListener("click", async () => {
    const unresolved = g.watch_users
      .filter((uid) => !lookupEntity(g.account_id, "user", uid))
      .slice(0, 20)
      .map(String);
    if (!unresolved.length) return;
    resolveAllBtn.disabled = true;
    try {
      const { data } = await apiWithMeta("telegram/identify", {
        account_id: g.account_id,
        kind: "user",
        ids: unresolved,
      });
      indexEntities(g.account_id, "user", data.items || []);
      renderWatchChips();
      toast("已完成昵称解析", "success");
    } catch (error) {
      toast(error.message, "error");
    } finally {
      resolveAllBtn.disabled = false;
    }
  });

  renderWatchChips();
  secWatch.append(secWatchHead, chipCloud, quickAddRow);

  // Section C: Delivery & Daily Summary
  const secPolicy = document.createElement("div");
  secPolicy.className = "inspector-section";
  const secPolicyHead = document.createElement("div");
  secPolicyHead.className = "inspector-section-head";
  const secPolicyTitle = document.createElement("h4");
  secPolicyTitle.textContent = "通知与日报策略";
  secPolicyHead.append(secPolicyTitle);

  const policyGrid = document.createElement("div");
  policyGrid.className = "form-grid";
  const { label: notifyAllLabel, input: notifyAllInput } = makeSwitchLabel(
    "全群消息提醒",
    g.notify_all,
    "notify_all",
    "开启后该群每条新消息都会实时推送。"
  );
  notifyAllInput.addEventListener("change", () => {
    g.notify_all = notifyAllInput.checked;
    markDirty("groups", true);
    renderGroupListPane();
  });
  const { label: dailyLabel, input: dailyInput } = makeSwitchLabel(
    "参与每日日报",
    g.daily_summary,
    "daily_summary",
    "汇总前一自然日消息，由「关注-日报机器人」推送。"
  );
  dailyInput.addEventListener("change", () => {
    g.daily_summary = dailyInput.checked;
    markDirty("groups", true);
  });
  policyGrid.append(notifyAllLabel, dailyLabel);
  secPolicy.append(secPolicyHead, policyGrid);

  // Section D: Custom Bot Filtering
  const secFilter = document.createElement("div");
  secFilter.className = `inspector-section${g.report_filter_enabled ? "" : " is-muted"}`;
  const secFilterHead = document.createElement("div");
  secFilterHead.className = "inspector-section-head";
  const secFilterTitle = document.createElement("h4");
  secFilterTitle.textContent = "自定义机器人筛选分流";
  const { label: filterEnableLabel, input: filterEnableInput } = makeSwitchLabel(
    "启用筛选分流",
    g.report_filter_enabled,
    "report_filter_enabled"
  );
  secFilterHead.append(secFilterTitle, filterEnableLabel);

  const filterNote = document.createElement("small");
  filterNote.textContent =
    "关闭时关注用户的每条消息由「关注-日报机器人」推送；开启后仅命中下方规则（多条件为“或”关系）的消息由「自定义机器人」推送并附带原消息。";

  const filterFields = document.createElement("div");
  filterFields.className = "form-grid";
  filterFields.hidden = !g.report_filter_enabled;

  const kwLabel = document.createElement("label");
  kwLabel.textContent = "筛选关键词（逗号分隔）";
  const kwInput = document.createElement("input");
  kwInput.value = g.report_keywords.join(", ");
  kwInput.placeholder = "例如 公告, 上线, 抽奖";
  kwInput.addEventListener("input", () => {
    g.report_keywords = parseStringList(kwInput.value);
    markDirty("groups", true);
  });
  kwLabel.append(kwInput);

  const modeLabel = document.createElement("label");
  modeLabel.textContent = "关键词匹配方式";
  const modeSel = document.createElement("select");
  for (const [val, txt] of [
    ["any", "命中任一关键词 (any)"],
    ["all", "同时包含全部关键词 (all)"],
  ]) {
    const o = document.createElement("option");
    o.value = val;
    o.textContent = txt;
    modeSel.append(o);
  }
  modeSel.value = g.report_match_mode || "any";
  modeSel.addEventListener("change", () => {
    g.report_match_mode = modeSel.value;
    markDirty("groups", true);
  });
  modeLabel.append(modeSel);

  const toggleRow = document.createElement("div");
  toggleRow.className = "toggle-pills-row span-2";
  const { label: imgLabel, input: imgInput } = makeSwitchLabel("命中图片消息", g.report_images, "report_images");
  const { label: linkLabel, input: linkInput } = makeSwitchLabel("命中链接消息", g.report_links, "report_links");
  const { label: couponLabel, input: couponInput } = makeSwitchLabel(
    "命中优惠码消息",
    g.report_coupon_codes,
    "report_coupon_codes"
  );
  imgInput.addEventListener("change", () => {
    g.report_images = imgInput.checked;
    markDirty("groups", true);
  });
  linkInput.addEventListener("change", () => {
    g.report_links = linkInput.checked;
    markDirty("groups", true);
  });
  couponInput.addEventListener("change", () => {
    g.report_coupon_codes = couponInput.checked;
    markDirty("groups", true);
  });
  toggleRow.append(imgLabel, linkLabel, couponLabel);
  filterFields.append(kwLabel, modeLabel, toggleRow);

  filterEnableInput.addEventListener("change", () => {
    g.report_filter_enabled = filterEnableInput.checked;
    filterFields.hidden = !g.report_filter_enabled;
    secFilter.classList.toggle("is-muted", !g.report_filter_enabled);
    markDirty("groups", true);
    renderGroupListPane();
  });

  secFilter.append(secFilterHead, filterNote, filterFields);

  // Footer
  const footer = document.createElement("div");
  footer.className = "inspector-footer";
  const leftFoot = document.createElement("div");
  leftFoot.className = "form-actions";
  const testBtn = document.createElement("button");
  testBtn.type = "button";
  testBtn.className = "btn-secondary btn-sm";
  testBtn.textContent = "测试通知与模板";
  testBtn.addEventListener("click", async () => {
    let payload;
    try {
      payload = serializeGroupPayload(g);
    } catch (error) {
      toast(error.message, "error");
      return;
    }
    const ok = await modalConfirm(
      "发送群组通知测试",
      `将向通知机器人发送「${payload.name || payload.id}」的模拟消息，用于检查两种通知模板效果。继续吗？`,
      { confirmText: "立即发送" }
    );
    if (!ok) return;
    testBtn.disabled = true;
    try {
      toast((await api("group-test", payload)).message, "success");
    } catch (error) {
      toast(error.message, "error");
    } finally {
      testBtn.disabled = false;
    }
  });

  const delBtn = document.createElement("button");
  delBtn.type = "button";
  delBtn.className = "btn-danger-soft btn-sm";
  delBtn.textContent = "移除此群组";
  delBtn.addEventListener("click", async () => {
    const ok = await modalConfirm(
      "移除监控群组",
      `确认移除「${g.name || g.id || "未命名群组"}」吗？点击保存配置后生效。`,
      { confirmText: "确认移除", danger: true }
    );
    if (!ok) return;
    draftGroups.splice(idx, 1);
    if (!draftGroups.length) selectedGroupIdx = -1;
    else if (selectedGroupIdx >= draftGroups.length) selectedGroupIdx = draftGroups.length - 1;
    markDirty("groups", true);
    renderGroupsWorkbench({ mobileShowDetail: false });
  });

  leftFoot.append(testBtn, delBtn);

  const saveFootBtn = document.createElement("button");
  saveFootBtn.type = "button";
  saveFootBtn.className = "btn-primary btn-sm";
  saveFootBtn.textContent = "保存全部群组配置";
  saveFootBtn.addEventListener("click", () => $("save-groups").click());

  footer.append(leftFoot, saveFootBtn);

  inspector.append(head, secBase, secWatch, secPolicy, secFilter, footer);
  mount.append(mobileBar, inspector);
}

/* ---------- Checkins Master-Detail Workbench ---------- */
function normalizeCheckinDraft(raw = {}) {
  return {
    name: raw.name || "",
    enabled: raw.enabled !== false,
    account_id: raw.account_id || "default",
    chat_id: raw.chat_id !== undefined && raw.chat_id !== null ? String(raw.chat_id) : "",
    at: raw.at || "09:00",
    command: raw.command || "/checkin",
    responder_id:
      raw.responder_id !== undefined && raw.responder_id !== null ? String(raw.responder_id) : "",
    success_pattern: raw.success_pattern || "",
    failure_pattern: raw.failure_pattern || "",
    timeout_seconds: raw.timeout_seconds ?? 60,
    require_reply: raw.require_reply !== false,
  };
}

function serializeCheckinPayload(draft) {
  const name = String(draft.name || "").trim();
  if (!name) throw Error("请填写签到任务唯一名称");
  const command = String(draft.command || "").trim();
  if (!command) throw Error("请填写签到命令");
  return {
    name,
    enabled: Boolean(draft.enabled),
    account_id: String(draft.account_id || "default"),
    chat_id: integer(draft.chat_id, "签到群组 ID"),
    at: String(draft.at || "09:00"),
    command,
    responder_id: String(draft.responder_id || "").trim()
      ? integer(draft.responder_id, "回复机器人 ID")
      : null,
    success_pattern: String(draft.success_pattern || "").trim() || null,
    failure_pattern: String(draft.failure_pattern || "").trim() || null,
    timeout_seconds: integer(draft.timeout_seconds ?? 60, "等待回复秒数"),
    require_reply: Boolean(draft.require_reply),
  };
}

function renderCheckinsWorkbench({ mobileShowDetail = false } = {}) {
  const split = $("checkins-workbench");
  if (mobileShowDetail && selectedCheckinIdx >= 0) {
    split.classList.add("is-mobile-detail");
  } else if (selectedCheckinIdx < 0) {
    split.classList.remove("is-mobile-detail");
  }
  renderCheckinListPane();
  renderCheckinEditorPane();
}

function renderCheckinListPane() {
  const listEl = $("checkin-list");
  listEl.replaceChildren();
  const q = checkinSearchQuery.trim().toLowerCase();

  const matches = draftCheckins
    .map((c, idx) => ({ c, idx }))
    .filter(({ c }) => {
      if (!q) return true;
      const entity = c.chat_id ? lookupEntity(c.account_id, "group", c.chat_id) : null;
      const hay = `${c.name || ""} ${c.command || ""} ${c.chat_id || ""} ${entity?.name || ""}`.toLowerCase();
      return hay.includes(q);
    });

  if (!draftCheckins.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "还没有定时签到任务，点击上方「＋ 从群组创建签到」开始。";
    listEl.append(empty);
    return;
  }

  if (!matches.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "没有匹配的签到任务。";
    listEl.append(empty);
    return;
  }

  for (const { c, idx } of matches) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `workbench-item${idx === selectedCheckinIdx ? " is-selected" : ""}`;

    const top = document.createElement("div");
    top.className = "wb-item-top";
    const dot = document.createElement("span");
    dot.className = `wb-status-dot${c.enabled ? " is-on" : ""}`;
    const title = document.createElement("span");
    title.className = "wb-item-title";
    title.textContent = c.name || "未命名签到任务";
    top.append(dot, title);

    const meta = document.createElement("div");
    meta.className = "wb-item-meta";
    const timeTag = document.createElement("span");
    timeTag.className = "wb-tag";
    timeTag.textContent = c.at || "09:00";
    const idSpan = document.createElement("span");
    idSpan.className = "mono-id";
    idSpan.textContent = c.chat_id || "未填群 ID";
    const accTag = document.createElement("span");
    accTag.className = "wb-tag";
    accTag.textContent = accountNameById(c.account_id);
    meta.append(timeTag, idSpan, accTag);

    btn.append(top, meta);
    btn.addEventListener("click", () => {
      selectedCheckinIdx = idx;
      $("checkins-workbench").classList.add("is-mobile-detail");
      renderCheckinListPane();
      renderCheckinEditorPane();
    });
    listEl.append(btn);
  }
}

function renderCheckinEditorPane() {
  const mount = $("checkin-editor-mount");
  mount.replaceChildren();

  if (selectedCheckinIdx < 0 || selectedCheckinIdx >= draftCheckins.length) {
    const emptyWrap = document.createElement("div");
    emptyWrap.className = "inspector-empty";
    const box = document.createElement("div");
    box.className = "inspector-empty-box";
    const h3 = document.createElement("h3");
    h3.textContent = draftCheckins.length ? "在左侧选择一个签到任务编辑" : "创建你的第一个定时签到任务";
    const p = document.createElement("p");
    p.textContent = "可直接从账号群组选取目标群，并从群成员中选出回复确认机器人。";
    const actions = document.createElement("div");
    actions.className = "form-actions";
    const btnPick = document.createElement("button");
    btnPick.type = "button";
    btnPick.className = "btn-primary btn-sm";
    btnPick.textContent = "＋ 从群组创建签到";
    btnPick.addEventListener("click", () => $("add-checkin-from-dialogs").click());
    const btnManual = document.createElement("button");
    btnManual.type = "button";
    btnManual.className = "btn-secondary btn-sm";
    btnManual.textContent = "手动新建";
    btnManual.addEventListener("click", () => $("add-checkin").click());
    actions.append(btnPick, btnManual);
    box.append(h3, p, actions);
    emptyWrap.append(box);
    mount.append(emptyWrap);
    return;
  }

  const c = draftCheckins[selectedCheckinIdx];
  const idx = selectedCheckinIdx;

  const mobileBar = document.createElement("div");
  mobileBar.className = "mobile-back-bar";
  const backBtn = document.createElement("button");
  backBtn.type = "button";
  backBtn.className = "btn-ghost btn-sm";
  backBtn.textContent = "← 返回任务列表";
  backBtn.addEventListener("click", () => {
    $("checkins-workbench").classList.remove("is-mobile-detail");
  });
  mobileBar.append(backBtn);

  const inspector = document.createElement("div");
  inspector.className = "inspector";

  const head = document.createElement("div");
  head.className = "inspector-head";
  const titleBlock = document.createElement("div");
  titleBlock.className = "inspector-title-block";
  const titleEl = document.createElement("h3");
  titleEl.textContent = c.name || "未命名签到任务";
  const submeta = document.createElement("div");
  submeta.className = "inspector-submeta";
  const timeBadge = document.createElement("span");
  timeBadge.className = "mono-id";
  timeBadge.textContent = `${c.at || "09:00"} · ${c.chat_id || "未填群 ID"}`;
  const accBadge = document.createElement("span");
  accBadge.className = "badge-chip info";
  accBadge.textContent = accountNameById(c.account_id);
  submeta.append(timeBadge, accBadge);
  titleBlock.append(titleEl, submeta);

  const headActions = document.createElement("div");
  headActions.className = "inspector-head-actions";
  const { label: enabledLabel, input: enabledInput } = makeSwitchLabel("启用任务", c.enabled, "enabled");
  enabledInput.addEventListener("change", () => {
    c.enabled = enabledInput.checked;
    markDirty("checkins", true);
    renderCheckinListPane();
  });
  headActions.append(enabledLabel);
  head.append(titleBlock, headActions);

  // Section A: Schedule & Target
  const secMain = document.createElement("div");
  secMain.className = "inspector-section";
  const secMainHead = document.createElement("div");
  secMainHead.className = "inspector-section-head";
  secMainHead.append(Object.assign(document.createElement("h4"), { textContent: "调度与签到目标" }));

  const mainGrid = document.createElement("div");
  mainGrid.className = "form-grid";

  const nameLabel = document.createElement("label");
  nameLabel.textContent = "任务唯一名称";
  const nameInput = document.createElement("input");
  nameInput.dataset.field = "name";
  nameInput.value = c.name;
  nameInput.placeholder = "例如 某站每日签到";
  nameInput.addEventListener("input", () => {
    c.name = nameInput.value;
    titleEl.textContent = c.name.trim() || "未命名签到任务";
    markDirty("checkins", true);
    renderCheckinListPane();
  });
  nameLabel.append(nameInput);

  const accLabel = document.createElement("label");
  accLabel.textContent = "负责账号";
  const accSel = document.createElement("select");
  for (const acc of getAccounts()) {
    const opt = document.createElement("option");
    opt.value = acc.id;
    opt.textContent = acc.name;
    accSel.append(opt);
  }
  accSel.value = c.account_id || "default";
  accSel.addEventListener("change", () => {
    c.account_id = accSel.value;
    accBadge.textContent = accountNameById(c.account_id);
    markDirty("checkins", true);
    renderCheckinListPane();
  });
  accLabel.append(accSel);

  const atLabel = document.createElement("label");
  atLabel.textContent = "每日执行时间";
  const atInput = document.createElement("input");
  atInput.type = "time";
  atInput.value = c.at || "09:00";
  atInput.addEventListener("input", () => {
    c.at = atInput.value || "09:00";
    timeBadge.textContent = `${c.at} · ${c.chat_id || "未填群 ID"}`;
    markDirty("checkins", true);
    renderCheckinListPane();
  });
  atLabel.append(atInput);

  const cmdLabel = document.createElement("label");
  cmdLabel.textContent = "签到命令";
  const cmdInput = document.createElement("input");
  cmdInput.dataset.field = "command";
  cmdInput.value = c.command;
  cmdInput.placeholder = "/checkin";
  cmdInput.addEventListener("input", () => {
    c.command = cmdInput.value;
    markDirty("checkins", true);
  });
  cmdLabel.append(cmdInput);

  const chatLabel = document.createElement("label");
  chatLabel.className = "span-2";
  chatLabel.textContent = "签到群组数字 ID";
  const chatRow = document.createElement("div");
  chatRow.className = "field-action";
  const chatInput = document.createElement("input");
  chatInput.dataset.field = "chat_id";
  chatInput.value = c.chat_id;
  chatInput.placeholder = "-1001234567890";
  const pickChatBtn = document.createElement("button");
  pickChatBtn.type = "button";
  pickChatBtn.className = "btn-soft";
  pickChatBtn.textContent = "选择群组";
  const verifyChatBtn = document.createElement("button");
  verifyChatBtn.type = "button";
  verifyChatBtn.className = "btn-secondary";
  verifyChatBtn.textContent = "核对";
  chatRow.append(chatInput, pickChatBtn, verifyChatBtn);
  const chatHint = document.createElement("div");
  chatHint.className = "id-resolve-hint";
  const cachedChat = c.chat_id ? lookupEntity(c.account_id, "group", c.chat_id) : null;
  if (cachedChat?.name) chatHint.textContent = `已匹配群组：${cachedChat.name}`;
  chatLabel.append(chatRow, chatHint);

  chatInput.addEventListener("input", () => {
    c.chat_id = chatInput.value.trim();
    timeBadge.textContent = `${c.at || "09:00"} · ${c.chat_id || "未填群 ID"}`;
    markDirty("checkins", true);
    renderCheckinListPane();
  });

  pickChatBtn.addEventListener("click", async () => {
    const picked = await openGroupPicker({
      accountId: c.account_id,
      mode: "single",
      allowAccountSwitch: false,
      title: `选择签到群组（${accountNameById(c.account_id)}）`,
    });
    if (!picked?.item) return;
    c.chat_id = String(picked.item.id);
    chatInput.value = c.chat_id;
    timeBadge.textContent = `${c.at || "09:00"} · ${c.chat_id}`;
    if (!c.name.trim() && picked.item.name) {
      c.name = `${picked.item.name}签到`;
      nameInput.value = c.name;
      titleEl.textContent = c.name;
    }
    chatHint.textContent = `已选择：${picked.item.name || picked.item.id}`;
    markDirty("checkins", true);
    renderCheckinListPane();
  });

  verifyChatBtn.addEventListener("click", async () => {
    if (!c.chat_id.trim()) {
      toast("请先填写群组 ID", "error");
      return;
    }
    verifyChatBtn.disabled = true;
    chatHint.textContent = "正在核对群组…";
    try {
      const { data, cache } = await apiWithMeta("telegram/identify", {
        account_id: c.account_id,
        kind: "group",
        ids: [c.chat_id.trim()],
      });
      indexEntities(c.account_id, "group", data.items || []);
      const first = data.items?.[0];
      chatHint.textContent = !first
        ? "未返回结果"
        : first.error
          ? `${first.id}：${first.error}`
          : `已确认：${first.name || "（无名称）"}${cache === "HIT" ? " · 来自缓存" : ""}`;
    } catch (error) {
      chatHint.textContent = error.message;
    } finally {
      verifyChatBtn.disabled = false;
    }
  });

  mainGrid.append(nameLabel, accLabel, atLabel, cmdLabel, chatLabel);
  secMain.append(secMainHead, mainGrid);

  // Section B: Reply Verification
  const secReply = document.createElement("div");
  secReply.className = "inspector-section";
  const secReplyHead = document.createElement("div");
  secReplyHead.className = "inspector-section-head";
  secReplyHead.append(Object.assign(document.createElement("h4"), { textContent: "回复确认规则（可选）" }));

  const replyGrid = document.createElement("div");
  replyGrid.className = "form-grid";

  const respLabel = document.createElement("label");
  respLabel.className = "span-2";
  respLabel.textContent = "回复机器人 / 用户 ID（留空则仅记录命令已发送）";
  const respRow = document.createElement("div");
  respRow.className = "field-action";
  const respInput = document.createElement("input");
  respInput.dataset.field = "responder_id";
  respInput.value = c.responder_id;
  respInput.placeholder = "数字 ID，或点击右侧从群成员选取";
  const pickRespBtn = document.createElement("button");
  pickRespBtn.type = "button";
  pickRespBtn.className = "btn-soft";
  pickRespBtn.textContent = "从群成员选取";
  const verifyRespBtn = document.createElement("button");
  verifyRespBtn.type = "button";
  verifyRespBtn.className = "btn-secondary";
  verifyRespBtn.textContent = "核对";
  respRow.append(respInput, pickRespBtn, verifyRespBtn);
  const respHint = document.createElement("div");
  respHint.className = "id-resolve-hint";
  const cachedResp = c.responder_id ? lookupEntity(c.account_id, "user", c.responder_id) : null;
  if (cachedResp) {
    respHint.textContent = `已匹配：${cachedResp.name || cachedResp.id}${cachedResp.username ? ` (@${cachedResp.username})` : ""}`;
  }
  respLabel.append(respRow, respHint);

  respInput.addEventListener("input", () => {
    c.responder_id = respInput.value.trim();
    markDirty("checkins", true);
  });

  pickRespBtn.addEventListener("click", async () => {
    const picked = await openMemberPicker({
      accountId: c.account_id,
      chatId: c.chat_id,
      mode: "single",
      title: "选择签到回复机器人 / 用户",
    });
    if (!picked?.item) return;
    indexEntities(c.account_id, "user", [picked.item]);
    c.responder_id = String(picked.item.id);
    respInput.value = c.responder_id;
    respHint.textContent = `已选择：${picked.item.name || picked.item.id}${picked.item.username ? ` (@${picked.item.username})` : ""}`;
    markDirty("checkins", true);
  });

  verifyRespBtn.addEventListener("click", async () => {
    if (!c.responder_id.trim()) {
      toast("请先填写回复机器人 ID", "error");
      return;
    }
    verifyRespBtn.disabled = true;
    respHint.textContent = "正在核对 ID…";
    try {
      const { data, cache } = await apiWithMeta("telegram/identify", {
        account_id: c.account_id,
        kind: "user",
        ids: [c.responder_id.trim()],
      });
      indexEntities(c.account_id, "user", data.items || []);
      const first = data.items?.[0];
      respHint.textContent = !first
        ? "未返回结果"
        : first.error
          ? `${first.id}：${first.error}`
          : `已确认：${first.name || "（无名称）"}${first.username ? ` (@${first.username})` : ""}${cache === "HIT" ? " · 来自缓存" : ""}`;
    } catch (error) {
      respHint.textContent = error.message;
    } finally {
      verifyRespBtn.disabled = false;
    }
  });

  const timeoutLabel = document.createElement("label");
  timeoutLabel.textContent = "等待回复秒数（1–600）";
  const timeoutInput = document.createElement("input");
  timeoutInput.type = "number";
  timeoutInput.dataset.field = "timeout_seconds";
  timeoutInput.value = c.timeout_seconds;
  timeoutInput.addEventListener("input", () => {
    c.timeout_seconds = timeoutInput.value;
    markDirty("checkins", true);
  });
  timeoutLabel.append(timeoutInput);

  const { label: reqReplyLabel, input: reqReplyInput } = makeSwitchLabel(
    "仅匹配回复本次命令的消息",
    c.require_reply,
    "require_reply",
    "推荐开启，避免群内他人触发的回复被误判。"
  );
  reqReplyInput.addEventListener("change", () => {
    c.require_reply = reqReplyInput.checked;
    markDirty("checkins", true);
  });

  const succLabel = document.createElement("label");
  succLabel.textContent = "成功回复正则（可选）";
  const succInput = document.createElement("input");
  succInput.value = c.success_pattern;
  succInput.placeholder = "例如：签到成功|已签到";
  succInput.addEventListener("input", () => {
    c.success_pattern = succInput.value;
    markDirty("checkins", true);
  });
  succLabel.append(succInput);

  const failLabel = document.createElement("label");
  failLabel.textContent = "失败回复正则（可选）";
  const failInput = document.createElement("input");
  failInput.value = c.failure_pattern;
  failInput.placeholder = "例如：签到失败|无权限";
  failInput.addEventListener("input", () => {
    c.failure_pattern = failInput.value;
    markDirty("checkins", true);
  });
  failLabel.append(failInput);

  replyGrid.append(respLabel, timeoutLabel, reqReplyLabel, succLabel, failLabel);
  secReply.append(secReplyHead, replyGrid);

  // Footer
  const footer = document.createElement("div");
  footer.className = "inspector-footer";
  const leftFoot = document.createElement("div");
  leftFoot.className = "form-actions";

  const testBtn = document.createElement("button");
  testBtn.type = "button";
  testBtn.className = "btn-secondary btn-sm";
  testBtn.textContent = "测试签到";
  testBtn.addEventListener("click", async () => {
    const name = c.name.trim();
    if (!name) {
      toast("请先填写任务唯一名称", "error");
      return;
    }
    const unsavedNotice = dirtyPages.checkins ? "（提示：测试将使用上次已保存的配置，如有修改请先保存。）" : "";
    const ok = await modalConfirm(
      "真实发送签到测试",
      `将使用已保存的任务「${name}」向目标群真实发送签到命令并等待回复，不占用当天正式次数。${unsavedNotice}继续吗？`,
      { confirmText: "发送测试签到" }
    );
    if (!ok) return;
    testBtn.disabled = true;
    try {
      toast((await api("checkin-test", { name, account_id: c.account_id })).message, "success");
    } catch (error) {
      toast(error.message, "error");
    } finally {
      testBtn.disabled = false;
    }
  });

  const delBtn = document.createElement("button");
  delBtn.type = "button";
  delBtn.className = "btn-danger-soft btn-sm";
  delBtn.textContent = "移除任务";
  delBtn.addEventListener("click", async () => {
    const ok = await modalConfirm(
      "移除签到任务",
      `确认移除「${c.name || "未命名签到任务"}」吗？点击保存配置后生效。`,
      { confirmText: "确认移除", danger: true }
    );
    if (!ok) return;
    draftCheckins.splice(idx, 1);
    if (!draftCheckins.length) selectedCheckinIdx = -1;
    else if (selectedCheckinIdx >= draftCheckins.length) selectedCheckinIdx = draftCheckins.length - 1;
    markDirty("checkins", true);
    renderCheckinsWorkbench({ mobileShowDetail: false });
  });

  leftFoot.append(testBtn, delBtn);

  const saveFootBtn = document.createElement("button");
  saveFootBtn.type = "button";
  saveFootBtn.className = "btn-primary btn-sm";
  saveFootBtn.textContent = "保存全部签到配置";
  saveFootBtn.addEventListener("click", () => $("save-checkins").click());

  footer.append(leftFoot, saveFootBtn);
  inspector.append(head, secMain, secReply, footer);
  mount.append(mobileBar, inspector);
}

/* ---------- Accounts ---------- */
function saveSelectedAccounts() {
  const map = {};
  for (const id of ["login-account", "lookup-account", "history-account"]) {
    const el = $(id);
    if (el?.value) map[id] = el.value;
  }
  writeSessionJson(STORAGE_KEYS.accounts, map);
}

function renderAccounts() {
  const accounts = getAccounts();
  const list = $("account-list");
  list.replaceChildren();

  for (const account of accounts) {
    const authorized = Boolean(state.accounts?.find((item) => item.id === account.id)?.authorized);
    const row = document.createElement("div");
    row.className = "account-row";

    const avatar = document.createElement("div");
    avatar.className = "account-avatar";
    avatar.textContent = (account.name || "T").slice(0, 1).toUpperCase();

    const info = document.createElement("div");
    info.className = "account-info";

    const title = document.createElement("div");
    title.className = "account-title";
    const nameEl = document.createElement("b");
    nameEl.textContent = account.name;
    title.append(nameEl);

    if (account.id === "default") {
      const defTag = document.createElement("span");
      defTag.className = "badge-chip neutral";
      defTag.textContent = "默认";
      title.append(defTag);
    }

    const statusTag = document.createElement("span");
    statusTag.className = `badge-chip ${authorized ? "ok" : "warn"}`;
    statusTag.textContent = authorized ? "会话已登录" : "尚未登录";
    title.append(statusTag);

    const meta = document.createElement("small");
    meta.textContent = `ID：${account.id}`;
    info.append(title, meta);

    const actions = document.createElement("div");
    actions.className = "account-actions";

    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "btn-secondary btn-sm";
    edit.textContent = "重命名";
    edit.addEventListener("click", async () => {
      const nextName = await modalPrompt("重命名 Telegram 账号", "账号备注名称", {
        defaultValue: account.name,
        placeholder: "例如 个人主力号",
        confirmText: "保存名称",
      });
      if (!nextName || nextName === account.name) return;
      try {
        await saveConfig((config) => {
          config.accounts = config.accounts.map((item) =>
            item.id === account.id ? { ...item, name: nextName } : item
          );
        });
      } catch (error) {
        toast(error.message, "error");
      }
    });
    actions.append(edit);

    if (account.id !== "default") {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "btn-danger-soft btn-sm";
      remove.textContent = "删除";
      remove.addEventListener("click", async () => {
        if (
          (state.config.groups || []).some((x) => x.account_id === account.id) ||
          (state.config.checkins || []).some((x) => x.account_id === account.id) ||
          state.config.media_download?.account_id === account.id
        ) {
          toast("请先将该账号的群组、签到或媒体下载分配给其他账号。", "error");
          return;
        }
        const ok = await modalConfirm(
          "删除账号",
          `确认移除账号「${account.name}」吗？其本地登录会话文件会保留在服务器中。`,
          { confirmText: "确认删除", danger: true }
        );
        if (!ok) return;
        try {
          await saveConfig((config) => {
            config.accounts = config.accounts.filter((x) => x.id !== account.id);
          });
        } catch (error) {
          toast(error.message, "error");
        }
      });
      actions.append(remove);
    }

    row.append(avatar, info, actions);
    list.append(row);
  }

  const savedSelection = readSessionJson(STORAGE_KEYS.accounts, {});
  const validIds = new Set(accounts.map((a) => a.id));

  for (const id of ["login-account", "lookup-account", "history-account"]) {
    const select = $(id);
    if (!select) continue;
    const prev = select.value || savedSelection[id];
    select.replaceChildren();
    for (const account of accounts) {
      const option = document.createElement("option");
      option.value = account.id;
      option.textContent = account.name;
      select.append(option);
    }
    if (prev && validIds.has(prev)) {
      select.value = prev;
    }
  }
}

for (const id of ["login-account", "lookup-account", "history-account"]) {
  $(id)?.addEventListener("change", () => {
    saveSelectedAccounts();
    if (id === "lookup-account") restoreLookupForSelectedAccount();
  });
}

/* ---------- Login Countdown ---------- */
function startLoginCountdown() {
  clearInterval(loginCountdownTimer);
  loginExpiresAt = Date.now() + 5 * 60 * 1000;
  const pill = $("login-countdown");
  const tick = () => {
    const remaining = Math.max(0, Math.ceil((loginExpiresAt - Date.now()) / 1000));
    if (remaining <= 0) {
      clearInterval(loginCountdownTimer);
      pill.hidden = true;
      return;
    }
    const mins = Math.floor(remaining / 60);
    const secs = String(remaining % 60).padStart(2, "0");
    pill.textContent = `验证码有效 ${mins}:${secs}`;
    pill.classList.add("is-live");
    pill.hidden = false;
  };
  tick();
  loginCountdownTimer = window.setInterval(tick, 1000);
}

function stopLoginCountdown() {
  clearInterval(loginCountdownTimer);
  $("login-countdown").hidden = true;
}

/* ---------- Media Watch Chats Chips ---------- */
function renderMediaWatchChips() {
  const container = $("media-watch-chips");
  const input = $("media-watch-input");
  if (!container || !input) return;
  container.replaceChildren();

  const ids = input.value
    .replaceAll("，", ",")
    .split(",")
    .map((s) => s.trim())
    .filter((s) => /^-?\d+$/.test(s));

  const accountId = $("media-account-select")?.value || "default";
  if (!ids.length) {
    const empty = document.createElement("span");
    empty.className = "chip-empty";
    empty.textContent = "未配置自动监听的转发频道/群组。";
    container.append(empty);
    return;
  }

  for (const idStr of [...new Set(ids)]) {
    const chip = document.createElement("span");
    chip.className = "entity-chip";
    const entity = lookupEntity(accountId, "group", idStr);
    const nameEl = document.createElement("span");
    nameEl.className = "entity-chip-name";
    nameEl.textContent = entity?.name || `频道/群组 ${idStr}`;
    const idEl = document.createElement("span");
    idEl.className = "entity-chip-id";
    idEl.textContent = idStr;
    const rm = document.createElement("button");
    rm.type = "button";
    rm.className = "chip-remove";
    rm.textContent = "×";
    rm.addEventListener("click", () => {
      const remaining = ids.filter((x) => x !== idStr);
      input.value = [...new Set(remaining)].join(", ");
      renderMediaWatchChips();
    });
    chip.append(nameEl, idEl, rm);
    container.append(chip);
  }
}

$("media-watch-input")?.addEventListener("input", renderMediaWatchChips);
$("media-account-select")?.addEventListener("change", renderMediaWatchChips);
bindButton("media-pick-chats", async () => {
  const input = $("media-watch-input");
  const currentIds = input.value
    .replaceAll("，", ",")
    .split(",")
    .map((s) => s.trim())
    .filter((s) => /^-?\d+$/.test(s));
  const accountId = $("media-account-select")?.value || "default";
  const picked = await openGroupPicker({
    accountId,
    mode: "multi",
    initialSelectedIds: currentIds,
    allowAccountSwitch: false,
    title: "选择监听视频转发的频道 / 群组",
    confirmLabel: "应用选择",
  });
  if (!picked?.items) return;
  indexEntities(accountId, "group", picked.items);
  input.value = picked.items.map((x) => x.id).join(", ");
  renderMediaWatchChips();
});

bindButton("history-pick-group", async () => {
  const accountId = $("history-account")?.value || "default";
  const picked = await openGroupPicker({
    accountId,
    mode: "single",
    allowAccountSwitch: false,
    title: "选择要导入历史消息的群组",
  });
  if (!picked?.item) return;
  $("history-chat-id").value = String(picked.item.id);
});

/* ---------- Lookup Directory Page ---------- */
function renderLookupView(view) {
  currentLookupView = view;
  const panel = $("lookup-results-panel");
  if (!view || !Array.isArray(view.items)) {
    panel.hidden = true;
    return;
  }
  panel.hidden = false;
  $("lookup-results-title").textContent = view.title || "查询结果";
  setCachePill($("lookup-cache-badge"), view.cache, view.cachedAt);

  const query = ($("lookup-filter").value || "").trim().toLowerCase();
  const filtered = view.items.filter((item) => {
    if (!query) return true;
    const hay = `${item.id} ${item.name || ""} ${item.username || ""}`.toLowerCase();
    return hay.includes(query);
  });

  $("lookup-results-count").textContent =
    query && filtered.length !== view.items.length
      ? `${filtered.length} / ${view.items.length}`
      : String(view.items.length);

  const container = $("lookup-list");
  container.replaceChildren();

  if (!filtered.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = query ? "没有匹配筛选条件的条目。" : "没有可显示的记录。";
    container.append(empty);
    return;
  }

  for (const item of filtered) {
    const row = document.createElement("div");
    row.className = "lookup-row";

    const main = document.createElement("div");
    main.className = "lookup-row-main";

    const title = document.createElement("div");
    title.className = "lookup-row-title";
    const nameEl = document.createElement("b");
    nameEl.textContent = item.name || "（无名称）";
    title.append(nameEl);

    if (item.username) {
      const handle = document.createElement("span");
      handle.className = "badge-chip neutral";
      handle.textContent = `@${item.username}`;
      title.append(handle);
    }

    const meta = document.createElement("div");
    meta.className = "lookup-row-meta";
    const idChip = document.createElement("span");
    idChip.className = "mono-id";
    idChip.textContent = String(item.id);
    meta.append(idChip);

    main.append(title, meta);

    const actions = document.createElement("div");
    actions.className = "lookup-row-actions";

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn-secondary btn-sm";
    copyBtn.textContent = "复制 ID";
    copyBtn.addEventListener("click", () => copyText(item.id, " ID "));
    actions.append(copyBtn);

    if (view.itemKind === "group") {
      const membersBtn = document.createElement("button");
      membersBtn.type = "button";
      membersBtn.className = "btn-ghost btn-sm";
      membersBtn.textContent = "查成员";
      membersBtn.addEventListener("click", () => {
        $("members-form").elements.chat_id.value = String(item.id);
        fetchMembers(item.id, false);
      });
      actions.append(membersBtn);

      const addGroupBtn = document.createElement("button");
      addGroupBtn.type = "button";
      addGroupBtn.className = "btn-secondary btn-sm";
      addGroupBtn.textContent = "+ 监控";
      addGroupBtn.addEventListener("click", () => quickAddGroupFromLookup(item, view.accountId));
      actions.append(addGroupBtn);

      const addCheckinBtn = document.createElement("button");
      addCheckinBtn.type = "button";
      addCheckinBtn.className = "btn-ghost btn-sm";
      addCheckinBtn.textContent = "+ 签到";
      addCheckinBtn.addEventListener("click", () => quickAddCheckinFromLookup(item, view.accountId));
      actions.append(addCheckinBtn);
    } else if (view.itemKind === "user") {
      const watchBtn = document.createElement("button");
      watchBtn.type = "button";
      watchBtn.className = "btn-secondary btn-sm";
      watchBtn.textContent = "+ 关注";
      watchBtn.addEventListener("click", () => quickWatchUserFromLookup(item, view.accountId));
      actions.append(watchBtn);
    }

    row.append(main, actions);
    container.append(row);
  }
}

function restoreLookupForSelectedAccount() {
  const accountId = $("lookup-account").value || "default";
  const cached = getLookupEntry(accountId, "dialogs");
  if (cached) {
    renderLookupView(cached);
  } else if (currentLookupView && currentLookupView.accountId !== accountId) {
    $("lookup-results-panel").hidden = true;
    $("lookup-cache-badge").hidden = true;
  }
}

async function fetchDialogs(refresh = false) {
  const accountId = $("lookup-account").value || "default";
  const { items, cache, cachedAt } = await fetchDialogsData(accountId, refresh);
  const view = {
    mode: "dialogs",
    itemKind: "group",
    accountId,
    title: "账号已加入的群组 / 频道",
    items,
    cache,
    cachedAt,
  };
  $("lookup-filter").value = "";
  renderLookupView(view);
  toast(
    cache === "HIT"
      ? `已从缓存加载 ${items.length} 个群组（未中断任务服务）`
      : `已实时读取 ${items.length} 个群组并写入缓存`,
    "success"
  );
}

async function fetchMembers(chatId, refresh = false) {
  const accountId = $("lookup-account").value || "default";
  const { items, cache, cachedAt } = await fetchMembersData(accountId, chatId, refresh);
  const view = {
    mode: "members",
    itemKind: "user",
    accountId,
    chatId,
    title: `群组 ${chatId} 的成员列表（前 200 位）`,
    items,
    cache,
    cachedAt,
  };
  $("lookup-filter").value = "";
  renderLookupView(view);
  toast(
    cache === "HIT"
      ? `已从缓存加载 ${items.length} 位成员（未中断任务服务）`
      : `已实时读取 ${items.length} 位成员并写入缓存`,
    "success"
  );
}

function quickAddGroupFromLookup(item, accountId) {
  const existingIdx = draftGroups.findIndex((g) => String(g.id) === String(item.id));
  navigate("groups");
  if (existingIdx >= 0) {
    selectedGroupIdx = existingIdx;
    renderGroupsWorkbench({ mobileShowDetail: true });
    toast(`群组 ${item.name || item.id} 已在监控列表中，已为你定位。`, "info");
    return;
  }
  draftGroups.push(
    normalizeGroupDraft({
      id: item.id,
      name: item.name || "",
      account_id: accountId || "default",
      enabled: true,
    })
  );
  selectedGroupIdx = draftGroups.length - 1;
  markDirty("groups", true);
  renderGroupsWorkbench({ mobileShowDetail: true });
  toast(`已预填群组「${item.name || item.id}」，核对后请保存配置。`, "success");
}

function quickAddCheckinFromLookup(item, accountId) {
  navigate("checkins");
  draftCheckins.push(
    normalizeCheckinDraft({
      name: item.name ? `${item.name}签到` : "",
      chat_id: item.id,
      account_id: accountId || "default",
      enabled: true,
    })
  );
  selectedCheckinIdx = draftCheckins.length - 1;
  markDirty("checkins", true);
  renderCheckinsWorkbench({ mobileShowDetail: true });
  toast(`已预填签到群组「${item.name || item.id}」，补充命令后请保存配置。`, "success");
}

async function quickWatchUserFromLookup(userItem, accountId) {
  const targetIdx = await modalPickGroupForUser(userItem);
  if (targetIdx === null || targetIdx === undefined) return;
  const g = draftGroups[targetIdx];
  if (!g) return;
  indexEntities(accountId || g.account_id, "user", [userItem]);
  const uid = Number(userItem.id);
  if (Number.isSafeInteger(uid) && !g.watch_users.includes(uid)) {
    g.watch_users.push(uid);
    markDirty("groups", true);
  }
  selectedGroupIdx = targetIdx;
  navigate("groups");
  renderGroupsWorkbench({ mobileShowDetail: true });
  toast(`已将 ${userItem.name || userItem.id} 加入关注用户，请保存配置生效。`, "success");
}

/* ---------- AI Models Cache ---------- */
function getCachedAiModels(apiUrl) {
  if (!apiUrl) return null;
  if (aiModelsMem.has(apiUrl)) return aiModelsMem.get(apiUrl);
  const stored = readSessionJson(STORAGE_KEYS.aiModels, {});
  if (stored[apiUrl]) {
    aiModelsMem.set(apiUrl, stored[apiUrl]);
    return stored[apiUrl];
  }
  return null;
}

function saveCachedAiModels(apiUrl, entry) {
  if (!apiUrl) return;
  aiModelsMem.set(apiUrl, entry);
  const stored = readSessionJson(STORAGE_KEYS.aiModels, {});
  stored[apiUrl] = entry;
  writeSessionJson(STORAGE_KEYS.aiModels, stored);
}

function setModelOptions(models, selected = "") {
  const select = $("summary-model-select");
  select.replaceChildren();
  const placeholder = document.createElement("option");
  placeholder.value = "";
  placeholder.textContent = models.length ? `请选择模型（共 ${models.length} 个）` : "请先点击“读取模型”";
  select.append(placeholder);

  for (const model of models) {
    const option = document.createElement("option");
    option.value = model;
    option.textContent = model;
    select.append(option);
  }
  if (selected && !models.includes(selected)) {
    const option = document.createElement("option");
    option.value = selected;
    option.textContent = `${selected}（当前配置）`;
    select.append(option);
  }
  select.value = selected || "";
}

function aiFormValues(refresh = false) {
  return {
    api_url: $("summary-form").elements.api_url.value.trim(),
    model: $("summary-model-manual").value.trim() || $("summary-model-select").value,
    api_key: $("ai-form").elements.SUMMARY_API_KEY.value.trim(),
    refresh,
  };
}

async function loadAiModels(refresh = false) {
  const payload = aiFormValues(refresh);
  const { data, cache, cachedAt } = await apiWithMeta("ai/models", payload);
  const models = data.models || [];
  const entry = { models, cache, cachedAt: cachedAt || Date.now() };
  saveCachedAiModels(payload.api_url, entry);
  setModelOptions(models, $("summary-model-manual").value.trim());
  setCachePill($("ai-models-cache-badge"), cache, entry.cachedAt);
  if (!models.length) {
    toast("接口返回的模型列表为空", "error");
  } else {
    toast(
      cache === "HIT"
        ? `已从缓存加载 ${models.length} 个模型`
        : `已实时拉取 ${models.length} 个模型并缓存`,
      "success"
    );
  }
}

/* ---------- Backups & Cache Stats ---------- */
async function loadBackups() {
  const data = await api("backups");
  backupsLoaded = true;
  const form = $("backup-schedule-form");
  form.elements.enabled.checked = Boolean(data.schedule.enabled);
  syncStateToggle(form.elements.enabled);
  form.elements.at.value = data.schedule.at;

  const tz = state?.config?.timezone || "Asia/Shanghai";
  const keepDays = data.retention_days || 7;
  $("backup-next").textContent = data.next
    ? `已启用，每日 ${data.schedule.at}（${tz}，保留 ${keepDays} 天）；下次执行：${new Date(data.next).toLocaleString(undefined, { timeZone: tz })}`
    : `自动备份已关闭（手动备份同样仅保留最近 ${keepDays} 天）。`;

  const summary = $("backup-summary");
  if (summary) {
    const totalSize = data.total_size ?? data.items.reduce((acc, item) => acc + (item.size || 0), 0);
    summary.textContent = `共 ${data.items.length} 份 · ${formatBytes(totalSize)}`;
    summary.hidden = false;
  }

  const list = $("backup-list");
  list.replaceChildren();
  if (!data.items.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "暂无历史备份文件。";
    list.append(empty);
    return;
  }
  for (const item of data.items) {
    const row = document.createElement("div");
    row.className = `backup-item${item.size === 0 ? " is-corrupt" : ""}`;

    const link = document.createElement("a");
    link.href = `/api/backups/${encodeURIComponent(item.name)}`;
    link.className = "backup-item-link";
    link.title = `点击下载 · 创建时间：${new Date(item.created_at).toLocaleString()}`;

    const name = document.createElement("span");
    name.className = "backup-item-name";
    name.textContent = item.name;

    const size = document.createElement("span");
    size.className = "backup-item-size";
    size.textContent = item.size === 0 ? "0 B · 异常" : formatBytes(item.size);

    link.append(name, size);

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "icon-btn backup-delete-btn";
    delBtn.title = "删除此备份";
    delBtn.setAttribute("aria-label", `删除备份 ${item.name}`);
    delBtn.append(createSvg(ICONS.close));
    delBtn.addEventListener("click", async () => {
      const ok = await modalConfirm(
        "删除备份文件",
        `确认从服务器删除备份「${item.name}」（${formatBytes(item.size)}）吗？此操作不可恢复。`,
        { confirmText: "确认删除", danger: true }
      );
      if (!ok) return;
      delBtn.disabled = true;
      try {
        const res = await api("backups/delete", { name: item.name });
        await loadBackups();
        toast(res.message, "success");
      } catch (error) {
        toast(error.message, "error");
        delBtn.disabled = false;
      }
    });

    row.append(link, delBtn);
    list.append(row);
  }
}

async function loadCacheStats() {
  const data = await api("cache");
  cacheStatsLoaded = true;
  $("cache-stat-dialogs").textContent = String(data.telegram?.dialogs ?? 0);
  $("cache-stat-members").textContent = String(data.telegram?.members ?? 0);
  $("cache-stat-entities").textContent = String(
    (data.telegram?.entities ?? 0) + (data.telegram?.resolve ?? 0)
  );
  $("cache-stat-ai").textContent = String(data.ai_models ?? 0);
}

/* ---------- Main State Load ---------- */
function resetGroupsDraftFromState() {
  draftGroups = (state?.config?.groups || []).map(normalizeGroupDraft);
  if (!draftGroups.length) selectedGroupIdx = -1;
  else if (selectedGroupIdx < 0 || selectedGroupIdx >= draftGroups.length) selectedGroupIdx = 0;
  markDirty("groups", false);
  renderGroupsWorkbench();
}

function resetCheckinsDraftFromState() {
  draftCheckins = (state?.config?.checkins || []).map(normalizeCheckinDraft);
  if (!draftCheckins.length) selectedCheckinIdx = -1;
  else if (selectedCheckinIdx < 0 || selectedCheckinIdx >= draftCheckins.length) selectedCheckinIdx = 0;
  markDirty("checkins", false);
  renderCheckinsWorkbench();
}

let nodeSeekSettingsState = {
  mode: "requests",
  notify_on: "off",
  flaresolverr: { url: "http://127.0.0.1:8191/v1", timeout_seconds: 60, wait_seconds: 0, disable_media: true },
  cloudscraper: { connect_timeout_seconds: 10, read_timeout_seconds: 25, challenge_delay_seconds: 5 },
  browser: {
    timeout_seconds: 60,
    wait_seconds: 2,
    disable_media: false,
    ssh_host: "",
    ssh_port: 0,
    ssh_user: "",
  },
};
let nodeSeekEnvState = null;

const NODESEEK_MODE_LABELS = {
  requests: "普通 HTTPS",
  cloudscraper: "cloudscraper",
  flaresolverr: "FlareSolverr",
};

function closeNodeSeekEditor() {
  $("nodeseek-form").reset();
  $("nodeseek-editor").hidden = true;
}

function updateNodeSeekLoginFields() {
  const form = $("nodeseek-form");
  const usesCookie = form.elements.login_method.value === "cookie";
  $("nodeseek-cookie-field").hidden = !usesCookie;
  $("nodeseek-request-mode-field").hidden = !usesCookie;
  form.elements.cookie.disabled = !usesCookie;
  form.elements.request_mode.disabled = !usesCookie;
  form.elements.cookie.required = usesCookie && form.dataset.requiresCookie === "true";
}

function editNodeSeekAccount(account) {
  const form = $("nodeseek-form");
  form.reset();
  form.dataset.accountId = account?.id || "";
  form.dataset.requiresCookie = String(account?.login_method !== "cookie");
  if (account) fill("nodeseek-form", account);
  if (!account) form.elements.request_mode.value = "inherit";
  form.elements.cookie.placeholder = account?.login_method === "cookie"
    ? "已保存，会话更新时重新填写"
    : "session=… 或 token=…";
  updateNodeSeekLoginFields();
  $("nodeseek-editor-title").textContent = account ? "编辑 NodeSeek 账号" : "添加 NodeSeek 账号";
  $("nodeseek-editor").hidden = false;
  form.elements.name.focus();
}

function setNodeSeekFlareMediaMode(disableMedia) {
  const light = $("ns-flare-light");
  const full = $("ns-flare-full");
  if (!light || !full) return;
  light.classList.toggle("is-active", Boolean(disableMedia));
  light.setAttribute("aria-pressed", String(Boolean(disableMedia)));
  full.classList.toggle("is-active", !disableMedia);
  full.setAttribute("aria-pressed", String(!disableMedia));
}

function updateNodeSeekFetcherHint() {
  const mode = $("ns-fetcher-mode")?.value || "requests";
  const hints = {
    requests: "当前全局默认：普通 HTTPS 请求。最轻量，适合无验证或直连放行的环境。",
    cloudscraper: "当前全局默认：cloudscraper 轻量请求。无需浏览器服务，可处理部分 JS 校验，但不保证通过 Turnstile。",
    flaresolverr: "当前全局默认：FlareSolverr 浏览器请求。通过独立无头浏览器过盾并自动清理会话，内存占用相对较高。",
  };
  if ($("ns-fetcher-status")) {
    $("ns-fetcher-status").textContent = hints[mode] || hints.requests;
  }
}

function collectNodeSeekSettings() {
  return {
    mode: $("ns-fetcher-mode").value,
    notify_on: $("ns-notify-on").value,
    flaresolverr: {
      url: $("ns-flare-url").value.trim(),
      timeout_seconds: Number($("ns-flare-timeout").value),
      wait_seconds: Number($("ns-flare-wait").value),
      disable_media: $("ns-flare-light").getAttribute("aria-pressed") === "true",
    },
    cloudscraper: {
      connect_timeout_seconds: Number($("ns-cs-connect").value),
      read_timeout_seconds: Number($("ns-cs-read").value),
      challenge_delay_seconds: Number($("ns-cs-delay").value),
    },
    browser: {
      timeout_seconds: Number($("ns-browser-timeout").value),
      wait_seconds: Number($("ns-browser-wait").value),
      disable_media: $("ns-browser-disable-media").checked,
      ssh_host: $("ns-browser-ssh-host").value.trim(),
      ssh_port: Number($("ns-browser-ssh-port").value || 0),
      ssh_user: $("ns-browser-ssh-user").value.trim(),
    },
  };
}

function renderNodeSeekEnv(env) {
  const box = $("nodeseek-env-status");
  if (!box || !env) return;
  const pills = [];
  const addPill = (text, tone) => {
    const chip = document.createElement("span");
    chip.className = "badge-chip " + tone;
    chip.textContent = text;
    pills.push(chip);
  };
  addPill(
    env.browser_login_ready
      ? "本地远程登录环境就绪"
      : `远程登录缺少：${(env.missing_login || []).join("、")}`,
    env.browser_login_ready ? "ok" : "warn",
  );
  addPill(
    env.browser_checkin_ready
      ? "本地 Chromium 签到就绪"
      : `本地签到缺少：${(env.missing_checkin || []).join("、")}`,
    env.browser_checkin_ready ? "ok" : "warn",
  );
  addPill(
    env.cloudscraper_ready ? "cloudscraper 已就绪" : "cloudscraper 未安装",
    env.cloudscraper_ready ? "ok" : "err",
  );
  box.replaceChildren(...pills);
}

function applyNodeSeekSettings(settings, environment) {
  if (settings) {
    nodeSeekSettingsState = settings;
    $("ns-fetcher-mode").value = settings.mode || "requests";
    $("ns-notify-on").value = settings.notify_on || "off";
    const cs = settings.cloudscraper || {};
    $("ns-cs-connect").value = cs.connect_timeout_seconds ?? 10;
    $("ns-cs-read").value = cs.read_timeout_seconds ?? 25;
    $("ns-cs-delay").value = cs.challenge_delay_seconds ?? 5;
    const flare = settings.flaresolverr || {};
    $("ns-flare-url").value = flare.url || "http://127.0.0.1:8191/v1";
    $("ns-flare-timeout").value = flare.timeout_seconds ?? 60;
    $("ns-flare-wait").value = flare.wait_seconds ?? 0;
    setNodeSeekFlareMediaMode(flare.disable_media !== false);
    const br = settings.browser || {};
    $("ns-browser-timeout").value = br.timeout_seconds ?? 60;
    $("ns-browser-wait").value = br.wait_seconds ?? 2;
    $("ns-browser-disable-media").checked = Boolean(br.disable_media);
    $("ns-browser-ssh-host").value = br.ssh_host || "";
    $("ns-browser-ssh-port").value = br.ssh_port ?? 0;
    $("ns-browser-ssh-user").value = br.ssh_user || "";
    syncStateToggle($("ns-browser-disable-media"));
    updateNodeSeekFetcherHint();
  }
  if (environment) {
    nodeSeekEnvState = environment;
    renderNodeSeekEnv(environment);
  }
}

function fallbackBrowserHostname() {
  const host = window.location.hostname || "";
  if (!host || host === "localhost" || host === "127.0.0.1" || host === "::1") return "";
  return host;
}

function buildNodeSeekSshCommand(accountId, sshInfo, targetMode = "auto") {
  const detected = sshInfo?.detected || {};
  const override = sshInfo?.override || {};
  const runtime = sshInfo?.runtime || {};
  const cliPath = runtime.cli_path || "/opt/tg-butler/.venv/bin/tg-butler";
  const configPath = runtime.config_path || "/opt/tg-butler/config.yaml";
  const serviceUser = runtime.service_user || "tgbutler";

  let target = "";
  let port = Number(detected.port || 22);
  let effectiveUser = detected.user || "root";

  if (targetMode === "alias" && detected.hostname) {
    target = detected.hostname;
    port = 22;
    effectiveUser = "";
  } else if (targetMode === "auto" && override.ssh_host) {
    const customHost = override.ssh_host;
    const customUser = override.ssh_user || "";
    const customPort = Number(override.ssh_port || 0);
    if (customHost.includes("@")) {
      target = customHost;
    } else if (customUser) {
      target = `${customUser}@${customHost}`;
    } else if (customPort > 0 || customHost.includes(".") || customHost.includes(":")) {
      target = `${effectiveUser}@${customHost}`;
    } else {
      target = customHost;
    }
    port = customPort > 0 ? customPort : (customHost.includes(".") || customHost.includes(":") ? port : 22);
    effectiveUser = customUser || effectiveUser;
  } else {
    const host = detected.public_ip || fallbackBrowserHostname() || detected.hostname || "服务器地址";
    effectiveUser = override.ssh_user || detected.user || "root";
    port = Number(override.ssh_port || 0) || Number(detected.port || 22);
    target = host.includes("@") ? host : `${effectiveUser}@${host}`;
  }

  const portArg = port && port !== 22 ? `-p ${port} ` : "";
  const remotePrefix = effectiveUser && effectiveUser === serviceUser ? "" : `sudo -u ${serviceUser} `;
  const remoteCmd = `${remotePrefix}${cliPath} --config ${configPath} nodeseek-login ${accountId}`;
  return `ssh -o ExitOnForwardFailure=yes -t ${portArg}-L 127.0.0.1:15900:127.0.0.1:15900 ${target} "${remoteCmd}"`;
}

async function copyTextValue(text) {
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      /* fallback below */
    }
  }
  const helper = document.createElement("textarea");
  helper.value = text;
  helper.setAttribute("readonly", "");
  helper.style.position = "fixed";
  helper.style.opacity = "0";
  document.body.append(helper);
  helper.select();
  const ok = document.execCommand("copy");
  helper.remove();
  return ok;
}

function renderNodeSeekAccounts(accounts) {
  const list = $("nodeseek-accounts");
  const statusMeta = {
    pending: ["结果未确认", "warn"],
    success: ["签到成功", "ok"],
    already: ["已签到", "ok"],
    error: ["签到失败", "err"],
    blocked: ["待浏览器验证", "warn"],
    login_required: ["待重新登录", "warn"],
  };
  const stamp = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    dateStyle: "short",
    timeStyle: "short",
  });
  const cstDay = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Shanghai" });
  const todayCst = cstDay.format(new Date());
  if (!accounts.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state span-2";
    empty.textContent = "还没有 NodeSeek 账号。";
    list.replaceChildren(empty);
    return;
  }
  list.replaceChildren(...accounts.map((account) => {
    const card = $("nodeseek-account-template").content.cloneNode(true);
    const find = (key) => card.querySelector("[data-nodeseek-" + key + "]");
    const mode = account.mode === "random" ? "随机鸡腿" : "固定 5 个鸡腿";
    const usesBrowser = account.login_method === "browser";
    const browserNeeded = usesBrowser && !account.browser_ready;
    const reqMode = account.request_mode || "inherit";
    const effectiveMode = reqMode === "inherit" ? (nodeSeekSettingsState.mode || "requests") : reqMode;
    const methodLabel = usesBrowser
      ? "本地 Chromium 会话"
      : `Cookie · ${reqMode === "inherit" ? `跟随全局（${NODESEEK_MODE_LABELS[effectiveMode] || effectiveMode}）` : (NODESEEK_MODE_LABELS[reqMode] || reqMode)}`;
    find("name").textContent = account.name;
    find("plan").textContent = account.enabled
      ? `每天 ${account.at} · ${mode} · ${methodLabel}`
      : `自动签到已关闭 · ${mode} · ${methodLabel}`;
    const [label, tone] = statusMeta[account.last?.status]
      || (browserNeeded ? ["待浏览器登录", "warn"] : ["尚未签到", "neutral"]);
    find("status").className = "badge-chip " + tone;
    find("status").textContent = label;
    if (account.last) {
      const date = stamp.format(new Date(account.last.attempted_at));
      find("detail").textContent = `${date} · ${account.last.message}`;
    }

    const completedToday = Boolean(
      account.last
      && ["success", "already"].includes(account.last.status)
      && cstDay.format(new Date(account.last.attempted_at)) === todayCst,
    );
    const path = "nodeseek/accounts/" + account.id;
    const run = find("run");
    run.disabled = browserNeeded;
    run.textContent = completedToday ? "今日已签" : "立即签到";
    run.className = `${completedToday ? "btn-secondary" : "btn-primary"} btn-sm`;
    if (completedToday) {
      run.title = "今日已完成签到，点击不会重复请求或重复发送通知";
    }
    run.addEventListener("click", () => withLoading(run, async () => {
      const result = await api(path + "/run", {});
      await loadNodeSeek();
      if (result.skipped_duplicate) {
        toast(`今日已完成签到，未重复提交（${result.message}）`, "info");
      } else {
        toast(result.message, ["success", "already"].includes(result.status) ? "success" : "error");
      }
    }));
    const login = find("login");
    login.hidden = !usesBrowser;
    login.addEventListener("click", () => withLoading(login, async () => {
      const sshInfo = await api("nodeseek/ssh-info");
      const detected = sshInfo.detected || {};
      const override = sshInfo.override || {};
      const hasAlias = Boolean(detected.hostname && detected.hostname !== detected.public_ip);

      const guide = document.createElement("p");
      guide.textContent = "已自动检测服务器连接参数。点击右侧「复制命令」并在电脑终端运行，再打开终端显示的本地地址登录 NodeSeek，完成后从 Chromium 的 ⋮ 菜单选择 Exit 退出。";

      const meta = document.createElement("p");
      meta.className = "muted";
      const metaParts = [];
      if (detected.public_ip) metaParts.push(`公网 IP ${detected.public_ip}`);
      if (detected.port) metaParts.push(`SSH 端口 ${detected.port}`);
      if (detected.user) metaParts.push(`用户 ${detected.user}`);
      if (detected.hostname) metaParts.push(`主机名 ${detected.hostname}`);
      if (override.ssh_host) metaParts.push(`已配置覆盖主机 ${override.ssh_host}`);
      meta.textContent = metaParts.length ? `自动检测：${metaParts.join(" · ")}` : "";

      const command = document.createElement("input");
      command.readOnly = true;
      command.setAttribute("aria-label", "打开服务器浏览器的 SSH 命令");
      command.value = buildNodeSeekSshCommand(account.id, sshInfo, "auto");
      command.addEventListener("focus", () => command.select());

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn-primary btn-sm";
      copyBtn.textContent = "复制命令";
      copyBtn.addEventListener("click", async () => {
        if (await copyTextValue(command.value)) {
          toast("已复制 SSH 登录命令，可直接粘贴到终端执行。", "success");
        } else {
          command.select();
          toast("请按 Ctrl+C 复制选中的命令。", "info");
        }
      });

      const cmdRow = document.createElement("div");
      cmdRow.className = "nodeseek-ssh-row";
      cmdRow.append(command, copyBtn);

      const nodes = [guide];
      if (meta.textContent) nodes.push(meta);
      nodes.push(cmdRow);

      if (hasAlias && !override.ssh_host) {
        const modeBar = document.createElement("div");
        modeBar.className = "form-actions";
        const directBtn = document.createElement("button");
        directBtn.type = "button";
        directBtn.className = "btn-secondary btn-sm";
        directBtn.textContent = `使用公网直连 (${detected.public_ip || fallbackBrowserHostname()})`;
        directBtn.addEventListener("click", () => {
          command.value = buildNodeSeekSshCommand(account.id, sshInfo, "direct");
        });
        const aliasBtn = document.createElement("button");
        aliasBtn.type = "button";
        aliasBtn.className = "btn-secondary btn-sm";
        aliasBtn.textContent = `改用 SSH 别名 (${detected.hostname})`;
        aliasBtn.addEventListener("click", () => {
          command.value = buildNodeSeekSshCommand(account.id, sshInfo, "alias");
        });
        modeBar.append(directBtn, aliasBtn);
        nodes.push(modeBar);
      }

      if (nodeSeekEnvState && !nodeSeekEnvState.browser_login_ready) {
        const warn = document.createElement("p");
        warn.className = "muted";
        warn.textContent = `当前服务器缺少浏览器登录依赖：${nodeSeekEnvState.missing_login.join("、")}。`;
        nodes.push(warn);
      }
      openModal({ title: "登录 NodeSeek 官网", bodyNodes: nodes, hideFooter: true });
    }));
    find("edit").addEventListener("click", () => editNodeSeekAccount(account));
    const remove = find("remove");
    remove.addEventListener("click", () => withLoading(remove, async () => {
      if (!await modalConfirm("移除 NodeSeek 账号", `移除「${account.name}」及服务器上保存的登录会话？`, {
        confirmText: "移除账号",
        danger: true,
      })) return;
      const result = await api(path + "/delete", {});
      if ($("nodeseek-form").dataset.accountId === account.id) closeNodeSeekEditor();
      await loadNodeSeek();
      toast(result.message, "success");
    }));
    return card;
  }));
}

async function loadNodeSeek() {
  const [{ accounts }, settingsData] = await Promise.all([
    api("nodeseek"),
    api("nodeseek/settings"),
  ]);
  applyNodeSeekSettings(settingsData.settings, settingsData.environment);
  renderNodeSeekAccounts(accounts);
}

bindButton("nodeseek-add", () => editNodeSeekAccount(null));
bindButton("nodeseek-refresh", loadNodeSeek);
bindButton("nodeseek-cancel", closeNodeSeekEditor);
bindButton("nodeseek-env-refresh", async () => {
  const settingsData = await api("nodeseek/settings");
  applyNodeSeekSettings(settingsData.settings, settingsData.environment);
  toast("已刷新 NodeSeek 环境依赖状态。", "success");
});
$("nodeseek-form").elements.login_method.addEventListener("change", updateNodeSeekLoginFields);
bindForm("nodeseek-form", async (values, form) => {
  const id = form.dataset.accountId;
  const result = await api(id ? "nodeseek/accounts/" + id : "nodeseek/accounts", {
    ...values,
    enabled: form.elements.enabled.checked,
  });
  closeNodeSeekEditor();
  await loadNodeSeek();
  toast(result.message, "success");
});

$("ns-fetcher-mode")?.addEventListener("change", updateNodeSeekFetcherHint);
$("ns-flare-light")?.addEventListener("click", () => setNodeSeekFlareMediaMode(true));
$("ns-flare-full")?.addEventListener("click", () => setNodeSeekFlareMediaMode(false));

bindForm("nodeseek-settings-form", async () => {
  const result = await api("nodeseek/settings", collectNodeSeekSettings());
  nodeSeekSettingsState = result.settings;
  await loadNodeSeek();
  toast(result.message, "success");
});

bindButton("ns-flare-test", async () => {
  const result = await api("nodeseek/flaresolverr/test", {
    url: $("ns-flare-url").value.trim(),
  });
  $("ns-flare-health").textContent = `版本 ${result.version}：${result.message}`;
  toast(`FlareSolverr ${result.version} 连接成功。`, "success");
});

function formatProbeSummary(result) {
  const parts = [
    `${result.target_name} · ${NODESEEK_MODE_LABELS[result.mode] || result.mode}`,
    `HTTP ${result.status_code}`,
    `耗时 ${result.elapsed_ms} ms`,
    `大小 ${result.response_bytes} B`,
    `标题：${result.title}`,
  ];
  if (result.library_version) parts.push(`cloudscraper ${result.library_version}`);
  if (result.peak_memory_mb) parts.push(`峰值内存 ${result.peak_memory_mb} MiB`);
  if (result.cf_ray) parts.push(`Ray ID ${result.cf_ray}`);
  return `${result.message}（${parts.join(" · ")}）`;
}

bindButton("ns-probe-cloudscraper", async () => {
  const box = $("ns-probe-result");
  box.hidden = false;
  box.className = "nodeseek-probe-result muted";
  box.textContent = "正在通过 cloudscraper 测试访问…";
  try {
    const result = await api("nodeseek/probe", {
      mode: "cloudscraper",
      target: $("ns-probe-target").value,
      settings: collectNodeSeekSettings(),
    });
    box.className = `nodeseek-probe-result ${result.ok ? "is-ok" : "is-err"}`;
    box.textContent = formatProbeSummary(result);
    toast(result.message, result.ok ? "success" : "error");
  } catch (error) {
    box.className = "nodeseek-probe-result is-err";
    box.textContent = error.message;
    throw error;
  }
});

bindButton("ns-probe-flare", async () => {
  $("ns-flare-health").textContent = "正在通过 FlareSolverr 测试访问 NodeSeek…";
  try {
    const result = await api("nodeseek/probe", {
      mode: "flaresolverr",
      target: "nodeseek",
      settings: collectNodeSeekSettings(),
    });
    const summary = formatProbeSummary(result);
    $("ns-flare-health").textContent = summary;
    toast(result.message, result.ok ? "success" : "error");
  } catch (error) {
    $("ns-flare-health").textContent = error.message;
    throw error;
  }
});

async function load({ preserveDirty = false } = {}) {
  state = await api("state");
  lastSyncAt = Date.now();
  $("login").hidden = true;
  $("dashboard").hidden = false;

  const syncMeta = $("sync-meta");
  syncMeta.textContent = `同步于 ${formatTime(lastSyncAt)}`;
  syncMeta.hidden = false;

  const config = state.config;
  const summary = config.summary || {};
  const serviceActive = state.service === "active";

  const setStatusPill = (id, active, onText, offText) => {
    const el = $(id);
    el.className = `status-pill${active ? "" : " off"}`;
    const spans = el.querySelectorAll("span");
    if (spans[1]) spans[1].textContent = active ? onText : offText;
  };
  setStatusPill("service-badge", serviceActive, "任务运行中", "任务未运行");
  setStatusPill("service-panel-dot", serviceActive, "在线", "离线");
  $("service-state-card").textContent = serviceActive ? "运行中" : "未运行";

  const groups = config.groups || [];
  const checkins = config.checkins || [];
  const enabledGroups = groups.filter((g) => g.enabled !== false).length;
  const enabledCheckins = checkins.filter((c) => c.enabled !== false).length;

  $("count-groups").textContent = String(groups.length);
  $("count-groups-sub").textContent = `已启用 ${enabledGroups} 个监控群组`;
  $("nav-count-groups").textContent = String(groups.length);

  $("count-checkins").textContent = String(checkins.length);
  $("count-checkins-sub").textContent = `已启用 ${enabledCheckins} 个签到任务`;
  $("nav-count-checkins").textContent = String(checkins.length);

  $("summary-time").textContent = summary.enabled === false ? "已关闭" : summary.at || "00:05";
  $("timezone-label").textContent = config.timezone || "Asia/Shanghai";

  fill("application-form", { TG_API_ID: state.credentials.TG_API_ID || "", TG_API_HASH: "" });
  fill("monitor-notification-form", {
    TG_MONITOR_NOTIFY_CHAT_ID:
      state.credentials.TG_MONITOR_NOTIFY_CHAT_ID || state.credentials.TG_NOTIFY_CHAT_ID || "",
    TG_MONITOR_BOT_TOKEN: "",
  });
  fill("report-notification-form", {
    TG_REPORT_NOTIFY_CHAT_ID:
      state.credentials.TG_REPORT_NOTIFY_CHAT_ID || state.credentials.TG_NOTIFY_CHAT_ID || "",
    TG_REPORT_BOT_TOKEN: "",
  });
  fill("media-notification-form", {
    TG_MEDIA_NOTIFY_CHAT_ID: state.credentials.TG_MEDIA_NOTIFY_CHAT_ID || "",
    TG_MEDIA_BOT_TOKEN: "",
  });

  for (const [formId, key] of [
    ["application-form", "TG_API_HASH"],
    ["monitor-notification-form", "TG_MONITOR_BOT_TOKEN"],
    ["report-notification-form", "TG_REPORT_BOT_TOKEN"],
    ["media-notification-form", "TG_MEDIA_BOT_TOKEN"],
    ["ai-form", "SUMMARY_API_KEY"],
  ]) {
    $(formId).elements.namedItem(key).placeholder = state.configured[key]
      ? "已保存 · 留空保留原值"
      : "尚未设置";
  }

  fill("summary-form", {
    enabled: true,
    at: "00:05",
    max_messages: 500,
    max_chars: 30000,
    ...summary,
  });

  const cachedModels = getCachedAiModels(summary.api_url || "");
  if (cachedModels) {
    setModelOptions(cachedModels.models, summary.model || "");
    setCachePill($("ai-models-cache-badge"), cachedModels.cache, cachedModels.cachedAt);
  } else {
    setModelOptions([], summary.model || "");
  }

  fill("system-form", {
    timezone: config.timezone || "Asia/Shanghai",
    retention_days: config.retention_days || 30,
    queue_size: (config.notifications || {}).queue_size || 500,
  });

  const media = config.media_download || {};
  const navMediaCount = $("nav-count-media");
  if (navMediaCount) navMediaCount.textContent = media.enabled ? "开" : "关";
  const mediaSelect = $("media-account-select");
  if (mediaSelect) {
    const accounts = getAccounts();
    mediaSelect.replaceChildren(
      ...accounts.map((a) => {
        const opt = document.createElement("option");
        opt.value = a.id;
        opt.textContent = a.name ? `${a.name} (${a.id})` : a.id;
        return opt;
      })
    );
  }
  fill("media-download-form", {
    enabled: Boolean(media.enabled),
    bot_link_enabled: media.bot_link_enabled !== false,
    account_id: media.account_id || "default",
    download_dir: media.download_dir || "downloads",
    max_concurrent: media.max_concurrent || 2,
    watch_chat_ids: (media.watch_chat_ids || []).join(", "),
  });
  renderMediaWatchChips();

  renderAccounts();
  renderOverviewAccounts();
  renderReadiness();
  renderRuns();

  if (!preserveDirty || !dirtyPages.groups) resetGroupsDraftFromState();
  else renderGroupsWorkbench();

  if (!preserveDirty || !dirtyPages.checkins) resetCheckinsDraftFromState();
  else renderCheckinsWorkbench();

  if (currentPage === "settings") {
    await Promise.all([loadBackups().catch(() => {}), loadCacheStats().catch(() => {})]);
  }
  if (currentPage === "logs") {
    await loadRuntimeLogs().catch(() => {});
  }
  if (currentPage === "media") {
    await Promise.all([loadDriveRules().catch(() => {}), loadMediaHealthSummary().catch(() => {})]);
  }
  if (currentPage === "nodeseek") await loadNodeSeek();
  if (currentPage !== "logs" && currentPage !== "media") {
    refreshRuntimeNavBadge().catch(() => {});
  }
}

async function saveConfig(change, { clearDirtyPage = null } = {}) {
  const config = structuredClone(state.config);
  change(config);
  const result = await api("config", { config, revision: state.revision });
  if (clearDirtyPage) markDirty(clearDirtyPage, false);
  await load({ preserveDirty: true });
  toast(result.message, "success");
}

/* ---------- Wire Static Switches, Tabs & Filters ---------- */
for (const input of document.querySelectorAll(
  '#summary-form input[type="checkbox"], #ai-form input[type="checkbox"], #media-notification-form input[type="checkbox"], #backup-schedule-form input[type="checkbox"], #media-download-form input[type="checkbox"]'
)) {
  addStateToggle(input);
}

for (const button of document.querySelectorAll("[data-page]")) {
  button.addEventListener("click", () => navigate(button.dataset.page));
}

for (const btn of document.querySelectorAll("[data-runs-filter]")) {
  btn.addEventListener("click", () => {
    currentRunsFilter = btn.dataset.runsFilter;
    document.querySelectorAll("[data-runs-filter]").forEach((tab) => {
      const active = tab === btn;
      tab.classList.toggle("is-active", active);
      tab.setAttribute("aria-selected", String(active));
    });
    renderRuns();
  });
}

for (const tab of document.querySelectorAll("[data-settings-tab]")) {
  tab.addEventListener("click", () => {
    currentSettingsTab = tab.dataset.settingsTab;
    document.querySelectorAll("[data-settings-tab]").forEach((t) => {
      const active = t === tab;
      t.classList.toggle("is-active", active);
      t.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll("[data-settings-pane]").forEach((pane) => {
      pane.hidden = pane.dataset.settingsPane !== currentSettingsTab;
    });
    if (currentSettingsTab === "backups" && !backupsLoaded) loadBackups().catch(() => {});
    if (currentSettingsTab === "security" && !cacheStatsLoaded) loadCacheStats().catch(() => {});
  });
}

for (const btn of document.querySelectorAll("[data-group-filter]")) {
  btn.addEventListener("click", () => {
    groupStatusFilter = btn.dataset.groupFilter;
    document.querySelectorAll("[data-group-filter]").forEach((t) => {
      t.classList.toggle("is-active", t === btn);
    });
    renderGroupListPane();
  });
}

$("group-search")?.addEventListener("input", (e) => {
  groupSearchQuery = e.target.value;
  renderGroupListPane();
});

$("checkin-search")?.addEventListener("input", (e) => {
  checkinSearchQuery = e.target.value;
  renderCheckinListPane();
});

/* ---------- Workbench Actions (Groups & Checkins) ---------- */
bindButton("add-group-from-dialogs", async () => {
  const existingIds = draftGroups.map((g) => g.id).filter(Boolean);
  const picked = await openGroupPicker({
    accountId: $("lookup-account")?.value || "default",
    mode: "multi",
    existingGroupIds: existingIds,
    allowAccountSwitch: true,
    title: "从账号群组批量添加监控",
    confirmLabel: "添加到监控",
  });
  if (!picked?.items?.length) return;
  let added = 0;
  let firstNewIdx = -1;
  for (const item of picked.items) {
    const idStr = String(item.id);
    const exists = draftGroups.findIndex((g) => String(g.id) === idStr);
    if (exists >= 0) {
      if (firstNewIdx < 0) firstNewIdx = exists;
      continue;
    }
    draftGroups.push(
      normalizeGroupDraft({
        id: item.id,
        name: item.name || "",
        account_id: picked.accountId || "default",
        enabled: true,
      })
    );
    if (firstNewIdx < 0) firstNewIdx = draftGroups.length - 1;
    added += 1;
  }
  if (firstNewIdx >= 0) selectedGroupIdx = firstNewIdx;
  if (added > 0) {
    markDirty("groups", true);
    toast(`已添加 ${added} 个监控群组，继续设置关注用户后请保存配置。`, "success");
  } else {
    toast("所选群组均已在监控列表中。", "info");
  }
  renderGroupsWorkbench({ mobileShowDetail: true });
});

bindButton("add-group", () => {
  draftGroups.push(normalizeGroupDraft({ enabled: true }));
  selectedGroupIdx = draftGroups.length - 1;
  markDirty("groups", true);
  renderGroupsWorkbench({ mobileShowDetail: true });
  $("group-editor-mount").querySelector('[data-field="id"]')?.focus();
});

bindButton("save-groups", async () => {
  const payloads = [];
  for (let i = 0; i < draftGroups.length; i++) {
    try {
      payloads.push(serializeGroupPayload(draftGroups[i]));
    } catch (error) {
      selectedGroupIdx = i;
      renderGroupsWorkbench({ mobileShowDetail: true });
      $("group-editor-mount").querySelector('[data-field="id"]')?.focus();
      throw error;
    }
  }
  await saveConfig(
    (config) => {
      config.groups = payloads;
    },
    { clearDirtyPage: "groups" }
  );
});

bindButton("add-checkin-from-dialogs", async () => {
  const picked = await openGroupPicker({
    accountId: $("lookup-account")?.value || "default",
    mode: "single",
    allowAccountSwitch: true,
    title: "选择要创建签到的群组",
  });
  if (!picked?.item) return;
  draftCheckins.push(
    normalizeCheckinDraft({
      name: picked.item.name ? `${picked.item.name}签到` : "",
      chat_id: picked.item.id,
      account_id: picked.accountId || "default",
      enabled: true,
    })
  );
  selectedCheckinIdx = draftCheckins.length - 1;
  markDirty("checkins", true);
  renderCheckinsWorkbench({ mobileShowDetail: true });
  toast(`已预填群组「${picked.item.name || picked.item.id}」，请核对命令后保存配置。`, "success");
});

bindButton("add-checkin", () => {
  draftCheckins.push(normalizeCheckinDraft({ enabled: true }));
  selectedCheckinIdx = draftCheckins.length - 1;
  markDirty("checkins", true);
  renderCheckinsWorkbench({ mobileShowDetail: true });
  $("checkin-editor-mount").querySelector('[data-field="name"]')?.focus();
});

bindButton("save-checkins", async () => {
  const payloads = [];
  for (let i = 0; i < draftCheckins.length; i++) {
    try {
      payloads.push(serializeCheckinPayload(draftCheckins[i]));
    } catch (error) {
      selectedCheckinIdx = i;
      renderCheckinsWorkbench({ mobileShowDetail: true });
      $("checkin-editor-mount").querySelector('[data-field="name"], [data-field="chat_id"]')?.focus();
      throw error;
    }
  }
  await saveConfig(
    (config) => {
      config.checkins = payloads;
    },
    { clearDirtyPage: "checkins" }
  );
});

$("dirty-save").addEventListener("click", () => {
  if (currentPage === "groups") $("save-groups").click();
  else if (currentPage === "checkins") $("save-checkins").click();
});

$("dirty-discard").addEventListener("click", async () => {
  const ok = await modalConfirm("放弃未保存更改", "将还原为上次保存的配置，当前未保存的修改会丢失。继续吗？", {
    confirmText: "放弃更改",
    danger: true,
  });
  if (!ok) return;
  if (currentPage === "groups") resetGroupsDraftFromState();
  else if (currentPage === "checkins") resetCheckinsDraftFromState();
  toast("已还原为已保存的配置", "info");
});

/* ---------- Bind Forms & Global Controls ---------- */
bindForm("login-form", async (data, form) => {
  const result = await api("login", data);
  csrf = result.csrf;
  $("logged-user").textContent = result.username;
  $("user-avatar").textContent = (result.username || "A").slice(0, 1).toUpperCase();
  fill("admin-form", { username: result.username });
  form.reset();
  const initialHash = location.hash.replace(/^#/, "");
  navigate(VALID_PAGES.has(initialHash) ? initialHash : "overview", { pushHash: true });
  await load();
});

bindButton("logout", async () => {
  await api("logout", {});
  clearBrowserCaches();
  location.reload();
});

bindButton("refresh", async (btn) => {
  const icon = btn.querySelector(".btn-icon");
  icon?.classList.add("is-spinning");
  try {
    await load({ preserveDirty: true });
    if (currentPage === "settings") {
      await Promise.all([loadBackups(), loadCacheStats()]);
    }
    toast("最新状态已同步", "success");
  } finally {
    icon?.classList.remove("is-spinning");
  }
});

for (const [id, section] of [
  ["application-form", "application"],
  ["monitor-notification-form", "monitor"],
  ["report-notification-form", "report"],
  ["media-notification-form", "media"],
  ["ai-form", "ai"],
]) {
  bindForm(id, async (data, form) => {
    if (section === "ai") data.clear_key = Boolean(form.elements.clear_key?.checked);
    if (section === "media") data.clear_media = false;
    const result = await api("credentials/" + section, data);
    form.querySelectorAll("input[type=password]").forEach((input) => (input.value = ""));
    if (section === "ai" && form.elements.clear_key) {
      form.elements.clear_key.checked = false;
      syncStateToggle(form.elements.clear_key);
      aiModelsMem.clear();
    }
    await load({ preserveDirty: true });
    toast(result.message, "success");
  });
}

for (const [id, action] of [
  ["send-code-form", "send-code"],
  ["verify-code-form", "verify-code"],
  ["password-form", "password"],
  ["members-form", "members"],
  ["history-form", "history"],
  ["group-resolve-form", "resolve"],
  ["user-resolve-form", "resolve"],
]) {
  bindForm(id, async (data, form) => {
    if (action === "members") {
      await fetchMembers(data.chat_id, false);
      return;
    }
    data.account_id =
      action === "history"
        ? $("history-account").value
        : action === "resolve"
          ? $("lookup-account").value
          : $("login-account").value;

    const { data: result, cache, cachedAt } = await apiWithMeta("telegram/" + action, data);
    if (action === "resolve") {
      indexEntities(data.account_id, result.kind, [result]);
      const view = {
        mode: "resolve",
        itemKind: result.kind,
        accountId: data.account_id,
        reference: data.reference,
        kind: data.kind,
        title: result.kind === "group" ? "群组解析结果" : "用户解析结果",
        items: [{ id: result.id, name: result.name, username: result.username }],
        cache,
        cachedAt: cachedAt || Date.now(),
      };
      $("lookup-filter").value = "";
      renderLookupView(view);
      toast(
        `${result.kind === "group" ? "群组" : "用户"} ID：${result.id}${cache === "HIT" ? "（来自缓存）" : ""}`,
        "success"
      );
    } else if (action === "history") {
      $("history-status").textContent = result.message;
      toast(result.message, "success");
    } else {
      $("telegram-status").textContent = result.message;
      $("password-form").hidden = result.status !== "password";
      if (action === "send-code" && result.status === "code") startLoginCountdown();
      if (result.status === "authorized") {
        stopLoginCountdown();
        form.reset();
        await load({ preserveDirty: true });
      } else if (action !== "send-code") {
        form.reset();
      }
      toast(result.message, "success");
    }
  });
}

bindButton("dialogs", () => fetchDialogs(false));
bindButton("dialogs-refresh", () => fetchDialogs(true));

bindButton("lookup-refresh-current", async () => {
  if (!currentLookupView) return;
  if (currentLookupView.mode === "dialogs") {
    await fetchDialogs(true);
  } else if (currentLookupView.mode === "members") {
    await fetchMembers(currentLookupView.chatId, true);
  } else if (currentLookupView.mode === "resolve") {
    const { data: result, cache, cachedAt } = await apiWithMeta("telegram/resolve", {
      account_id: currentLookupView.accountId,
      kind: currentLookupView.kind,
      reference: currentLookupView.reference,
      refresh: true,
    });
    indexEntities(currentLookupView.accountId, result.kind, [result]);
    renderLookupView({
      ...currentLookupView,
      items: [{ id: result.id, name: result.name, username: result.username }],
      cache,
      cachedAt: cachedAt || Date.now(),
    });
    toast("已强制刷新解析结果", "success");
  }
});

$("lookup-clear-view").addEventListener("click", () => {
  currentLookupView = null;
  $("lookup-results-panel").hidden = true;
  $("lookup-cache-badge").hidden = true;
});

$("lookup-filter").addEventListener("input", () => {
  if (currentLookupView) renderLookupView(currentLookupView);
});

bindButton("monitor-notify-test", async () =>
  toast((await api("notify-test", { role: "monitor" })).message, "success")
);
bindButton("report-notify-test", async () =>
  toast((await api("notify-test", { role: "report" })).message, "success")
);
bindButton("media-notify-test", async () =>
  toast((await api("notify-test", { role: "media" })).message, "success")
);
bindButton("fetch-models", () => loadAiModels(false));
bindButton("refresh-models", () => loadAiModels(true));
bindButton("test-ai", async () => toast((await api("ai/test", aiFormValues())).message, "success"));

bindButton("test-summary", async () => {
  const ok = await modalConfirm(
    "发送测试日报",
    "将发送前一自然日的测试日报到通知机器人，且不会记录为正式日报。继续吗？",
    { confirmText: "立即发送" }
  );
  if (!ok) return;
  toast((await api("summary-test", {})).message, "success");
});

bindButton("update-project", async (button) => {
  if (button.dataset.docker === "true") {
    const message =
      "请在宿主机项目目录执行：docker compose up -d --build；或输入 bu，选择 6. 更新项目。";
    $("service-output-wrap").hidden = false;
    $("service-output").textContent = message;
    toast(message, "info");
    return;
  }
  const ok = await modalConfirm(
    "更新 TG-Butler",
    "将拉取最新代码并重启服务，现有配置、凭据与数据会保留。提交后页面将在 10 秒后自动刷新，继续吗？",
    { confirmText: "开始更新" }
  );
  if (!ok) return;
  const result = await api("update", {});
  $("service-output-wrap").hidden = false;
  $("service-output").textContent = result.message;
  toast("更新已开始，页面将在 10 秒后自动刷新。", "info");
  window.setTimeout(() => window.location.reload(), 10000);
});

$("copy-service-output").addEventListener("click", () =>
  copyText($("service-output").textContent || "", "日志输出")
);
$("close-service-output").addEventListener("click", () => {
  $("service-output-wrap").hidden = true;
});

bindButton("backup-create", async () => {
  const result = await api("backups/create", {});
  await loadBackups();
  toast(result.message, "success");
});

bindButton("backup-prune", async () => {
  const result = await api("backups/prune", {});
  await loadBackups();
  toast(result.message, result.removed ? "success" : "info");
});

bindButton("backup-download", async () => {
  const created = await api("backups/create", {});
  await loadBackups();
  const response = await fetch(`/api/backups/${encodeURIComponent(created.name)}`, {
    headers: { "X-CSRF-Token": csrf },
  });
  if (!response.ok) throw Error("下载备份失败");
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = created.name;
  link.click();
  URL.revokeObjectURL(url);
  toast("最新备份已导出到本地。", "success");
});

bindForm("backup-schedule-form", async (_data, form) => {
  await api("backups/schedule", {
    enabled: form.elements.enabled.checked,
    at: form.elements.at.value,
  });
  await loadBackups();
  toast("备份计划已保存。", "success");
});

$("backup-file").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  if (!file) return;
  if (file.size > 20 * 1024 * 1024) {
    toast("备份文件超过 20 MB 限制。", "error");
    event.target.value = "";
    return;
  }
  const ok = await modalConfirm(
    "导入并恢复备份",
    `将导入「${file.name}」并恢复其中的配置、凭据、Telegram 会话和消息记录。导入前会自动备份当前数据，管理员账号与访问设置会保留。继续吗？`,
    { confirmText: "确认恢复", danger: true }
  );
  if (!ok) {
    event.target.value = "";
    return;
  }
  const form = new FormData();
  form.append("file", file);
  try {
    const response = await fetch("/api/backups/import", {
      method: "POST",
      headers: { "X-CSRF-Token": csrf },
      body: form,
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error || "导入失败");
    clearBrowserCaches();
    toast(result.message, "success");
    await load();
  } catch (error) {
    toast(error.message, "error");
  } finally {
    event.target.value = "";
  }
});

bindButton("cache-refresh-stats", async () => {
  await loadCacheStats();
  toast("缓存统计已更新", "info");
});

bindButton("cache-clear-telegram", async () => {
  const res = await api("cache/clear", { scope: "telegram" });
  entityDirCache = {};
  try {
    sessionStorage.removeItem(STORAGE_KEYS.lookup);
    sessionStorage.removeItem(STORAGE_KEYS.entityDir);
  } catch {
    /* ignore */
  }
  currentLookupView = null;
  $("lookup-results-panel").hidden = true;
  $("lookup-cache-badge").hidden = true;
  await loadCacheStats();
  renderGroupsWorkbench();
  renderCheckinsWorkbench();
  renderMediaWatchChips();
  toast(res.message, "success");
});

bindButton("cache-clear-all", async () => {
  const res = await api("cache/clear", { scope: "all" });
  clearBrowserCaches();
  await loadCacheStats();
  renderGroupsWorkbench();
  renderCheckinsWorkbench();
  renderMediaWatchChips();
  toast(res.message, "success");
});

$("summary-model-select").addEventListener("change", (event) => {
  if (event.target.value) $("summary-model-manual").value = event.target.value;
});

bindButton("add-account", async () => {
  const name = await modalPrompt("添加 Telegram 账号", "账号备注名称", {
    placeholder: "例如 工作小号",
    confirmText: "添加账号",
  });
  if (!name) return;
  const accounts = [...getAccounts()];
  let id;
  do {
    id = "acc_" + crypto.randomUUID().replaceAll("-", "");
  } while (accounts.some((account) => account.id === id));
  accounts.push({ id, name });
  await saveConfig((config) => (config.accounts = accounts));
});

bindForm("summary-form", (data, form) =>
  saveConfig((config) => {
    config.summary = {
      ...config.summary,
      ...data,
      enabled: form.elements.enabled.checked,
      api_url: data.api_url || null,
      model: data.model || null,
      max_messages: integer(data.max_messages, "消息数"),
      max_chars: integer(data.max_chars, "字符数"),
    };
  })
);

bindForm("system-form", (data) =>
  saveConfig((config) => {
    config.timezone = data.timezone;
    config.retention_days = integer(data.retention_days, "保留天数");
    config.notifications = {
      ...config.notifications,
      queue_size: integer(data.queue_size, "队列容量"),
    };
  })
);

bindForm("media-download-form", (data, form) =>
  saveConfig((config) => {
    const chatIds = parseIntList(data.watch_chat_ids, "监听频道/群组 ID");
    const downloadDir = String(data.download_dir || "").trim();
    if (!downloadDir) throw Error("请填写视频保存目录");
    config.media_download = {
      ...config.media_download,
      enabled: form.elements.enabled.checked,
      bot_link_enabled: form.elements.bot_link_enabled.checked,
      account_id: data.account_id || "default",
      download_dir: downloadDir,
      watch_chat_ids: chatIds,
      max_concurrent: integer(data.max_concurrent, "最大并发下载数"),
    };
  })
);

bindForm("admin-form", async (data, form) => {
  if (data.password !== data.confirm_password) throw Error("两次新密码不一致");
  const result = await api("admin", data);
  form.reset();
  clearBrowserCaches();
  toast(result.message, "success");
  location.reload();
});

for (const button of document.querySelectorAll("[data-service]")) {
  button.addEventListener("click", async () => {
    const action = button.dataset.service;
    if (action === "stop") {
      const ok = await modalConfirm(
        "停止任务服务",
        "确认停止群消息监控和定时任务吗？网页管理后台将继续正常运行。",
        { confirmText: "确认停止", danger: true }
      );
      if (!ok) return;
    }
    button.disabled = true;
    try {
      const result = await api("service/" + action, {});
      $("service-output-wrap").hidden = false;
      $("service-output").textContent = result.message;
      if (action !== "logs") {
        await load({ preserveDirty: true });
        toast("服务操作已完成", "success");
      }
    } catch (error) {
      toast(error.message, "error");
    } finally {
      button.disabled = false;
    }
  });
}

/* ---------- Boot ---------- */
(async () => {
  try {
    const info = await api("session");
    csrf = info.csrf;
    if (info.authenticated) {
      $("logged-user").textContent = info.username;
      $("user-avatar").textContent = (info.username || "A").slice(0, 1).toUpperCase();
      fill("admin-form", { username: info.username });
      const initialTarget = parseHashTarget(location.hash);
      if (initialTarget.module) {
        currentRuntimeModule = initialTarget.module;
        currentRuntimeSubview = null;
      }
      navigate(initialTarget.page, { pushHash: !initialTarget.module });
      await load();
    } else {
      showLogin();
    }
  } catch (error) {
    toast(error.message, "error");
  }
})();

/* ---------- Unified Runtime Logs & Status Center ---------- */
function formatMediaBytes(bytes) {
  const n = Number(bytes || 0);
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(2)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${n} B`;
}

function makeHealthPill(label, text, tone, onClick = null) {
  const pill = document.createElement(onClick ? "button" : "span");
  if (onClick) {
    pill.type = "button";
    pill.addEventListener("click", onClick);
  }
  pill.className = `readiness-pill tone-${tone || "neutral"}${onClick ? " is-clickable" : ""}`;
  pill.textContent = `${label}：${text}`;
  return pill;
}

function stopRuntimeLogsPoll() {
  if (runtimeLogsPollTimer) {
    clearTimeout(runtimeLogsPollTimer);
    runtimeLogsPollTimer = null;
  }
}

function openLogsPage(moduleId = "all", subviewId = null) {
  currentRuntimeModule = moduleId || "all";
  currentRuntimeSubview = subviewId || null;
  navigate("logs", { pushHash: false });
  const targetHash = currentRuntimeModule === "all" ? "#logs" : `#logs/${currentRuntimeModule}`;
  if (location.hash !== targetHash) {
    history.replaceState(null, "", targetHash);
  }
  if (runtimeLogsPayload) {
    renderRuntimeLogsCenter();
  }
}

function updateRuntimeNavBadge(payload) {
  const badge = $("nav-badge-logs");
  if (!badge || !payload) return;
  const overall = payload.overall || {};
  const activeCount = Number(overall.active_task_count || 0);
  const errCount = Number(overall.err_count || 0);
  const warnCount = Number(overall.warn_count || 0);
  badge.classList.remove("tone-ok", "tone-warn", "tone-err");
  if (activeCount > 0) {
    badge.textContent = `${activeCount} 进行中`;
    badge.classList.add("tone-ok");
    badge.hidden = false;
  } else if (errCount > 0) {
    badge.textContent = `${errCount} 异常`;
    badge.classList.add("tone-err");
    badge.hidden = false;
  } else if (warnCount > 0) {
    badge.textContent = `${warnCount} 提醒`;
    badge.classList.add("tone-warn");
    badge.hidden = false;
  } else {
    badge.textContent = "";
    badge.hidden = true;
  }
}

function getRuntimeSubviews(moduleId, payload) {
  const modules = Array.isArray(payload?.modules) ? payload.modules : [];
  if (moduleId === "all") {
    const views = [
      {
        id: "events",
        label: "全功能业务日志",
        title: "全功能统一运行日志（最新在最上方）",
      },
    ];
    for (const extra of payload?.global_extra_views || []) {
      views.push(extra);
    }
    return views;
  }
  const mod = modules.find((m) => m.id === moduleId);
  if (!mod) {
    return [{ id: "events", label: "业务日志", title: "模块运行日志（最新在最上方）" }];
  }
  const extras = Array.isArray(mod.extra_views) ? mod.extra_views : [];
  if (moduleId === "media" && extras.length) {
    return [
      ...extras,
      {
        id: "events",
        label: "统一事件流",
        title: `${mod.name} 统一业务事件流（最新在最上方）`,
      },
    ];
  }
  return [
    {
      id: "events",
      label: `${mod.name}日志`,
      title: `${mod.name} 运行状态与业务日志（最新在最上方）`,
    },
    ...extras,
  ];
}

function formatRuntimeEventLine(ev, includeModule) {
  const modPart = includeModule ? ` [${ev.module_name || ev.module}]` : "";
  return `[${ev.ts || "-"}] [${ev.level_zh || ev.level || "信息"}]${modPart} ${ev.message || ""}`;
}

function lineMatchesLevel(line, levelFilter) {
  if (levelFilter === "all") return true;
  const upper = line.toUpperCase();
  const isErr =
    line.includes("[错误]") ||
    line.includes("❌") ||
    line.includes("失败") ||
    line.includes("异常") ||
    upper.includes("[ERROR]") ||
    upper.includes("ERROR:");
  if (levelFilter === "err") return isErr;
  const isWarn =
    isErr ||
    line.includes("[警告]") ||
    line.includes("[限流重试]") ||
    line.includes("⚠️") ||
    line.includes("超时") ||
    upper.includes("[WARNING]") ||
    upper.includes("WARN:");
  return isWarn;
}

function renderRuntimeLogTerminal() {
  const outputEl = $("runtime-log-output");
  const titleEl = $("runtime-log-title");
  const countEl = $("runtime-log-count");
  const clearBtn = $("clear-runtime-filter");
  const subviewWrap = $("runtime-subview-tabs");
  if (!outputEl || !runtimeLogsPayload) return;

  const modules = Array.isArray(runtimeLogsPayload.modules) ? runtimeLogsPayload.modules : [];
  if (
    currentRuntimeModule !== "all" &&
    !modules.some((m) => m.id === currentRuntimeModule)
  ) {
    currentRuntimeModule = "all";
  }

  const subviews = getRuntimeSubviews(currentRuntimeModule, runtimeLogsPayload);
  if (!currentRuntimeSubview || !subviews.some((v) => v.id === currentRuntimeSubview)) {
    currentRuntimeSubview = subviews[0].id;
  }

  if (subviewWrap) {
    if (subviews.length > 1) {
      subviewWrap.replaceChildren(
        ...subviews.map((v) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.textContent = v.label;
          btn.classList.toggle("is-active", v.id === currentRuntimeSubview);
          btn.setAttribute("aria-selected", String(v.id === currentRuntimeSubview));
          btn.addEventListener("click", () => {
            currentRuntimeSubview = v.id;
            renderRuntimeLogTerminal();
          });
          return btn;
        })
      );
      subviewWrap.hidden = false;
    } else {
      subviewWrap.replaceChildren();
      subviewWrap.hidden = true;
    }
  }

  const activeView = subviews.find((v) => v.id === currentRuntimeSubview) || subviews[0];
  if (titleEl) titleEl.textContent = activeView.title || activeView.label;

  const search = runtimeSearchQuery.trim().toLowerCase();
  const hasFilter = runtimeLevelFilter !== "all" || Boolean(search);
  if (clearBtn) clearBtn.hidden = !hasFilter;

  if (activeView.id === "events") {
    const allEvents = Array.isArray(runtimeLogsPayload.events) ? runtimeLogsPayload.events : [];
    const filteredEvents = allEvents.filter((ev) => {
      if (currentRuntimeModule !== "all" && ev.module !== currentRuntimeModule) return false;
      if (runtimeLevelFilter === "err" && ev.level !== "ERROR") return false;
      if (runtimeLevelFilter === "warn" && ev.level !== "WARNING" && ev.level !== "ERROR") {
        return false;
      }
      if (search) {
        const hay = `${ev.ts} ${ev.module_name} ${ev.module} ${ev.level_zh} ${ev.message}`.toLowerCase();
        if (!hay.includes(search)) return false;
      }
      return true;
    });

    const lines = [];
    if (!hasFilter) {
      if (currentRuntimeModule === "all") {
        const ov = runtimeLogsPayload.overall || {};
        lines.push(
          `[全局汇总] 统计时间=${runtimeLogsPayload.generated_at || "-"} | 正常模块=${ov.ok_count ?? 0} | 待关注=${ov.warn_count ?? 0} | 异常=${ov.err_count ?? 0} | 活跃任务=${ov.active_task_count ?? 0}`
        );
        lines.push("");
      } else {
        const mod = modules.find((m) => m.id === currentRuntimeModule);
        if (mod && Array.isArray(mod.summary_lines) && mod.summary_lines.length) {
          lines.push(...mod.summary_lines, "");
        }
      }
    }

    if (filteredEvents.length) {
      lines.push(
        currentRuntimeModule === "all"
          ? "=== 全功能业务事件日志（最新在上方 · runtime-events.jsonl） ==="
          : "=== 模块业务事件日志（最新在上方 · runtime-events.jsonl） ==="
      );
      const showModule = currentRuntimeModule === "all";
      for (const ev of filteredEvents) {
        lines.push(formatRuntimeEventLine(ev, showModule));
      }
    } else if (hasFilter) {
      lines.push("（当前筛选条件下暂无匹配的运行日志）");
    } else {
      lines.push("（暂无新的业务事件记录；服务运行、签到、日报、媒体下载或备份触发后将自动记录在此）");
    }

    outputEl.textContent = lines.join("\n");
    if (countEl) countEl.textContent = `${filteredEvents.length} 条事件`;
    return;
  }

  const rawText = String(activeView.content || "");
  const rawLines = rawText ? rawText.split("\n") : [];
  const filteredLines = hasFilter
    ? rawLines.filter((ln) => {
        if (!lineMatchesLevel(ln, runtimeLevelFilter)) return false;
        if (search && !ln.toLowerCase().includes(search)) return false;
        return true;
      })
    : rawLines;

  outputEl.textContent =
    filteredLines.join("\n") ||
    (hasFilter ? "（当前筛选条件下暂无匹配日志行）" : "（暂无日志内容）");
  if (countEl) {
    countEl.textContent = hasFilter
      ? `${filteredLines.length} / ${rawLines.length} 行`
      : `${rawLines.length} 行`;
  }
}

function renderRuntimeLogsCenter() {
  if (!runtimeLogsPayload) return;
  const payload = runtimeLogsPayload;

  const genEl = $("runtime-generated-at");
  if (genEl) {
    genEl.textContent = payload.generated_at ? `更新于 ${payload.generated_at}` : "";
    genEl.hidden = !payload.generated_at;
  }

  // 1. Global Health Pill Strip
  const strip = $("runtime-health-strip");
  if (strip) {
    const label = document.createElement("span");
    label.className = "readiness-label";
    label.textContent = "运行体检";
    const pills = [label];
    for (const item of payload.health_pills || []) {
      pills.push(
        makeHealthPill(item.label, item.value, item.tone, () => {
          selectRuntimeModule(item.module || "all");
        })
      );
    }
    strip.replaceChildren(...pills);
  }

  // 2. Unified Warnings Stack
  const warnWrap = $("runtime-warnings");
  if (warnWrap) {
    const warnings = Array.isArray(payload.warnings) ? payload.warnings : [];
    if (warnings.length) {
      warnWrap.replaceChildren(
        ...warnings.map((w) => {
          const item = document.createElement("div");
          item.className = `runtime-warning-item level-${w.level === "err" ? "err" : "warn"}`;
          const text = document.createElement("span");
          text.textContent = `${w.level === "err" ? "🚨" : "⚠️"} ${w.message}`;
          const tag = document.createElement("span");
          tag.className = "runtime-warning-tag";
          tag.textContent = w.module_name || w.module || "系统";
          item.append(text, tag);
          return item;
        })
      );
      warnWrap.hidden = false;
    } else {
      warnWrap.replaceChildren();
      warnWrap.hidden = true;
    }
  }

  // 3. Active Tasks Strip
  const tasksWrap = $("runtime-active-tasks");
  if (tasksWrap) {
    const tasks = Array.isArray(payload.active_tasks) ? payload.active_tasks : [];
    if (tasks.length) {
      tasksWrap.replaceChildren(
        ...tasks.map((t) => {
          const card = document.createElement("div");
          card.className = "runtime-task-card";
          const head = document.createElement("div");
          head.className = "runtime-task-head";
          const title = document.createElement("strong");
          title.textContent = t.title || "后台任务进行中";
          const detail = document.createElement("span");
          detail.textContent = t.detail || "";
          head.append(title, detail);
          card.append(head);
          if (typeof t.progress_pct === "number" && Number.isFinite(t.progress_pct)) {
            const track = document.createElement("div");
            track.className = "runtime-progress-track";
            const fill = document.createElement("div");
            fill.className = "runtime-progress-fill";
            fill.style.width = `${Math.max(2, Math.min(100, t.progress_pct))}%`;
            track.append(fill);
            card.append(track);
          }
          return card;
        })
      );
      tasksWrap.hidden = false;
    } else {
      tasksWrap.replaceChildren();
      tasksWrap.hidden = true;
    }
  }

  // 4. Module Status Cards Grid
  const grid = $("runtime-modules-grid");
  const modules = Array.isArray(payload.modules) ? payload.modules : [];
  if (grid) {
    grid.replaceChildren(
      ...modules.map((mod) => {
        const card = document.createElement("div");
        card.className = `runtime-module-card status-${mod.status || "ok"}${
          currentRuntimeModule === mod.id ? " is-selected" : ""
        }`;
        card.tabIndex = 0;
        card.setAttribute("role", "button");
        card.addEventListener("click", () => selectRuntimeModule(mod.id));
        card.addEventListener("keydown", (e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            selectRuntimeModule(mod.id);
          }
        });

        const head = document.createElement("div");
        head.className = "runtime-module-head";
        const nameEl = document.createElement("strong");
        nameEl.textContent = mod.name;
        const badge = document.createElement("span");
        badge.className = `runtime-module-status tone-${mod.status || "ok"}`;
        badge.textContent = mod.status_label || "正常";
        head.append(nameEl, badge);

        const summary = document.createElement("p");
        summary.className = "runtime-module-summary";
        summary.textContent = mod.summary || "";

        const metricsWrap = document.createElement("div");
        metricsWrap.className = "runtime-module-metrics";
        for (const m of mod.metrics || []) {
          const chip = document.createElement("span");
          chip.className = `runtime-metric-chip tone-${m.tone || "neutral"}`;
          chip.textContent = `${m.label}: ${m.value}`;
          metricsWrap.append(chip);
        }

        const foot = document.createElement("div");
        foot.className = "runtime-module-foot";
        const hint = document.createElement("span");
        hint.textContent = currentRuntimeModule === mod.id ? "当前正在查看此模块日志" : "点击筛选此模块日志";
        foot.append(hint);
        if (mod.target_page && mod.target_page !== "logs" && VALID_PAGES.has(mod.target_page)) {
          const jumpBtn = document.createElement("button");
          jumpBtn.type = "button";
          jumpBtn.className = "runtime-module-jump";
          jumpBtn.textContent = "前往配置 →";
          jumpBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            navigate(mod.target_page);
          });
          foot.append(jumpBtn);
        }

        card.append(head, summary, metricsWrap, foot);
        return card;
      })
    );
  }

  // 5. Module Filter Tabs
  const tabBar = $("runtime-module-tabs");
  if (tabBar) {
    const tabItems = [{ id: "all", name: "全部模块", status: "ok" }, ...modules];
    tabBar.replaceChildren(
      ...tabItems.map((item) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.dataset.runtimeModule = item.id;
        btn.classList.toggle("is-active", currentRuntimeModule === item.id);
        btn.setAttribute("aria-selected", String(currentRuntimeModule === item.id));
        btn.append(document.createTextNode(item.name));
        if (item.id !== "all" && (item.status === "err" || item.status === "warn")) {
          const dot = document.createElement("span");
          dot.className = `runtime-tab-dot tone-${item.status}`;
          btn.append(dot);
        }
        btn.addEventListener("click", () => selectRuntimeModule(item.id));
        return btn;
      })
    );
  }

  renderRuntimeLogTerminal();
}

function selectRuntimeModule(moduleId) {
  currentRuntimeModule = moduleId || "all";
  currentRuntimeSubview = null;
  if (currentPage === "logs") {
    const targetHash = currentRuntimeModule === "all" ? "#logs" : `#logs/${currentRuntimeModule}`;
    if (location.hash !== targetHash) {
      history.replaceState(null, "", targetHash);
    }
  }
  renderRuntimeLogsCenter();
}

function renderMediaCompactStatus(payload) {
  const strip = $("media-health-strip");
  const warnBox = $("media-watch-warning");
  if (!strip || !payload) return;

  const label = document.createElement("span");
  label.className = "readiness-label";
  label.textContent = "运行体检";
  const pills = [label];
  const relevantPills = (payload.health_pills || []).filter(
    (p) => p.module === "media" || p.label === "TG-Butler 服务"
  );
  for (const item of relevantPills) {
    pills.push(
      makeHealthPill(item.label, item.value, item.tone, () => openLogsPage("media", "media_log"))
    );
  }
  strip.replaceChildren(...pills);

  if (warnBox) {
    const mediaWarnings = (payload.warnings || []).filter((w) => w.module === "media");
    if (mediaWarnings.length) {
      warnBox.textContent = `⚠️ ${mediaWarnings.map((w) => w.message).join("；")}`;
      warnBox.hidden = false;
    } else if (payload.system_error) {
      warnBox.textContent = `⚠️ 宿主机状态检测异常：${payload.system_error}`;
      warnBox.hidden = false;
    } else {
      warnBox.hidden = true;
    }
  }
}

function scheduleRuntimeLogsPoll(payload) {
  stopRuntimeLogsPoll();
  if ($("dashboard").hidden) return;
  const shouldFastPoll = Boolean(payload?.poll_recommended);
  if (currentPage === "logs") {
    if (shouldFastPoll || runtimeAutoPoll) {
      runtimeLogsPollTimer = setTimeout(() => {
        loadRuntimeLogs({ silent: true }).catch(() => {});
      }, shouldFastPoll ? 2500 : 5000);
    }
  } else if (currentPage === "media" && shouldFastPoll) {
    runtimeLogsPollTimer = setTimeout(() => {
      loadMediaHealthSummary().catch(() => {});
    }, 3000);
  }
}

async function loadRuntimeLogs({ silent = false } = {}) {
  const data = await api("runtime/logs");
  runtimeLogsPayload = data;
  updateRuntimeNavBadge(data);
  if (currentPage === "logs") {
    renderRuntimeLogsCenter();
  }
  if (currentPage === "media") {
    renderMediaCompactStatus(data);
  }
  scheduleRuntimeLogsPoll(data);
  if (!silent) return data;
  return data;
}

async function loadMediaHealthSummary() {
  const data = await api("runtime/logs");
  runtimeLogsPayload = data;
  updateRuntimeNavBadge(data);
  renderMediaCompactStatus(data);
  scheduleRuntimeLogsPoll(data);
  return data;
}

async function refreshRuntimeNavBadge() {
  const data = await api("runtime/logs");
  runtimeLogsPayload = data;
  updateRuntimeNavBadge(data);
}

// Keep alias for drive-rules callbacks
const loadMediaLogs = loadMediaHealthSummary;

if ($("refresh-runtime-logs")) {
  bindButton("refresh-runtime-logs", async () => {
    await loadRuntimeLogs();
    toast("全功能运行日志与状态已刷新", "success");
  });
}

if ($("runtime-auto-poll")) {
  $("runtime-auto-poll").addEventListener("change", (e) => {
    runtimeAutoPoll = Boolean(e.target.checked);
    if (runtimeAutoPoll) {
      loadRuntimeLogs({ silent: true }).catch(() => {});
    } else {
      scheduleRuntimeLogsPoll(runtimeLogsPayload);
    }
  });
}

if ($("runtime-level-filter")) {
  $("runtime-level-filter").addEventListener("change", (e) => {
    runtimeLevelFilter = e.target.value || "all";
    renderRuntimeLogTerminal();
  });
}

if ($("runtime-log-search")) {
  $("runtime-log-search").addEventListener("input", (e) => {
    runtimeSearchQuery = e.target.value || "";
    renderRuntimeLogTerminal();
  });
}

if ($("clear-runtime-filter")) {
  $("clear-runtime-filter").addEventListener("click", () => {
    runtimeLevelFilter = "all";
    runtimeSearchQuery = "";
    if ($("runtime-level-filter")) $("runtime-level-filter").value = "all";
    if ($("runtime-log-search")) $("runtime-log-search").value = "";
    renderRuntimeLogTerminal();
  });
}

if ($("copy-runtime-logs")) {
  $("copy-runtime-logs").addEventListener("click", () =>
    copyText($("runtime-log-output")?.textContent || "", "运行日志")
  );
}

if ($("refresh-media-logs")) {
  bindButton("refresh-media-logs", async () => {
    await loadMediaHealthSummary();
    toast("媒体运行体检已刷新", "success");
  });
}

if ($("open-media-logs")) {
  $("open-media-logs").addEventListener("click", () => openLogsPage("media", "media_log"));
}

if ($("clear-media-bot")) {
  bindButton("clear-media-bot", async () => {
    const ok = await modalConfirm(
      "清空专属媒体机器人",
      "确定要清除已保存的专属媒体机器人 Token 与管理员用户 ID 吗？清除后将自动回退使用默认机器人。",
      { confirmText: "确认清空", danger: true }
    );
    if (!ok) return;
    const result = await api("credentials/media", {
      TG_MEDIA_BOT_TOKEN: "",
      TG_MEDIA_NOTIFY_CHAT_ID: "",
      clear_media: true,
    });
    const form = $("media-notification-form");
    if (form) form.reset();
    await load({ preserveDirty: true });
    toast(result.message, "success");
  });
}

/* ---------- Google Drive Multi-Folder Sync Rules ---------- */
let driveRulesCache = [];

function createRuleBadge(text, tone) {
  const el = document.createElement("span");
  el.className = `readiness-pill${tone ? " tone-" + tone : ""}`;
  el.textContent = text;
  return el;
}

function renderDriveRules() {
  const container = $("drive-rules-list");
  if (!container) return;
  if (!driveRulesCache.length) {
    const p = document.createElement("p");
    p.className = "muted";
    p.textContent = "暂无云盘同步规则，点击右上角「＋ 新增同步规则」添加。";
    container.replaceChildren(p);
    return;
  }

  const cards = driveRulesCache.map((rule) => {
    const item = document.createElement("div");
    item.className = "drive-rule-item";

    const head = document.createElement("div");
    head.className = "drive-rule-head";

    const titleGroup = document.createElement("div");
    titleGroup.className = "drive-rule-title-group";

    const nameEl = document.createElement("span");
    nameEl.className = "drive-rule-name";
    nameEl.textContent = rule.name || rule.id;
    titleGroup.append(nameEl);

    titleGroup.append(createRuleBadge(rule.enabled ? "已启用" : "已停用", rule.enabled ? "ok" : "warn"));
    titleGroup.append(
      createRuleBadge(
        rule.mode === "move" ? "搬运删本地 (move)" : "保留本地 (copy)",
        rule.mode === "move" ? "warn" : "ok"
      )
    );
    if (rule.mount_enabled) {
      titleGroup.append(
        createRuleBadge(
          rule.mounted ? "Emby 云盘已挂载" : "Emby 云盘未挂载",
          rule.mounted ? "ok" : "err"
        )
      );
    }
    if (rule.running) {
      titleGroup.append(createRuleBadge("上传同步中", "warn"));
    }

    const actions = document.createElement("div");
    actions.className = "drive-rule-actions";

    const runBtn = document.createElement("button");
    runBtn.type = "button";
    runBtn.className = "btn-secondary btn-sm";
    runBtn.textContent = "立即同步";
    runBtn.addEventListener("click", () =>
      withLoading(runBtn, async () => {
        const res = await api("media/drive-rules/run", { rule_id: rule.id });
        toast(res.message || "已触发同步", "success");
        setTimeout(() => {
          loadDriveRules().catch(() => {});
          loadMediaLogs().catch(() => {});
        }, 1600);
      })
    );

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn-secondary btn-sm";
    editBtn.textContent = "编辑参数";
    editBtn.addEventListener("click", () => openDriveRuleModal(rule));

    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "btn-secondary btn-sm";
    toggleBtn.textContent = rule.enabled ? "停用" : "启用";
    toggleBtn.addEventListener("click", () =>
      withLoading(toggleBtn, async () => {
        const nextRules = driveRulesCache.map((r) =>
          r.id === rule.id ? { ...r, enabled: !r.enabled } : r
        );
        const res = await api("media/drive-rules", { rules: nextRules });
        driveRulesCache = res.rules || [];
        renderDriveRules();
        toast(res.message || "规则状态已更新", "success");
      })
    );

    const delBtn = document.createElement("button");
    delBtn.type = "button";
    delBtn.className = "btn-danger-soft btn-sm";
    delBtn.textContent = "删除";
    delBtn.addEventListener("click", async () => {
      if (driveRulesCache.length <= 1) {
        toast("至少需保留一条同步规则", "error");
        return;
      }
      const ok = await modalConfirm(
        "删除同步规则",
        `确定删除同步规则「${rule.name}」吗？仅删除自动同步配置，不会删除本地目录或 Google Drive 中已有的文件。`,
        { confirmText: "确认删除", danger: true }
      );
      if (!ok) return;
      const nextRules = driveRulesCache.filter((r) => r.id !== rule.id);
      const res = await api("media/drive-rules", { rules: nextRules });
      driveRulesCache = res.rules || [];
      renderDriveRules();
      toast(res.message || "规则已删除", "success");
    });

    actions.append(runBtn, editBtn, toggleBtn, delBtn);
    head.append(titleGroup, actions);

    const meta = document.createElement("div");
    meta.className = "drive-rule-meta";

    const destPath = rule.drive_subdir ? `${rule.drive_folder_name}/${rule.drive_subdir}` : rule.drive_folder_name;
    const line1 = document.createElement("div");
    line1.textContent = `路径映射：${rule.src_dir}  →  Google Drive: ${destPath}`;

    const bwText = rule.bwlimit === "0" ? "不限速" : rule.bwlimit;
    const line2 = document.createElement("div");
    line2.textContent = `同步参数：限速=${bwText} | 静默保护=${rule.min_age} | 并发=${rule.transfers} | 校验=${rule.checkers} | 间隔=${rule.interval_minutes} 分钟 | 忽略隐藏文件=${rule.exclude_hidden ? "是" : "否"}`;

    const line3 = document.createElement("div");
    const lastText = rule.running
      ? `状态=正在上传中${rule.running_since ? "（自 " + rule.running_since + "）" : ""}${rule.running_progress ? "：" + rule.running_progress : ""}`
      : rule.last_run_at
        ? `上次执行=${rule.last_run_at} (${rule.last_summary || rule.last_status || "完成"})`
        : "上次执行=尚未记录";
    const mountText = rule.mount_enabled
      ? ` | Emby 挂载=${rule.mount_path || "-"}${rule.emby_library_name ? " (" + rule.emby_library_name + ")" : ""}`
      : "";
    line3.textContent = `本地现存=${rule.local_count ?? 0} 个 (${formatMediaBytes(rule.local_bytes)}) | ${lastText}${mountText}`;

    meta.append(line1, line2, line3);
    item.append(head, meta);
    return item;
  });

  container.replaceChildren(...cards);
}

async function loadDriveRules() {
  const container = $("drive-rules-list");
  if (!container) return;
  const data = await api("media/drive-rules");
  driveRulesCache = data.rules || [];
  renderDriveRules();
}

function openDriveRuleModal(existingRule) {
  const isNew = !existingRule;
  const rule = existingRule
    ? { ...existingRule }
    : {
        id: "",
        name: "",
        enabled: true,
        src_dir: "/Aurora/",
        drive_folder_name: "",
        drive_subdir: "",
        mode: "move",
        bwlimit: "100M",
        min_age: "1m",
        transfers: 2,
        checkers: 4,
        interval_minutes: 1,
        exclude_hidden: true,
        delete_empty_src_dirs: true,
        mount_enabled: true,
        emby_library_name: "",
      };

  const form = document.createElement("form");
  form.className = "form-stack";

  const grid = document.createElement("div");
  grid.className = "drive-modal-grid";

  const makeField = (labelText, inputEl, { span2 = false, help = "" } = {}) => {
    const lbl = document.createElement("label");
    if (span2) lbl.className = "span-2";
    lbl.append(document.createTextNode(labelText), inputEl);
    if (help) {
      const sm = document.createElement("small");
      sm.textContent = help;
      lbl.append(sm);
    }
    grid.append(lbl);
    return inputEl;
  };

  const nameInput = document.createElement("input");
  nameInput.value = rule.name;
  nameInput.placeholder = "例如 Movies";
  nameInput.required = true;
  makeField("规则名称", nameInput);

  const srcInput = document.createElement("input");
  srcInput.value = rule.src_dir;
  srcInput.placeholder = "/Aurora/Movies（不存在将自动创建）";
  srcInput.required = true;
  makeField("本地源目录（/Aurora/ 下）", srcInput);

  const modeSelect = document.createElement("select");
  for (const [val, txt] of [
    ["copy", "保留本地（copy：复制上云）"],
    ["move", "搬运删本地（move：搬走省硬盘）"],
  ]) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = txt;
    modeSelect.append(opt);
  }
  modeSelect.value = rule.mode || "copy";
  makeField("本地文件处理方式", modeSelect);

  const driveFolderInput = document.createElement("input");
  driveFolderInput.value = rule.drive_folder_name;
  driveFolderInput.placeholder = "Google Drive 根目录文件夹";
  driveFolderInput.required = true;
  makeField("云盘顶层目录名", driveFolderInput);

  const driveSubdirInput = document.createElement("input");
  driveSubdirInput.value = rule.drive_subdir || "";
  driveSubdirInput.placeholder = "留空则直接放顶层根目录";
  makeField("云盘子目录（可选）", driveSubdirInput);

  const embyLibInput = document.createElement("input");
  embyLibInput.value = rule.emby_library_name || "";
  embyLibInput.placeholder = "留空或填新媒体库名称";
  embyLibInput.addEventListener("input", () => {
    embyLibInput.dataset.touched = "1";
  });
  makeField("Emby 媒体库（可选）", embyLibInput);

  const bwInput = document.createElement("input");
  bwInput.value = rule.bwlimit || "100M";
  bwInput.placeholder = "100M（0=不限速）";
  makeField("上传限速", bwInput);

  const minAgeInput = document.createElement("input");
  minAgeInput.value = rule.min_age || "1m";
  minAgeInput.placeholder = "1m / 30s / 0s";
  makeField("写入静默保护", minAgeInput);

  const intervalInput = document.createElement("input");
  intervalInput.type = "number";
  intervalInput.min = "1";
  intervalInput.max = "1440";
  intervalInput.value = String(rule.interval_minutes ?? 1);
  makeField("巡检间隔（分钟）", intervalInput);

  const transfersInput = document.createElement("input");
  transfersInput.type = "number";
  transfersInput.min = "1";
  transfersInput.max = "8";
  transfersInput.value = String(rule.transfers ?? 2);
  makeField("并发上传数（1-8）", transfersInput);

  const checkersInput = document.createElement("input");
  checkersInput.type = "number";
  checkersInput.min = "1";
  checkersInput.max = "16";
  checkersInput.value = String(rule.checkers ?? 4);
  makeField("校验线程数（1-16）", checkersInput);

  const checksWrap = document.createElement("div");
  checksWrap.className = "drive-modal-checks";
  grid.append(checksWrap);

  const makeCheck = (text, checked, key) => {
    const { label, input } = makeSwitchLabel(text, checked, key);
    checksWrap.append(label);
    return input;
  };

  const enabledCheck = makeCheck("启用此同步规则", rule.enabled !== false, "drive_enabled");
  const excludeHiddenCheck = makeCheck("忽略 .* 隐藏/临时文件", rule.exclude_hidden !== false, "drive_excl");
  const delEmptyCheck = makeCheck("move 模式清理空子目录", rule.delete_empty_src_dirs !== false, "drive_delempty");
  const mountCheck = makeCheck("在服务器只读挂载该云盘目录", Boolean(rule.mount_enabled), "drive_mount");

  if (isNew) {
    nameInput.addEventListener("input", () => {
      const val = nameInput.value.trim();
      if (!srcInput.dataset.touched) {
        srcInput.value = val ? `/Aurora/${val}` : "/Aurora/";
      }
      if (!driveFolderInput.dataset.touched) {
        driveFolderInput.value = val;
      }
      if (!embyLibInput.dataset.touched && mountCheck.checked) {
        embyLibInput.value = val;
      }
    });
    srcInput.addEventListener("input", () => {
      srcInput.dataset.touched = "1";
    });
    driveFolderInput.addEventListener("input", () => {
      driveFolderInput.dataset.touched = "1";
    });
  }

  const modeHint = document.createElement("div");
  modeHint.className = "drive-mode-hint";
  const syncModeHint = () => {
    if (modeSelect.value === "move") {
      modeHint.textContent =
        "注意：选择「搬运删本地 (move)」后，文件上传完会清理服务器本地目录。如需要在 Emby 观看，请确认已开启云盘挂载并在 Emby 添加对应云盘库路径。";
    } else {
      modeHint.textContent =
        "说明：选择「保留本地 (copy)」会在上传后保留服务器本地文件供 Emby 直读，云盘保留备份副本；本地删旧文件时不会删除云盘副本。";
    }
  };
  modeSelect.addEventListener("change", syncModeHint);
  syncModeHint();

  form.append(grid, modeHint);

  let saving = false;
  openModal({
    title: isNew ? "新增 Google Drive 同步规则" : `编辑同步规则：${rule.name}`,
    bodyNodes: [form],
    confirmText: "保存并生效",
    extraWide: true,
    onConfirm: () => {
      if (saving) return undefined;
      const payloadRule = {
        ...rule,
        name: nameInput.value.trim(),
        enabled: enabledCheck.checked,
        src_dir: srcInput.value.trim(),
        drive_folder_name: driveFolderInput.value.trim(),
        drive_subdir: driveSubdirInput.value.trim(),
        mode: modeSelect.value,
        bwlimit: bwInput.value.trim() || "0",
        min_age: minAgeInput.value.trim() || "0s",
        transfers: Number(transfersInput.value || 2),
        checkers: Number(checkersInput.value || 4),
        interval_minutes: Number(intervalInput.value || 1),
        exclude_hidden: excludeHiddenCheck.checked,
        delete_empty_src_dirs: delEmptyCheck.checked,
        mount_enabled: mountCheck.checked,
        emby_library_name: embyLibInput.value.trim(),
      };
      if (!payloadRule.name || !payloadRule.src_dir || !payloadRule.drive_folder_name) {
        toast("请完整填写规则名称、本地源目录和云盘顶层目录名", "error");
        return undefined;
      }
      const nextRules = isNew
        ? [...driveRulesCache, payloadRule]
        : driveRulesCache.map((r) => (r.id === rule.id ? payloadRule : r));
      saving = true;
      api("media/drive-rules", { rules: nextRules })
        .then((res) => {
          driveRulesCache = res.rules || [];
          renderDriveRules();
          closeModal(true);
          toast(res.message || "规则已保存", "success");
        })
        .catch((err) => {
          saving = false;
          toast(err.message || "保存失败", "error");
        });
      return undefined;
    },
  });
}

if ($("add-drive-rule")) {
  $("add-drive-rule").addEventListener("click", () => openDriveRuleModal(null));
}

if ($("refresh-drive-rules")) {
  bindButton("refresh-drive-rules", async () => {
    await loadDriveRules();
    toast("云盘同步规则已刷新", "success");
  });
}
