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

## 5 画布与模板库（P1 内核 + P2 执行器与接口 + P3 画布界面已实现；P4 AI 共编待实现）

设计稿见 [`docs/画布与模板库设计.md`](docs/画布与模板库设计.md)。已实现 P1（表结构、图模型、结构校验、数据驱动规则、契约、模板与 CLI）、P2（`omni/graph_runner.py` 执行器、Web 接口、画布 CLI `plan/run/apply`，离线端到端已验证）与 P3（`omni/static/index.html` 画布工作台：节点画布、检查器、校验、时间线视图、版本与模板面板）；AI 共编（P4）尚未实现。

- 内核只保留与领域无关的机制：DAG 图文档、结构校验、版本快照；阶段、成片口径、规则档位、端口类型词汇与模板全部是数据，可删除、可修改。
- 能力可声明 `ports`（端口名、类型词、`ordered` / `list`、`bind`）；未声明时由 `inputs` 与输出类型推导。4 个媒体组件已声明端口：`dashscope_t2i` 入 `prompt` 出 `image`；`dashscope_i2v` 入 `img`/`prompt` 出 `video`；`dashscope_tts` 入 `text` 出 `audio`；`compose_shots` 入有序 `videos` / `audios` / `subtitles` 出 `video`。
- 结构校验（error，不可关闭）：无环、节点/端口/组引用存在、必填参数由字面值 / 组参数（`$group.x`）/ 入边满足、资产只引用本人素材、模板占位符已声明且不残留。
- 约定规则（`error / warn / off`，数据驱动，默认仅 `warn`）：端口类型不匹配、未知参数、能力版本漂移；契约可启用 `capability_whitelist`、`no_command`、`output_type_present`、`max_nodes`。示例契约 `config/contracts/video_canvas.json` 可删可改，没有契约画布照常可用。
- 模板：`$param.<name>` 占位符在实例化时绑定（整串占位保留类型）；个人 / 团队模板存库，官方模板为 `config/templates/*.json`（示例 `short_drama_two_shots`）；团队模板不允许包含命令类能力，除非管理员显式确认。
- 版本：每次保存生成不可变快照（`canvas_versions` + 规则快照 + 事件日志）；支持乐观并发、版本命名与回滚（回滚生成新版本，不删历史）。
- 保存允许草稿（校验结果随保存返回）；运行 / 导出 / 存模板要求校验通过。

```bash
python -m omni canvas contracts
python -m omni template list
python -m omni template validate config/templates/short_drama_two_shots.json

# 从官方模板实例化一本画布（owner 传用户名或 id，缺省 0）
python -m omni canvas new --owner wbtest --template short_drama_two_shots \
  --param shot1_prompt="雨夜街头" --param shot2_prompt="霓虹倒影" --param narration="城市醒了" \
  --contract video_canvas

python -m omni canvas show <canvas_id> --owner wbtest
python -m omni canvas validate <canvas_id> [--contract video_canvas] [--json]   # 有 error 退出码 1
python -m omni canvas set <canvas_id> --graph graph.json --owner wbtest --note "改镜头"
python -m omni canvas versions <canvas_id> --owner wbtest
python -m omni canvas rollback <canvas_id> 1 --owner wbtest
python -m omni canvas label <canvas_id> 2 "成片 v1" --owner wbtest
python -m omni template save my_template.json --owner wbtest [--team]
```

### 5.1 执行器（P2）

- **触发**：只有手动运行，范围 `dirty`（全部待重跑节点）/ `nodes`（指定节点）/ `all`（整图）。编辑只通过哈希对比体现为“待重跑”，从不自动调用组件。
- **脏传播**：节点自身签名（能力名与版本、解析后的参数、实际引用到的组参数、入边与槽位顺序、引用素材是否仍在）与最近一次成功记录不同 → 该节点脏；脏再沿连线传播到全部下游；历史产物素材丢失也算脏。
- **缓存**：`node_runs` 按 `canvas_id + node_id + inputs_hash` 跨版本查找，`inputs_hash = sha256(能力名 + 能力版本 + 规范化参数 + 各端口输入资产 sha256 按槽位顺序 + 所有者)`；命中直接复用产物资产，不调用组件。`force`（`true` 或节点列表）可绕过缓存强制重跑。
- **调度**：拓扑分层、层间屏障、层内并行（默认 2，`--workers` / `OMNI_CANVAS_WORKERS` 可调）。
- **失败隔离**：节点失败只把其下游标 `blocked`，其它分支继续；修好后再次运行 `dirty` 即只重试失败/受阻分支，内容未变的下游仍可命中缓存。
- **预算**：`policy.json` 的 `budget.max_calls_per_run`（默认 40）与 `budget.default_tokens` 双上限；超限节点标 `blocked` 并记录原因，不发起调用。
- **凭证**：运行前扫描待执行节点规格里的 `{{env.X}}`，当前用户缺少对应 Key 时直接报错且不创建运行记录；调用始终以画布所有者身份注入用户级 Key。
- **记录**：`canvas_runs` 存运行批次（身份、版本、范围、目标、状态 `running/done/partial/failed`、调用/缓存/失败/阻断计数、预算与起止时间）；`node_runs` 存逐节点记录（状态、`cache_hit`、`inputs_hash`、产物资产、用量、错误）。
- **端口装配**：单值端口传标量，`ordered`/`list` 端口按 `slot` 顺序收集（无槽位的排在其后）；`bind` 为 `a.b` 时组装 JSON 对象（如 `compose_shots` 的 `manifest.videos`）；文本资产流入文本类端口传文本内容，其余传素材 ID。`compose_shots` 的 `manifest` 同时接受 `{"shots":[...]}` 与有序轨道 `{"videos":[...],"audios":[...],"subtitles":[...]}`（按槽位对齐）。

