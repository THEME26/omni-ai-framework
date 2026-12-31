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
- **可选依赖**：网站采集的 `aiohttp` 引擎需要 `aiohttp`，`playwright` 引擎需要 `playwright` 及其浏览器内核（`pip install aiohttp` / `pip install playwright && python -m playwright install chromium`）；不安装时服务照常运行，只有对应引擎报 `EngineUnavailable`，扩展引擎与数据分发不依赖第三方库。

### 2.1 模型池与自适应选型（P5）

`config/models.json` 是模型池：`providers` 可登记多个 OpenAI 兼容端点（各自 `base_url` 与 `api_key_env`，用户在「配置」页按 provider 填自己的 Key），`tiers` 是任意命名的 LLM 档位（建议小写，如 `astra` / `kimi` / `deepseek`），可带 `label`、`description`、`tags`、`cost`（相对成本，仅展示给选型）；`media` 是图片/视频/语音的媒体模型名录。改完配置即可用，不做白名单或费用上限，能选哪些模型由用户配置的 Key 决定（上下文里标 ✅ 可用 / ⚠️未配置Key）。

```json
{
  "providers": {
    "dashscope": {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "api_key_env": "DASHSCOPE_API_KEY"},
    "example": {"base_url": "https://api.example.com/v1", "api_key_env": "EXAMPLE_API_KEY"}
  },
  "tiers": {
    "astra":    {"provider": "example", "model": "gpt-6.3-astra", "label": "主脑", "tags": ["规划", "推理"], "cost": 5},
    "kimi":     {"provider": "example", "model": "kimi-k3.2-flash", "label": "规划", "tags": ["规划", "长文"], "cost": 2},
    "deepseek": {"provider": "example", "model": "deepseek-v4.1-flash", "label": "执行", "tags": ["执行"], "cost": 1}
  },
  "media": {
    "video": [{"name": "happywan", "provider": "example", "model": "happywan-1.0", "description": "高质量视频", "cost": 2}],
    "image": [{"name": "qwen-image-2.0", "provider": "dashscope", "model": "qwen-image-2.0"}],
    "audio": [{"name": "qwen3-tts-flash", "provider": "dashscope", "model": "qwen3-tts-flash"}]
  }
}
```

- 角色默认档位：`roles.json` 的 `oct.tier`（主循环）、`subagent.tier`（子任务未指定时）、`compressor.tier`；`policy.json` 的 `evaluators[].tier` 也须是已注册档位（改名档位时同步修改这两处，否则校验不通过）。
- **oct 自行选型**：每步上下文注入「可选模型档位」（含模型、标签、说明、相对成本、默认角色、Key 可用性）与「可选媒体模型」。`spawn_swarm` 每个子任务可写自己的 `tier` 用不同模型（如规划子任务用 `kimi`、执行子任务用 `deepseek`）；`propose_plan` 可写 `tier`，由该档位模型基于 oct 的计划草稿生成最终计划（不填或与主脑同档则 oct 直接给出；指定档位调用失败或输出为空时回退 oct 原计划并记入台账）；未注册的 `tier` 忽略并用默认。
- **媒体模型**：画布节点用 `params.model` 指定（`dashscope_t2i` / `dashscope_i2v` 等组件支持 `{{model}}` 参数），`call` 组件用 `args.model`；`media` 条目的 `name` 用于展示、`model` 是实际填给组件的模型名，`capability` 可指定专用组件（缺省按模态用 `dashscope_t2i` / `dashscope_i2v` / `dashscope_tts`；语音组件当前模型固定为 `qwen3-tts-flash`，换模型需新组件）。跨 provider 的媒体模型需注册对应组件（`evolve kind=component` 或注册脚本）并把端点与 Key 环境变量对上；`media` 中引用未定义 provider 的条目会被忽略。
- **回退与台账**：子任务指定档位调用失败（如该 provider 未填 Key）会自动回退默认子 agent 档位并在决策台账 `fallback` / `requested_tier` 中标注；画布节点运行的 `usage_json` 记录实际 `model`，`call` 动作台账也记录 `model`；`evolve.kernel` 自改提示词/配置时沿用同一套校验。
- **兼容性**：`enable_thinking` 请求字段默认只发给 DashScope（provider 名为 `dashscope` 或 `base_url` 含 `dashscope`）；接其它 OpenAI 兼容端点时默认不发送，若该端点支持该字段可在 provider 配置里加 `"send_enable_thinking": true`（DashScope 可设 `false` 关闭）。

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

