/*
 * Omni 采集助手后台 Service Worker。
 *
 * 工作方式：长轮询 omni 的 `/api/collect/bridge/next` 领取任务（kind=collect 采集页面 / kind=ops 浏览器操作），
 * 用 chrome.tabs + chrome.scripting 在真实浏览器里打开页面、执行动作，再把 HTML 与结果回传
 * `/api/collect/bridge/result`。没有任务时静默等待；令牌无效会停用轮询并在弹窗中提示。
 */
const ALARM_NAME = "omni-bridge-poll";
const POLL_WAIT_SECONDS = 20;

let polling = false;

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function getConfig() {
  const s = await chrome.storage.local.get(["server", "token", "enabled"]);
  return {
    server: String(s.server || "").trim().replace(/\/+$/, ""),
    token: String(s.token || "").trim(),
    enabled: !!s.enabled,
  };
}

function headers(cfg) {
  return {
    "Content-Type": "application/json",
    "X-Omni-Bridge-Token": cfg.token,
  };
}

function updateBadge(state) {
  let text = "";
  let color = "#64748b";
  if (state === "busy") { text = "…"; color = "#2563eb"; }
  else if (state === "idle") { text = "ON"; color = "#16a34a"; }
  else if (state === "error") { text = "!"; color = "#dc2626"; }
  else if (state === "offline") { text = "?"; color = "#d97706"; }
  chrome.action.setBadgeText({ text }).catch(() => {});
  if (chrome.action.setBadgeBackgroundColor) {
    chrome.action.setBadgeBackgroundColor({ color }).catch(() => {});
  }
}

async function setStatus(state, message) {
  const lastStatus = { state, message: String(message || ""), at: Date.now() };
  await chrome.storage.local.set({ lastStatus });
  updateBadge(state);
}

async function refreshBadge() {
  const cfg = await getConfig();
  const s = await chrome.storage.local.get(["lastStatus"]);
  if (!cfg.enabled) return updateBadge(s.lastStatus && s.lastStatus.state === "busy" ? "busy" : "off");
  updateBadge((s.lastStatus && s.lastStatus.state) || "idle");
}

/* ---------------- 浏览器自动化原语 ---------------- */

async function execute(tabId, func, args) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func,
    args: args || [],
  });
  return results && results[0] ? results[0].result : undefined;
}

async function waitLoaded(tabId, timeoutMs) {
  const deadline = Date.now() + Math.max(1000, timeoutMs || 20000);
  await sleep(150);
  while (Date.now() < deadline) {
    let tab = null;
    try {
      tab = await chrome.tabs.get(tabId);
    } catch (e) {
      throw new Error("标签页已关闭");
    }
    if (tab && tab.status === "complete" && tab.url && tab.url !== "about:blank") return tab;
    await sleep(150);
  }
  throw new Error("页面加载超时");
}

async function openTab(url, timeoutMs) {
  const tab = await chrome.tabs.create({ url, active: false });
  try {
    await waitLoaded(tab.id, timeoutMs);
  } catch (e) {
    chrome.tabs.remove(tab.id).catch(() => {});
    throw e;
  }
  return tab.id;
}

async function navigate(tabId, url, timeoutMs) {
  await chrome.tabs.update(tabId, { url });
  await waitLoaded(tabId, timeoutMs);
}

async function waitSelector(tabId, selector, timeoutMs) {
  const deadline = Date.now() + Math.max(500, timeoutMs || 15000);
  while (Date.now() < deadline) {
    const ok = await execute(
      tabId,
      (sel) => !!document.querySelector(sel),
      [selector]
    ).catch(() => false);
    if (ok) return true;
    await sleep(200);
  }
  throw new Error("等待元素超时: " + selector);
}

async function scrollPage(tabId, times) {
  const n = Math.max(1, Math.min(100, Number(times) || 1));
  for (let i = 0; i < n; i++) {
    await execute(
      tabId,
      () => window.scrollBy(0, Math.max(window.innerHeight * 0.9, 400)),
      []
    ).catch(() => {});
    await sleep(250);
  }
}

async function getPage(tabId) {
  const info = await execute(
    tabId,
    () => ({
      html: document.documentElement ? document.documentElement.outerHTML : "",
      title: document.title || "",
      url: location.href,
    }),
    []
  );
  return info || { html: "", title: "", url: "" };
}

/*
 * 依次执行动作。每个动作返回 {op, ok, value?, error?}；
 * open 失败直接抛错（后续动作无意义），其余失败记录后继续。
 */