Web 接口沿用登录 Cookie 与 `X-Requested-With: omni` 校验头，跨用户访问一律 404：

| 方法与路径 | 作用 |
| --- | --- |
| `GET /api/canvases`、`POST /api/canvases` | 列表；新建空白画布或从整片模板实例化（`{title, template, values}`） |
| `GET /api/canvases/<id>?version=` | 读取当前或指定版本，附 `validation` 与逐节点 `state`（dirty/done/error/blocked/idle） |
| `POST /api/canvases/<id>/apply` | `{base_version, ops}` 原子应用变更；版本冲突 409，返回新版本与校验结果 |
| `POST /api/canvases/<id>/validate` | 运行结构检查与规则，返回 findings |
| `POST /api/canvases/<id>/run` | `{scope: dirty\|nodes\|all, node_ids?, force?, max_calls?, workers?}` 启动后台运行（202）；校验有 error 时 400 并附 findings，缺 Key 时 400 `need_key` |
| `GET /api/canvases/<id>/runs`、`GET /api/canvases/<id>/runs/<run_id>` | 运行列表；运行批次与逐节点结果（轮询用） |
| `GET /api/canvases/<id>/plan` | 运行计划（待执行/跳过节点、分层、脏原因），不执行 |
| `GET /api/canvases/<id>/versions`、`/events`、`POST /rollback`、`/label`、`/delete` | 版本、事件日志、回滚、命名、删除 |
| `POST /api/canvases/<id>/to-template` | `{name, kind?, description?, promote?}` 存为个人模板（素材参数自动剥离为 `$param.*`） |
| `GET /api/templates`、`GET /api/templates/<id>`、`POST /api/templates/<id>/publish` | 模板列表 / 详情；管理员发布到团队库（含命令类能力会被拒绝） |
| `GET /api/contracts` | 可用契约（官方 JSON + 库内版本） |

`apply` 支持的操作：`add_node`、`update_node`（`params` 替换 / `set_params` 合并 / `unset_params` 删除）、`remove_node`（级联删连线）、`add_edge`、`remove_edge`、`set_slot`、`reorder_port`（按 `edge_ids` 完整排列重排槽位）、`set_node_group`、`set_group`、`remove_group`、`set_contract`、`set_title`。一批操作原子生效，任一失败整批不落库。

```bash
python -m omni canvas plan <canvas_id> --owner wbtest                 # 看待重跑节点与分层
python -m omni canvas run <canvas_id> --owner wbtest                  # 跑全部待重跑节点（同步）
python -m omni canvas run <canvas_id> --scope nodes --node voice --force --owner wbtest
python -m omni canvas run <canvas_id> --scope all --force --owner wbtest
python -m omni canvas apply <canvas_id> --ops ops.json --expected-version 3 --owner wbtest
```

> 升级已有数据库后请重跑一次 `python tools/register_media_components.py`，把 `ports` 写入已注册的 4 个媒体组件（版本号 +1）。

### 5.2 画布界面（P3）

`omni/static/index.html` 新增「画布」视图（左侧栏「画布」入口，路由 `#canvas` / `#canvas/<id>`）；进入后隐藏任务侧栏，顶部保留「← 任务」返回。三栏布局：左侧 `模板库 / 我的画布`，中间节点画布（可切时间线视图），右侧检查器 `节点 / 校验 / 版本`。