## 5 画布与模板库（P1 内核 + P2 执行器与接口 + P3 画布界面 + P4 AI 共编与进化已实现）

设计稿见 [`docs/画布与模板库设计.md`](docs/画布与模板库设计.md)。已实现 P1（表结构、图模型、结构校验、数据驱动规则、契约、模板与 CLI）、P2（`omni/graph_runner.py` 执行器、Web 接口、画布 CLI `plan/run/apply`，离线端到端已验证）、P3（`omni/static/index.html` 画布工作台：节点画布、检查器、校验、时间线视图、版本与模板面板）与 P4（`omni/graph_tools.py` 受控图工具与编排器 `graph` 动作、画布与任务绑定、AI 批次版本与 diff、`evolve` 对模板/契约/端口类型词的提案与回滚）。

- 内核只保留与领域无关的机制：DAG 图文档、结构校验、版本快照；阶段、成片口径、规则档位、端口类型词汇与模板全部是数据，可删除、可修改。
- 能力可声明 `ports`（端口名、类型词、`ordered` / `list`、`bind`）；未声明时由 `inputs` 与输出类型推导。4 个媒体组件已声明端口：`dashscope_t2i` 入 `prompt` 出 `image`；`dashscope_i2v` 入 `img`/`prompt` 出 `video`；`dashscope_tts` 入 `text` 出 `audio`；`compose_shots` 入有序 `videos` / `audios` / `subtitles` 出 `video`。
- 结构校验（error，不可关闭）：无环、节点/端口/组引用存在、必填参数由字面值 / 组参数（`$group.x`）/ 入边满足、资产只引用本人素材、模板占位符已声明且不残留。
- 约定规则（`error / warn / off`，数据驱动，默认仅 `warn`）：端口类型不匹配、未知参数、能力版本漂移；契约可启用 `capability_whitelist`、`no_command`、`output_type_present`、`max_nodes`。示例契约 `config/contracts/video_canvas.json` 可删可改，没有契约画布照常可用。
- 模板：`$param.<name>` 占位符在实例化时绑定（整串占位保留类型）；个人 / 团队模板存库，官方模板为 `config/templates/*.json`（新增文件即生效，无需重启）；团队模板不允许包含命令类能力，除非管理员显式确认。仓库内置 5 个官方模板：`short_drama_two_shots`（两镜短剧整片）、`single_shot_i2v`（单镜头图生视频）、`poster_t2i`（海报文生图）、`narration_single_shot`（单镜口播成片）、`voice_clip`（口播配音子图片段）。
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
| `GET /api/canvases/<id>/diff?from=&to=` | 两个版本的图差异（节点/连线/组的新增、删除、字段与参数改动及文字摘要）；`from=0` 表示与空图对比 |
| `GET /api/canvases/<id>/versions`、`/events`、`POST /rollback`、`/label`、`/delete` | 版本、事件日志、回滚、命名、删除 |
| `POST /api/canvases/<id>/to-template` | `{name, kind?, description?, promote?}` 存为个人模板（素材参数自动剥离为 `$param.*`） |
| `GET /api/templates`、`GET /api/templates/<id>`、`POST /api/templates/<id>/publish` | 模板列表 / 详情；管理员发布到团队库（含命令类能力会被拒绝） |
| `GET /api/contracts`、`GET /api/port-types` | 可用契约（官方 JSON + 库内版本）；端口类型词表（内置 + 共享 + 个人） |
| `POST /api/evolve`、`GET /api/evolutions`、`POST /api/evolutions/<id>/<approve\|reject\|rollback>` | 自进化提案（能力/pattern/内核/模板/契约/端口类型词）与审批/驳回/回滚 |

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

### 5.3 AI 共编与进化（P4）

编排器（oct）在 JSON 决策里新增 `{"action":"graph","tool":"…","reason":"…", …工具参数}`，统一经 `omni/graph_tools.py` 的受控工具层读写画布；AI 不能直接改库或执行任意命令，所有编辑都落为 `apply_ops` 原子批次（`source="ai"`，版本备注 `AI: <tool> — <reason>`）。