async function runSteps(tabId, steps, timeoutMs) {
  const results = [];
  for (const step of steps || []) {
    const op = String(step.op || "");
    try {
      if (op === "open") {
        await navigate(tabId, step.url, timeoutMs);
        results.push({ op, ok: true });
      } else if (op === "wait") {
        await waitSelector(tabId, step.selector, step.timeout_ms || timeoutMs);
        results.push({ op, ok: true });
      } else if (op === "wait_ms") {
        await sleep(Number(step.ms) || 0);
        results.push({ op, ok: true });
      } else if (op === "click") {
        const ok = await execute(
          tabId,
          (sel) => {
            const el = document.querySelector(sel);
            if (!el) return false;
            el.click();
            return true;
          },
          [step.selector]
        );
        if (!ok) throw new Error("未找到元素: " + step.selector);
        results.push({ op, ok: true });
      } else if (op === "fill") {
        const ok = await execute(
          tabId,
          (sel, value) => {
            const el = document.querySelector(sel);
            if (!el) return false;
            el.focus();
            if ("value" in el) el.value = value;
            else el.textContent = value;
            el.dispatchEvent(new Event("input", { bubbles: true }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
            return true;
          },
          [step.selector, step.value == null ? "" : String(step.value)]
        );
        if (!ok) throw new Error("未找到元素: " + step.selector);
        results.push({ op, ok: true });
      } else if (op === "press") {
        await execute(
          tabId,
          (sel, key) => {
            const el = document.querySelector(sel) || document.activeElement || document.body;
            if (!el) return;
            const init = { key, code: key, bubbles: true, cancelable: true };
            el.dispatchEvent(new KeyboardEvent("keydown", init));
            el.dispatchEvent(new KeyboardEvent("keyup", init));
            if (key === "Enter" && el.form) {
              if (el.form.requestSubmit) el.form.requestSubmit();
              else el.form.submit();
            }
          },
          [step.selector, step.key]
        );
        results.push({ op, ok: true });
      } else if (op === "scroll") {
        if (step.to === "top") {
          await execute(tabId, () => window.scrollTo(0, 0), []);
        } else if (step.to && step.to !== "bottom") {
          await execute(
            tabId,
            (sel) => {
              const el = document.querySelector(sel);
              if (el) el.scrollIntoView();
              return !!el;
            },
            [step.to]
          );
        } else {
          await scrollPage(tabId, 3);
        }
        results.push({ op, ok: true });
      } else if (op === "extract") {
        const value = await execute(
          tabId,
          (sel, attr) => {
            const el = sel === "body" ? document.body : document.querySelector(sel);
            if (!el) return null;
            if (attr === "text") return (el.innerText || el.textContent || "").trim();
            if (attr === "html") return el.innerHTML;
            return el.getAttribute(attr);
          },
          [step.selector || "body", step.attr || "text"]
        );
        results.push({ op, ok: true, value });
      } else {
        throw new Error("不支持的动作: " + op);
      }
    } catch (e) {
      results.push({ op, ok: false, error: String((e && e.message) || e) });
      if (op === "open") throw e;
    }
  }
  return results;
}

/* ---------------- 两类任务 ---------------- */

async function runCollect(payload) {
  const b = payload.browser || {};
  const timeout = Number(b.timeout_ms) || 20000;
  const pages = [];
  for (const url of payload.urls || []) {
    let tabId = null;
    try {
      tabId = await openTab(url, timeout);
      if (b.wait_selector) await waitSelector(tabId, b.wait_selector, timeout);
      if (b.wait_ms) await sleep(Number(b.wait_ms) || 0);
      if (b.scroll) await scrollPage(tabId, b.scroll);
      let actions = [];
      if (Array.isArray(b.actions) && b.actions.length) {
        actions = await runSteps(tabId, b.actions, timeout);
      }
      const page = await getPage(tabId);
      pages.push({
        url,
        final_url: page.url,
        status: 200,
        title: page.title,
        html: page.html,
        actions,
      });
    } catch (e) {
      pages.push({ url, error: String((e && e.message) || e) });
    } finally {
      if (tabId) chrome.tabs.remove(tabId).catch(() => {});
    }
  }
  return { pages };
}

async function runOps(payload) {
  const steps = payload.steps || [];
  const tab = await chrome.tabs.create({ url: "about:blank", active: false });
  const tabId = tab.id;
  try {
    // 等初始 about:blank 稳定后再执行步骤
    await sleep(100);
    const results = await runSteps(tabId, steps, 30000);
    let page = { url: "", title: "", html: "" };
    try {
      page = await getPage(tabId);
    } catch (e) {
      /* 页面可能被关闭，忽略 */
    }
    return { url: page.url, title: page.title, html: page.html, results };
  } finally {
    chrome.tabs.remove(tabId).catch(() => {});
  }
}

/* ---------------- 轮询循环 ---------------- */

async function pollLoop() {
  if (polling) return;
  const cfg0 = await getConfig();
  if (!cfg0.enabled || !cfg0.server || !cfg0.token) return;
  polling = true;
  try {
    while (true) {
      const cfg = await getConfig();
      if (!cfg.enabled || !cfg.server || !cfg.token) break;
      let task = null;
      try {
        const res = await fetch(`${cfg.server}/api/collect/bridge/next?wait=${POLL_WAIT_SECONDS}`, {
          method: "POST",
          headers: headers(cfg),
        });
        if (res.status === 401 || res.status === 403) {
          await chrome.storage.local.set({ enabled: false });
          await setStatus("error", "桥接令牌无效或缺少 bridge 权限，已停止轮询");
          break;
        }
        if (!res.ok) throw new Error("HTTP " + res.status);
        const data = await res.json();
        task = data.task || null;
      } catch (e) {
        await setStatus("offline", "连接服务器失败：" + String((e && e.message) || e));
        await sleep(3000);
        continue;
      }
      if (!task) {
        await setStatus("idle", "已连接，等待任务");
        continue;
      }
      await setStatus("busy", `正在执行 ${task.kind} 任务 ${task.id}`);
      const report = { task_id: task.id, ok: true, result: {}, error: "" };
      try {
        if (task.kind === "collect") report.result = await runCollect(task.payload || {});
        else if (task.kind === "ops") report.result = await runOps(task.payload || {});
        else throw new Error("未知任务类型: " + task.kind);
      } catch (e) {
        report.ok = false;
        report.error = String((e && e.message) || e);
        report.result = report.result || {};
      }
      try {
        const res = await fetch(`${cfg.server}/api/collect/bridge/result`, {
          method: "POST",
          headers: headers(cfg),
          body: JSON.stringify(report),
        });
        if (!res.ok) throw new Error("HTTP " + res.status);
      } catch (e) {
        await setStatus("offline", "回传结果失败：" + String((e && e.message) || e));
      }
      await chrome.storage.local.set({
        lastTask: { id: task.id, kind: task.kind, ok: report.ok, error: report.error, at: Date.now() },
      });
      await setStatus(report.ok ? "idle" : "error", report.ok ? `已完成 ${task.kind} 任务` : `任务失败：${report.error}`);
    }
  } finally {
    polling = false;
    refreshBadge().catch(() => {});
  }
}

/* ---------------- 生命周期与消息 ---------------- */

chrome.runtime.onInstalled.addListener(async () => {
  const cfg = await getConfig();
  chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 });
  if (cfg.enabled) pollLoop();
  refreshBadge();
});

chrome.runtime.onStartup.addListener(async () => {
  chrome.alarms.create(ALARM_NAME, { periodInMinutes: 0.5 });
  pollLoop();
});

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) pollLoop();
});

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  const type = msg && msg.type;
  if (type === "omni:config-changed") {
    getConfig().then((cfg) => {
      if (cfg.enabled) pollLoop();
      else refreshBadge();
      sendResponse({ ok: true });
    });
    return true;
  }
  if (type === "omni:poll-now") {
    pollLoop().finally(() => sendResponse({ ok: true }));
    return true;
  }
  if (type === "omni:status") {
    Promise.all([getConfig(), chrome.storage.local.get(["lastStatus", "lastTask"])]).then(([cfg, s]) => {
      sendResponse({
        ok: true,
        config: { server: cfg.server, token: cfg.token ? cfg.token.slice(0, 6) + "…" : "", enabled: cfg.enabled },
        polling,
        lastStatus: s.lastStatus || null,
        lastTask: s.lastTask || null,
      });
    });
    return true;
  }
  return false;
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area !== "local") return;
  if (changes.enabled || changes.server || changes.token) {
    getConfig().then((cfg) => {
      if (cfg.enabled) pollLoop();
      else refreshBadge();
    });
  }
});