- **画布**：按拓扑分层自动布局（可拖动节点，位置以 `update_node.pos` 落库；「自动布局」清除手动坐标）；端口按类型着色（文本/图片/视频/音频），连线可点选删除；成员节点显示为虚线组框并标注组参数；节点状态区分未运行 / 待重跑 / 运行中 / 完成（缓存）/ 失败 / 阻断。
- **节点检查器**：标题与能力、按能力 `inputs` 元数据生成的参数表单（枚举/布尔/数字/JSON/长文本，提示必填、默认值与 `$group.*` 引用）、按端口列出连线并可增删或上下移动槽位、产物预览（图片/视频/音频/文本）与用量/缓存标记；「保存修改」生成新版本并标脏下游；「运行此节点 / 运行此节点及下游 / 强制重跑 / 删除节点」。选中连线或组时切换为连线/组参数面板。
- **校验与运行**：校验徽标打开校验页签，findings 可定位节点/连线；`warn` 运行时二次确认、`error` 阻断。运行按钮按状态显示「运行 N 个待重跑 / 全部重跑 / 运行中…」，运行条轮询运行详情（700ms），显示完成/缓存/新调用/token 与逐节点结果。
- **时间线视图**：对有序输入端口（如 `compose_shots` 的 `videos` / `audios` / `subtitles`）按槽位渲染片段；拖拽或按钮调换顺序即 `reorder_port`，只让受影响的汇总节点待重跑。
- **版本**：版本列表支持只读查看历史（标题栏提示「历史版本只读」并禁用编辑）、设置标签、回滚（生成新版本）；最近运行可打开详情；删除画布需确认。
- **模板**：模板卡片套用（整片模板弹出参数表单，可选 `video_canvas` 契约）；「存为模板」列出可提升为模板参数的节点参数（字面值且非 `$group` 引用），勾选后调用 `/to-template` 存为个人模板；管理员可发布到团队库。
- **组件元数据**：`GET /api/caps` 对组件能力附带 `ports`（`{inputs, outputs}`）与 `inputs`（`describe_inputs` 描述），供前端渲染端口与参数表单；未声明 `ports` 时仍可推导。
- **后台运行状态**：只在全部拓扑层执行完后才离开 `running`（中间层结束仅刷新进度计数），避免界面轮询在最后一层完成前误判完成。

## 6 测试

```bash
python -m unittest discover -s tests -p "test_*.py"
python tests/e2e_runner.py
```

单元测试与离线端到端回归不访问外网，使用脚本化模型响应；`tests/test_auth.py` 覆盖账号、会话、API Key 加密与多用户隔离；`tests/test_canvas.py` 覆盖画布图模型、结构校验、规则档位、契约、模板与画布 CLI；`tests/test_graph_runner.py` 用模拟 provider + 真实 FFmpeg 验证两镜短剧全链路、槽位重排只重新合成、改一个镜头只重跑该分支、失败隔离与重试、预算阻断、缺 Key 预检、强制重跑、后台运行状态不提前结束、apply 并发冲突与回滚、模板保存/发布限制及画布 Web 接口。画布界面（P3）另用本地 Playwright 脚本（不随仓库分发，避免引入非标准库依赖）在离线模拟 provider 上走查模板新建/套用、节点与组参数编辑、运行轮询、产物预览、时间线槽位重排、版本只读/标签/回滚、存为模板与加删节点的校验联动。

## 7 目录结构

| 路径 | 内容 |
| --- | --- |
| `omni/kernel.py` | 动作解析、配置校验、提示词装配 |
| `omni/orchestrator.py` | oct 编排循环、暂停与恢复、主记忆写入与注入 |
| `omni/store.py` | SQLite 存储：任务、决策、评审、主记忆、模式与能力 |
| `omni/auth.py` | 账号、会话与用户级 API Key（PBKDF2、Cookie 会话、Key 加密存储与轮换） |
| `omni/canvas.py` | 节点画布：图模型、结构校验、规则引擎、契约、模板、版本快照与 apply 操作 |
| `omni/graph_runner.py` | 画布执行器：拓扑分层、脏传播、内容哈希缓存、失败隔离、预算、按用户 Key 与运行记录 |
| `omni/web.py`、`omni/static/index.html`、`omni/static/login.html` | Web 服务、登录页与单页工作台 |
| `omni/evolve.py`、`omni/vcs.py` | 自我进化：fork 内修改源码、候选审批与合并 |
| `omni/capabilities.py`、`omni/invoke.py` | 能力注册表与组件调用 |
| `omni/providers.py`、`omni/evaluator.py` | 模型调用与评审聚合 |
| `config/` | 模型、角色提示词、策略配置；`contracts/` 示例契约、`templates/` 官方模板（均可删改） |
| `tests/` | 单元测试与离线回归用例 |
| `tools/` | 媒体合成与组件注册脚本 |
| `docs/` | 项目理解与选型记录；[`画布与模板库设计.md`](docs/画布与模板库设计.md) 为画布设计稿 |