| 工具 | 作用 |
| --- | --- |
| `list` | 列出当前用户画布；附带当前任务绑定的 `canvas_id` |
| `read` | 读取画布指定/当前版本完整图、校验结果、逐节点状态、脏原因与最近运行 |
| `create` | 用官方/个人模板（`template` + `values`）或给定 `graph` 新建画布，并自动绑定到当前任务 |
| `add_node` / `remove_node` | 按能力名与可用 id 添加节点（需存在有效组件能力）；删除节点级联删边 |
| `update_params` | 改节点参数（`params` 合并 / `replace` 替换 / `unset` 删除）以及标题、备注、能力、组；或改组参数/标题/父子关系 |
| `connect` / `disconnect` | 连线（有序输入端口自动分配下一个槽位）与断开（按边 id 或端点匹配） |
| `group_shots` / `rebuild_shot` | 创建/调整镜头组；改镜头组参数（`prompt` 同步到组内出图节点的字面值提示词，不覆盖 `$group.*` 引用；也可 `node_params` 单独调某成员） |
| `run` | 按 `scope`（dirty/nodes/all）、`force`、`force_nodes`、`workers`、`max_calls`、`budget_tokens` 运行；默认同步等待并返回产物列表；缺 Key 返回带「请让用户到配置页填写 API Key」的错误 |
| `export` | 把当前画布存为个人模板（`kind`、`description`、`promote`），或导出差分（`diff`） |
| `diff` | 两个版本的图差异（`from`/`to`，缺省为当前版本与上一版本） |

- **任务绑定与上下文**：任务状态记录 `canvas_id`；`run()` 收到需求中形如 `cv_xxxxxxxxxx` 的画布 id 时自动校验归属并绑定；需求或用户回复涉及视频/短片/分镜/配音/成片/海报/画布/工作流等媒体生产时，oct 提示词会追加“可用 `action=graph`”的提示。每步 oct 上下文注入当前画布摘要（节点/组/连线/校验/待重跑/最近运行）以及最近一次工具结果（截断至 20KB），未绑定画布时列出我的画布与可用模板。工具调用写入决策台账（`dtype="graph"`）。
- **AI 批次版本与 diff**：模板实例化为版本 `template`、人工编辑为 `human`、AI 编辑为 `ai`、回滚为 `rollback`；`diff_graphs` 比较节点/连线/组的增删与字段/参数变化并生成中文摘要，`GET /api/canvases/<id>/diff?from=&to=` 暴露给界面；版本列表每条记录带 `Δ` 按钮，弹出「版本改动对比」对话框（新增/删除/修改计数、分区明细与旧值 → 新值）。
- **`evolve` 扩展**：提案类型 `template` / `contract` / `port_type`（连同原有 `skill|mcp|component|pattern|kernel`）。模板与端口类型词保存为个人层，状态 `applied`，`rollback` 可恢复上一版本（首次创建则删除）；契约提案先落入 `pending`，管理员 `approve` 后才写入团队契约库（同 id 在官方版本基础上递增，不再被官方 v1 遮蔽），`rollback` 删除对应版本并退回官方版本；非法模板/契约/类型词（含循环父子关系）直接拒绝并记录原因。
- **端口类型词汇**：新增 `port_types` 表与 `GET /api/port-types`；内置 `text/image/video/audio/json/any/asset/file`，库内类型词可声明父类型（如 `subtitle → text`），连线校验按父链兼容判断；内置名称不可覆写。
- **提示词**：`config/roles.json` 升到 v11，oct 系统提示补充 `graph` 动作与各工具参数说明、媒体需求优先使用画布的规则，以及 `evolve` 的类型清单与契约审批说明。

## 6 采集与数据分发（定时网站采集 + omni 集群化）

框架内置「定时采集网站 → 结构化字段抽取 → 入库去重 → 订阅推送 / 游标拉取」，并可用同一套协议在多个 omni 节点之间交换数据。设计细节见 [`docs/采集与分发设计.md`](docs/采集与分发设计.md)。

