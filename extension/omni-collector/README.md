# Omni 采集助手（Chrome / Edge 扩展）

把日常使用的 Chrome 或 Edge 浏览器接入 omni 的「扩展桥」：后台长轮询领取采集任务或浏览器操作步骤，在真实浏览器（含登录态）里打开页面、执行动作，并把渲染后的 HTML 与结果回传给 omni。

## 安装

1. 在 omni 服务器上创建一个 `bridge` 令牌（明文只显示一次）：

   ```bash
   omni token add my-chrome --scope bridge
   ```

2. Chrome 打开 `chrome://extensions`（Edge 打开 `edge://extensions`），开启「开发者模式」。
3. 点击「加载已解压的扩展程序」，选择本目录 `extension/omni-collector`。
4. 点击扩展图标 →「打开设置」，填写：
   - **omni 服务器地址**：例如 `https://101.201.214.201` 或 `http://127.0.0.1:8765`（只填到端口，不带路径）；
   - **桥接令牌**：上一步得到的 `omni_…`；
   - 勾选「启用自动轮询」并保存，点「测试连接」应显示 `连接成功：待领取 N 个…`。

## 使用

- 在 omni 中创建 `engine=extension` 的采集器并运行（或为其设置定时计划），例如：

  ```bash
  omni collect add news.json          # news.json 里 "engine": "extension"
  omni collect run news               # 立即返回 waiting_browser，由扩展领取执行
  omni collect run news --wait 90     # 同步等待扩展回传结果
  ```

- 需要临时操作浏览器（打开页面、点击、填写、抽取文本）时：

  ```bash
  omni collect ops --steps steps.json --wait
  ```

  `steps.json` 形如：

  ```json
  [
    {"op": "open", "url": "https://example.com"},
    {"op": "wait", "selector": "#search"},
    {"op": "fill", "selector": "#search", "value": "omni"},
    {"op": "press", "selector": "#search", "key": "Enter"},
    {"op": "extract", "selector": ".result", "attr": "text"}
  ]
  ```

- 支持的动作：`open`、`wait`（等选择器出现）、`wait_ms`、`click`、`fill`、`press`、`scroll`（`to`: `bottom` / `top` / 选择器）、`extract`（`selector` + `attr`: `text` / `html` / 属性名）。

## 行为说明

- 后台 Service Worker 通过 `chrome.alarms`（每 0.5 分钟）唤醒，并长轮询 `POST /api/collect/bridge/next?wait=20`（请求头 `X-Omni-Bridge-Token`）。
- 接到 `collect` 任务：为每个 URL 打开一个不激活的标签页，等加载完成 → `browser.wait_selector` → `browser.wait_ms` → 滚动 `browser.scroll` 次 → 执行 `browser.actions` → 取 `document.documentElement.outerHTML`，回传 `{pages:[{url, final_url, status, title, html, actions}]}`，随后关闭标签页。
- 接到 `ops` 任务：在一个不激活的标签页中顺序执行步骤，回传 `{url, title, html, results:[{op, ok, value?, error?}]}`。
- 回传 `POST /api/collect/bridge/result`：`{task_id, ok, result, error}`。
- 令牌无效（401/403）时自动停止轮询并在弹窗提示；网络异常每 3 秒重试；服务端任务租约 120 秒，浏览器中途关闭时任务会自动回到待领取队列。
- 弹窗可查看连接状态、最近一次任务结果，并可手动「立即轮询」。

## 权限

| 权限 | 用途 |
| --- | --- |
| `tabs` | 打开、导航、关闭隐藏标签页，读取最终 URL 与标题 |
| `scripting` | 在目标页面注入脚本：等待选择器、点击/填写/按键/滚动/抽取与读取 HTML |
| `storage` | 保存服务器地址、令牌、开关与最近状态 |
| `alarms` | 定时唤醒 Service Worker 维持轮询 |
| `<all_urls>` | 允许打开并操作任意被采集站点（以及访问你的 omni 服务器） |

扩展不加载任何远程代码，所有逻辑都在本目录的脚本里。
