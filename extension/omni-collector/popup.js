/* 弹窗：展示桥接状态、启停轮询、打开设置。 */
const $ = (id) => document.getElementById(id);

function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function render(info) {
  const st = info.lastStatus || {};
  const cfg = info.config || {};
  let cls = "dot";
  let text = "未启用";
  if (cfg.enabled && info.polling) {
    cls += st.state === "busy" ? " busy" : st.state === "offline" ? " warn" : st.state === "error" ? " err" : " on";
    text = st.message || "轮询中";
  } else if (st.state === "error") {
    cls += " err";
    text = st.message || "出错";
  } else if (st.state === "offline") {
    cls += " warn";
    text = st.message || "离线";
  } else if (!cfg.server || !cfg.token) {
    text = "请先在设置中填写服务器与令牌";
  }
  $("dot").className = cls;
  $("status").textContent = text + (st.at ? `（${fmtTime(st.at)}）` : "");
  $("server").textContent = cfg.server || "未配置";
  $("token").textContent = cfg.token || "未配置";
  $("enabled").checked = !!cfg.enabled;
  const lt = info.lastTask;
  $("lastTask").textContent = lt
    ? `最近任务：${lt.kind} ${lt.ok ? "成功" : "失败 " + (lt.error || "")}（${fmtTime(lt.at)}）`
    : "";
}

function refresh() {
  chrome.runtime.sendMessage({ type: "omni:status" }, (info) => {
    if (chrome.runtime.lastError || !info) return;
    render(info);
  });
}

$("enabled").addEventListener("change", async (e) => {
  await chrome.storage.local.set({ enabled: e.target.checked });
  chrome.runtime.sendMessage({ type: "omni:config-changed" }, () => setTimeout(refresh, 300));
});

$("poll").addEventListener("click", () => {
  $("poll").disabled = true;
  chrome.runtime.sendMessage({ type: "omni:poll-now" }, () => {
    $("poll").disabled = false;
    refresh();
  });
});

$("options").addEventListener("click", () => chrome.runtime.openOptionsPage());

refresh();
setInterval(refresh, 1500);