- **三种采集引擎**：`aiohttp`（并发 HTTP 抓取，解析静态 HTML 或 JSON）、`playwright`（无头 Chromium/Chrome/Edge 渲染 JS 页面并可执行点击/填写等动作）、`extension`（把任务交给安装了 [`extension/omni-collector`](extension/omni-collector/README.md) 的 Chrome/Edge，在真实登录态浏览器里打开页面并回传 HTML）。前两者在服务端执行，缺失依赖时运行记录标 `failed` 并给出安装提示；扩展引擎为异步桥接（运行状态 `waiting_browser`，`--wait` 可同步等待）。
- **字段抽取**（`omni/scrape.py`，零依赖）：HTML 用 CSS 子集选择器（标签、`#id`、`.class`、`[attr]` 及 `^= $= *= ~=`、后代、`>`、逗号分组；不支持伪类/兄弟），JSON 用点路径 `data.items[0].title`；字段支持 `selector / attr(text|html|属性) / all / absolute / regex+group / default` 与 `limit`。
- **定时计划**：`every`（秒数或 `30s / 10m / 2h / 1d`）或 5 段 cron（`分 时 日 月 周`，支持 `* , - /` 与英文月/周缩写）。`web.serve()` 启动进程内调度线程（每 `OMNI_SCHEDULER_POLL` 秒，默认 30）执行到期计划并重试投递；`OMNI_SCHEDULER=off` 可关闭自动调度（手动运行/`omni collect tick` 仍可用），适合低配服务器。
- **数据协议 `omni.feed.v1`**：信封含 `schema / dataset / source / batch_id / produced_at / records[]`；记录字段 `key / title / url / summary / content / published_at / tags / raw`（未知字段保留），按 `(dataset, key)` 去重，坏记录逐条拒绝不影响同批。推送接口 `POST /api/feed/ingest`（`feed:ingest` 令牌或登录会话），游标拉取 `GET /api/feed/pull?dataset=&cursor=&limit=`（`feed:pull` 令牌，返回新的 `cursor` 与 `has_more`）。订阅用 webhook 把新批次按同一信封推给目标端（`Authorization: Bearer`，失败指数退避、最多 5 次）。
- **服务令牌**：`omni token add <name> --scope feed:ingest,feed:pull,bridge`（明文只显示一次，库里只存哈希）；`feed:*` 用于节点间推/拉，`bridge` 专用于浏览器扩展。

```bash
# 采集器与运行
omni collect add news.json          # {name, engine, spec} 或直接 spec；同名即更新并 version+1
omni collect list / show <ref> / enable <ref> / disable <ref> / remove <ref>
omni collect run <ref> [--wait] [--timeout 60] [--json]
omni collect runs [--collector <id>] / result <run_id> / tick
omni collect ops --steps steps.json [--wait]        # 经浏览器扩展执行 open/wait/click/fill/press/scroll/extract

# 定时计划
omni collect schedule add news --every 10m
omni collect schedule add news --cron "0 */2 * * *"
omni collect schedule list / pause <ref> / resume <ref> / remove <ref>

# 数据推送、拉取与订阅
omni feed push data.json [--dataset ds --source src] [--no-dispatch] [--json]
omni feed pull [--dataset ds] [--cursor 0] [--limit 100] [--out out.json]
omni feed subscribe to-node-b https://b.example.com/api/feed/ingest --dataset news.example --token omni_...
omni feed subscriptions / unsubscribe <ref> / deliveries / deliver

# 令牌
omni token add node-a --scope feed:ingest,feed:pull / list / revoke <ref>
```

- **集群化**：节点 B 建 `feed:ingest` 令牌后，节点 A `omni feed subscribe` 指向 B 的 `/api/feed/ingest` 即可持续推送；或节点 B 用 `feed:pull` 令牌定时从 A 的 `/api/feed/pull` 按 `cursor` 增量拉取。每对节点一套令牌与订阅，数据集建议用 `<业务>.<来源>` 命名。
- **Web 接口**：`/api/collect/collectors*`、`/api/collect/runs*`、`/api/collect/schedules*`、`/api/collect/tick`、`/api/collect/browser/ops`、`/api/collect/bridge/{status,next,result,tasks}`、`/api/feed/{ingest,pull,datasets,records,batches,subscriptions,deliveries,deliver}`、`/api/tokens*`；机器接口用 Bearer / `X-Omni-Bridge-Token` 头，`/api/collect/bridge/*` 与 `/api/feed/*` 支持跨域预检（`OPTIONS`）。
- **浏览器扩展**：`extension/omni-collector/` 为 Manifest V3 扩展（Chrome/Edge 通用），在扩展设置页填服务器地址与 `bridge` 令牌并启用后，后台长轮询领取任务、操作隐藏标签页并回传结果；用法见 [`extension/omni-collector/README.md`](extension/omni-collector/README.md)。

## 6.5 AI 公司动向与公告门户（AI Pulse）

