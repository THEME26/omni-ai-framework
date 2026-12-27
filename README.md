# omni-ai-framework 项目说明

| 项目 | 内容 |
| --- | --- |
| 文件类别 | 项目说明 |
| 适用范围 | omni 交付框架：定位、安装配置、多用户登录与 API Key、使用入口、目录结构 |
| 编制日期 | 2026-12-27 |

## 1 定位

人机协同的任务交付框架。输入一条思路，oct 编排子 agent 执行到成品，交付后停止。

- 问不问由 oct 自行判断，尺度偏保守。提问时给出选项与推荐，用户可点选或自行补充。
- 能力缺口由框架自行补齐（接入、技能、组件）；缺凭证时先接通链路再向用户索要；需要人工完成的事项交给用户，并注明做完后从何处接续。
- 做法沉淀为框架资产；本轮选择只写入任务记录与主记忆。跨任务沿用上次决定须先列为选项并经用户确认。
- 主记忆自动记录询问判例与用户明确表态；用户明确要求不再询问的类别，后续直接按 AI 判断执行。

## 2 环境与配置

- Python 3.11 及以上，运行时零第三方依赖。
- 模型提供方在 `config/models.json` 配置（默认 dashscope 兼容接口），角色分档与提示词在 `config/roles.json`，质量门禁与预算在 `config/policy.json`。
- **API Key 归每个登录账号所有**：登录后在 Web「配置」页填写并保存，按账号隔离、加密存放；服务器不再预置共享 Key，`config/models.json` 只保留 `base_url`、模型映射与可选的 `api_key_env`（CLI 回退用）。
- Key 解析顺序：当前登录用户的 Key（同 provider 可存多条；未设「首选」时按最久未使用轮换，设为首选固定优先）→ CLI 本地回退 `api_key_file` / `api_key_env`（`DASHSCOPE_API_KEY`）。
- 媒体生成类组件（DashScope 文生图 / 图生视频 / 语音合成，模板写 `Bearer {{env.DASHSCOPE_API_KEY}}`）调用时同样按当前登录用户的 Key 解析同名环境变量，按用户隔离，未配置时回退进程环境；`python tools/register_media_components.py` 可注册这组 API 能力与本地合成组件 `compose_shots`。
- 数据目录 `data/`（SQLite 库、素材、工作目录、`.master_key`）与 `.workbuddy/` 均已忽略，不入库。

## 3 账号与登录

- 首次部署先创建管理员账号（密码至少 8 位）：

```bash
python -m omni user add admin --admin
python -m omni user list
python -m omni user passwd admin
python -m omni user remove someone
```

- 浏览器打开 Web 入口会跳转到 `/login` 登录页；登录后左侧栏底部显示当前账号、角色与「配置」入口。
- 「配置」页：
  - **我的 API Key**：添加 / 删除 / 设为首选（只显示 `sk-xxx…abcd` 脱敏提示，完整 Key 不再回显）。
  - **修改密码**：改密后其他设备上的会话失效，当前会话保留。
  - **用户管理**（仅管理员）：新增用户、重置密码、删除用户（至少保留一个管理员，不能删除自己）。
- 安全设计：密码 PBKDF2-HMAC-SHA256（随机盐，210000 轮）；会话 token 放 HttpOnly + SameSite=Lax Cookie（HTTPS 下加 Secure），库里只存其 SHA-256；API Key 以 `data/.master_key` 做 HMAC-SHA256 计数器流加密并附校验；写请求要求 `X-Requested-With: omni` 头；同 IP 连续登录失败 5 次锁 300 秒。
- 数据归属：任务、素材、主记忆按账号隔离（跨账号访问返回 404）；行为模式、能力库与工作目录为团队共享。
- 反向代理部署：由 nginx 等终止 TLS 并反代到 `127.0.0.1:8765`，转发 `X-Forwarded-Proto`；nginx 的 basic auth 可移除，由应用登录接管（应用内已做认证与限速）。

## 4 使用入口

```bash
# 提交任务并执行到交付或等待确认
python -m omni run "需求描述" --dial standard --budget 40000

# 交互会话：等待确认时就地回复，交付后继续下一条
python -m omni agent

# 回复等待确认的任务 / 在已完成任务上继续
python -m omni resume <task_id> --answer "继续"
python -m omni continue <task_id> --text "继续指令"

# 任务与素材查询
python -m omni tasks
python -m omni show <task_id>
python -m omni assets

# 本地 Web 页面（默认 http://127.0.0.1:8765，未登录跳转 /login）
python -m omni serve --port 8765
```

- `--dial`：`quick` / `standard` / `extreme`，控制评审数量。
- `--dispatch`：`auto` / `single` / `swarm`，派发建议，非硬约束。
- 能力管理命令：`pattern`、`skill`、`mcp`、`component`、`evolve`、`call`、`export`、`import`、`workspace`、`user`。

## 5 画布与模板库（设计稿，未实现）

节点式画布用于视频等“素材 × 结构”型创作，设计稿见 [`docs/画布与模板库设计.md`](docs/画布与模板库设计.md)。要点如下：

- 内核只保留与领域无关的机制：DAG 图文档、拓扑执行、内容哈希缓存、版本快照、权限与预算。
- 阶段、成片口径、校验规则档位、端口类型词汇与模板全部是数据，可修改、可删除，也可由 `evolve` 提案。
- 成片顺序由图中某个节点的有序输入端口决定，时间线视图只是该端口的渲染，不单独存第二份文档。
- 编辑只标脏不自动调用；点“运行”才执行，未变化的节点复用缓存产物。

## 6 测试

```bash
python -m unittest discover -s tests -p "test_*.py"
python tests/e2e_runner.py
```

单元测试与离线端到端回归不访问外网，使用脚本化模型响应；`tests/test_auth.py` 覆盖账号、会话、API Key 加密与多用户隔离。

## 7 目录结构

| 路径 | 内容 |
| --- | --- |
| `omni/kernel.py` | 动作解析、配置校验、提示词装配 |
| `omni/orchestrator.py` | oct 编排循环、暂停与恢复、主记忆写入与注入 |
| `omni/store.py` | SQLite 存储：任务、决策、评审、主记忆、模式与能力 |
| `omni/auth.py` | 账号、会话与用户级 API Key（PBKDF2、Cookie 会话、Key 加密存储与轮换） |
| `omni/web.py`、`omni/static/index.html`、`omni/static/login.html` | Web 服务、登录页与单页工作台 |
| `omni/evolve.py`、`omni/vcs.py` | 自我进化：fork 内修改源码、候选审批与合并 |
| `omni/capabilities.py`、`omni/invoke.py` | 能力注册表与组件调用 |
| `omni/providers.py`、`omni/evaluator.py` | 模型调用与评审聚合 |
| `config/` | 模型、角色提示词、策略配置 |
| `tests/` | 单元测试与离线回归用例 |
| `tools/` | 媒体合成与组件注册脚本 |
| `docs/` | 项目理解与选型记录；[`画布与模板库设计.md`](docs/画布与模板库设计.md) 为画布设计稿 |
