/* 设置页：保存服务器地址、桥接令牌与开关；测试连接调用 /api/collect/bridge/status。 */
const $ = (id) => document.getElementById(id);

function showMsg(text, ok) {
  const el = $("msg");
  el.textContent = text;
  el.className = "msg " + (ok === true ? "ok" : ok === false ? "err" : "");
}

function normalizeServer(v) {
  return String(v || "").trim().replace(/\/+$/, "");
}

async function load() {
  const s = await chrome.storage.local.get(["server", "token", "enabled"]);
  $("server").value = s.server || "";
  $("token").value = s.token || "";
  $("enabled").checked = !!s.enabled;
}

$("save").addEventListener("click", async () => {
  const server = normalizeServer($("server").value);
  const token = String($("token").value || "").trim();
  const enabled = $("enabled").checked;
  if (server && !/^https?:\/\//i.test(server)) {
    showMsg("服务器地址需以 http:// 或 https:// 开头", false);
    return;
  }
  await chrome.storage.local.set({ server, token, enabled });
  chrome.runtime.sendMessage({ type: "omni:config-changed" }, () => {});
  showMsg(enabled ? "已保存，后台将自动开始轮询。" : "已保存。", true);
});

$("test").addEventListener("click", async () => {
  const server = normalizeServer($("server").value);
  const token = String($("token").value || "").trim();
  if (!server || !token) {
    showMsg("请先填写服务器地址与令牌", false);
    return;
  }
  showMsg("正在测试连接…", null);
  try {
    const res = await fetch(`${server}/api/collect/bridge/status`, {
      method: "GET",
      headers: { "X-Omni-Bridge-Token": token },
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 401 || res.status === 403) {
      showMsg("令牌无效或缺少 bridge 权限", false);
    } else if (!res.ok) {
      showMsg("连接失败：HTTP " + res.status + (data.error ? " " + data.error : ""), false);
    } else {
      showMsg(`连接成功：待领取 ${data.pending || 0} 个，执行中 ${data.leased || 0} 个${data.name ? "（" + data.name + "）" : ""}`, true);
    }
  } catch (e) {
    showMsg("连接失败：" + String((e && e.message) || e), false);
  }
});

$("poll").addEventListener("click", async () => {
  // 先把当前填写的值落盘再触发轮询
  const server = normalizeServer($("server").value);
  const token = String($("token").value || "").trim();
  await chrome.storage.local.set({ server, token, enabled: true });
  $("enabled").checked = true;
  chrome.runtime.sendMessage({ type: "omni:poll-now" }, () => {});
  showMsg("已触发一次轮询，可回到扩展图标查看状态。", true);
});

load();