- **默认 `/` 为公开门户**：展示全球 AI 公司最新动向、模型发布与官方公告（免登录可读，支持公司/分类/关键词/时间/来源筛选、焦点推荐、详情抽屉、深色模式与移动端自适应）；原 omni 工作台隐藏至 **`/omni`**（未登录跳 `/login?next=/omni`）。
- **独立数据库**：使用 `data/intel.db`（可用 `OMNI_INTEL_DB` 覆盖）专门存储资讯条目、预置 AI 公司字典、数据源配置与同步日志，首次启动自动写入 21 个官方源配置与 278 条真实种子数据。
- **更新方式**：登录后门户右上角有「同步数据源 / 数据源」按钮支持手动拉取与增删源；也可运行 `omni intel sync`，或通过 `/api/intel/ingest`（Bearer `feed:ingest` 令牌或登录会话+CSRF）接收推送；推送到 `omni.feed.v1` 的 `ai.news` / `ai.announcements` 数据集也会自动镜像入库。默认不在生产环境开启定时任务（`OMNI_SCHEDULER=off`）。详见 [`docs/AI情报库与门户设计.md`](docs/AI情报库与门户设计.md)。

## 7 测试

```bash
python -m unittest discover -s tests -p "test_*.py"
python tests/e2e_runner.py
```

单元测试与离线端到端回归不访问外网，使用脚本化模型响应；`tests/test_auth.py` 覆盖账号、会话、API Key 加密与多用户隔离；`tests/test_canvas.py` 覆盖画布图模型、结构校验、规则档位、契约、模板与画布 CLI；`tests/test_graph_runner.py` 用模拟 provider + 真实 FFmpeg 验证两镜短剧全链路、槽位重排只重新合成、改一个镜头只重跑该分支、失败隔离与重试、预算阻断、缺 Key 预检、强制重跑、后台运行状态不提前结束、apply 并发冲突与回滚、模板保存/发布限制、节点媒体模型参数透传与 usage 记录及画布 Web 接口（含版本 diff 与端口类型词接口）；`tests/test_p4_collab.py` 覆盖 P4：图差异与端口类型词父子兼容、受控图工具全链路与结构化错误、编排器 `graph` 动作循环/画布绑定/上下文注入/AI 版本来源、`evolve` 模板/契约/端口类型词的提案、审批、拒绝与回滚；`tests/test_p5_models.py` 覆盖 P5：档位元数据与媒体名录解析、Key 可用性、oct 上下文注入、按子任务选档与台账、选定规划档位生成计划及各类回退、媒体模型写入画布节点与 diff。`tests/test_feed.py` 覆盖数据分发：信封校验、入库去重与拒绝明细、游标分页、订阅投递（Bearer 头、失败退避与 5 次上限、数据集过滤）、服务令牌权限隔离；`tests/test_collect.py` 覆盖网站采集：DOM 与 CSS/JSON 抽取、采集器校验、`aiohttp` 引擎对本地 stub 站点的抓取与部分失败、`playwright` 可选引擎、扩展桥领取→回传→入库与租约重领、`ops` 动作、`every`/cron 解析与 `tick` 生命周期，以及采集/计划/桥接/令牌/feed 的 Web 接口与 CORS 预检。画布界面另用本地 Playwright 脚本（不随仓库分发，避免引入非标准库依赖）在离线模拟 provider 上走查模板新建/套用、节点与组参数编辑、运行轮询、产物预览、时间线槽位重排、版本只读/标签/回滚、版本 diff 对话框、存为模板与加删节点的校验联动。

## 8 目录结构

| 路径 | 内容 |
| --- | --- |
| `omni/kernel.py` | 动作解析、配置校验、提示词装配 |
| `omni/orchestrator.py` | oct 编排循环、暂停与恢复、主记忆写入与注入 |
| `omni/store.py` | SQLite 存储：任务、决策、评审、主记忆、模式与能力 |
| `omni/auth.py` | 账号、会话与用户级 API Key（PBKDF2、Cookie 会话、Key 加密存储与轮换） |
| `omni/canvas.py` | 节点画布：图模型、结构校验、规则引擎、契约、模板、版本快照与 apply 操作 |
| `omni/graph_runner.py` | 画布执行器：拓扑分层、脏传播、内容哈希缓存、失败隔离、预算、按用户 Key 与运行记录 |
| `omni/graph_tools.py` | AI 受控图工具（读图/增删节点/改参/连线/分镜/运行/存模板/diff），供编排器 `graph` 动作调用 |
| `omni/web.py`、`omni/static/index.html`、`omni/static/login.html` | Web 服务、登录页与单页工作台（`/omni`） |
| `omni/intel.py`、`omni/static/intel.html` | AI 公司动向与公告库（`data/intel.db`）、多格式源解析与公开门户页（`/`） |
| `omni/evolve.py`、`omni/vcs.py` | 自我进化：fork 内修改源码、候选审批与合并 |
| `omni/capabilities.py`、`omni/invoke.py` | 能力注册表与组件调用 |
| `omni/scrape.py` | 零依赖 HTML DOM / CSS 子集选择器 / JSON 路径与字段抽取 |
| `omni/collect.py` | 采集器（aiohttp / playwright / extension）、扩展桥任务队列、cron 调度与调度线程 |
| `omni/feed.py`、`omni/tokens.py` | `omni.feed.v1` 数据入库去重、订阅投递与游标拉取；服务令牌与权限 |
| `extension/omni-collector/` | Chrome/Edge MV3 扩展：领取桥接任务、操作标签页并回传结果 |
| `omni/providers.py`、`omni/evaluator.py` | 模型调用与评审聚合 |
| `config/` | 模型、角色提示词、策略配置；`contracts/` 示例契约、`templates/` 官方模板（均可删改） |
| `tests/` | 单元测试与离线回归用例 |
| `tools/` | 媒体合成与组件注册脚本 |
| `docs/` | 项目理解与选型记录；[`画布与模板库设计.md`](docs/画布与模板库设计.md) 为画布设计稿；[`采集与分发设计.md`](docs/采集与分发设计.md) 为采集、分发与集群化设计稿 |

### 每日 07:00 简报（AI Daily Digest）

- **开关独立**：设置 `.env` 中 `OMNI_INTEL_DAILY_ENABLED=1`（默认 `0`）、`OMNI_INTEL_DAILY_TIME=07:00`（北京时间 UTC+8）。它与 `OMNI_SCHEDULER` 完全独立——情报门户可以保持 `OMNI_SCHEDULER=off`（不启用通用采集任务调度器），只启用每天一次的官方源同步 + 简报生成。
- **时间窗口**：每天 `07:00` 生成「当日报」，统计窗口严格取半开区间 `[前一日 07:00, 当日 07:00)`（07:00:00 整点发布的条目计入下一期，相邻两天不重复不遗漏），同时兼顾窗口内新收录的条目并在排序上优先窗口内新发布内容。
- **生成策略**：自动查找有可用 API Key 的 omni 用户（或 `OMNI_INTEL_LLM_USER_ID` 指定用户、`OMNI_INTEL_LLM_TIER` 指定档位默认 `weak`、可用 `OMNI_INTEL_LLM_MODEL` 覆盖模型），调用 `providers.chat` 撰写中文综述（今日一句话 / 今日头条 / 模型与开源 / 产品与官方公告 / 趋势观察，严格使用素材真实链接）；无 Key 或模型报错时自动降级为内置汇总引擎，确保简报不断更。
- **双端展示**：
  - 公开门户 `/` 顶部「每日 AI 简报」卡片展示最新一期，支持安全 Markdown 渲染、展开/收起与最近 20 期历史下拉切换；已登录访客还可点击「立即生成简报」（自动同步官方源并生成）。
  - 同时作为 `status="done"` 的已完成任务写入 omni 主库任务列表并挂载 Markdown 产物（`put_asset`，状态 `已生成`），在 `/omni` 工作台任务列表可直接查看（可用 `OMNI_INTEL_MIRROR_OMNI_TASK=0` 关闭）。
- **重启防重与补跑**：`intel.db` 的 `intel_kv` 记录 `last_auto_digest_date`；若服务重启时今天已过计划时间且今天尚未自动执行，会自动补跑一次；手动/CLI/API 生成不修改该标记，不会挤掉当天 07:00 的正式定时运行。
- **接口与 CLI**：
  - 公开只读：`GET /api/intel/digest/latest`、`GET /api/intel/digests?limit=20&full=1`、`GET /api/intel/digests/<YYYY-MM-DD>`、`GET /api/intel/digest/status`（含下次运行时间、是否正在生成、最近生成结果）。
  - 会话 + CSRF：`POST /api/intel/digest/run`，body `{"sync": true, "use_llm": true, "wait": false, "date": ""}`（`wait: true` 同步执行）。
  - CLI：`python -m omni intel digest [--date YYYY-MM-DD] [--sync] [--rule] [--json]`。
- **窗口外补充**：当窗口内新发不足 8 条（周末/节假日空窗）时，自动补充窗口结束前 7 天内的精选回顾并单独列在「近期重点回顾」小节（标注真实发布日期），绝不把旧闻写成今日新发。
