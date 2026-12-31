# AI 情报库与公开门户设计（AI Pulse）

## 1 定位与入口隔离

- **公开门户 `AI Pulse`**：默认地址 `/`（别名 `/index.html`、`/intel`），免登录访问，面向访客展示全球 AI 公司最新动向、模型发布、官方公告、开源模型与研究进展。页面文件为 `omni/static/intel.html`（单文件内联 CSS/JS，无外部前端依赖，支持深色模式与移动端自适应）。
- **原 omni 工作台**：迁移至 `/omni`（兼容 `/omni/`、`/omni/index.html`），未登录访问跳转 `/login?next=/omni`，登录后直达原工作台。
- **登录跳转安全**：`login.html` 读取 `next` 参数（仅允许 `/` 开头且非 `//` 的同站路径，默认 `/omni`）；已登录访问 `/login` 同样按 `next` 跳转；`index.html` 中会话过期（401）跳 `/login?next=/omni`，主动登出回 `/`（公开门户）。
- 公开门户右上角仅保留一个低调的 `omni 工作台 →` 链接（指向 `/omni`）；访客默认看到的是 AI 资讯站而非 omni 后台。

## 2 独立数据库 `data/intel.db`

与主库 `omni.db` 解耦，避免门户读写与任务/画布库互相影响。路径默认 `<OMNI_DATA_DIR>/intel.db`，可用环境变量 `OMNI_INTEL_DB` 指定独立位置；开启 WAL、`busy_timeout=30s`、批量单事务 upsert 与写锁重试。

表结构（模块 `omni/intel.py`，`ensure_schema()` 幂等建表）：

| 表 | 说明 |
| --- | --- |
| `intel_companies` | 预置 20 个 AI 公司/兜底分类（slug、中英文名称、徽标缩写、主题色、别名与域名映射、排序、启用状态） |
| `intel_items` | 情报主表：标题、摘要、正文、规范 URL、公司与分类、发布时间 `published_ts`、来源名/源 ID/源类型、`is_official`、`is_featured`、`tags`、`views`、`fingerprint` 唯一索引及检索索引 |
| `intel_sources` | 采集源配置：类型（`rss` / `sitemap` / `markdown` / `hf_models` / `html`）、URL、默认公司与分类、JSON 配置、启用开关、上次同步状态/时间/错误 |
| `intel_sync_logs` | 每次拉取的源、成功/失败、新增/更新/去重条数、错误信息与起止时间 |

### 数据去重与规范化

1. URL 规范化：去 `utm_*` 等追踪参数、规范化协议与域名大小写；Mintlify 文档链接去掉末尾 `.md` 得到可读网页地址。
2. 主去重键 `fingerprint`：优先规范 URL 哈希，无 URL 时使用 `公司 + 小写标题 + 发布日期`。
3. 命中已存在记录时不重复插入，仅在新记录摘要/正文更完整、补全封面图或被标记焦点时做补全更新；同步重复抓取不会刷出重复卡片。
4. 自动归类与公司识别：URL 域名特征优先，其次是标题/摘要中的公司名与中英文别名；分类支持 8 个类目（模型发布 `model`、官方公告 `announcement`、产品动态 `product`、开源生态 `open_source`、研究进展 `research`、商业与融资 `business`、安全与政策 `policy`、综合动态 `other`）。

### 内置解析器（纯标准库，支持 gzip 与真实浏览器 UA）

- `rss`：RSS 2.0 与 Atom，优先无命名空间 `<description>`，避免 Media RSS 的 `media:description`（图片 alt）抢占正文摘要；自动去 `<script>`/标签、提取 `content:encoded`、分类标签与封面图。带瞬时 429/5xx/网络超时指数退避重试。
- `sitemap`：解析 sitemap XML，支持 `url_filter` / `url_regex` / `exclude` 过滤与 `lastmod` 排序，并发抓取详情页的 `og:title`、`og:description`、`article:published_time`、`og:image` 与 `<article>/<main>` 段落正文；支持 `date_slug_regex` 从 URL 提取精确日期（如 DeepSeek `/news/newsYYMMDD/`）。
- `markdown`：针对 Mintlify 文档站的 `.md` 原文端点（无需浏览器渲染）：
  - `subheading`：粗体月份/日期行 + `### 标题`（月之暗面 Kimi 变更日志）；
  - `bold_title`：`**YYYY-MM-DD**` 日期行 + 下一行标题 + 项目列表，自动剔除纯徽章链接行作摘要但保留其目标 URL（智谱 BigModel 发布记录）；
  - `date_heading`：`## YYYY 年 M 月 D 日` 下 `[card] [标题](链接)` 卡片或 bullet 列表（MiniMax 发布记录）；
  - `table`：Markdown 表格 + `## YYYYMM` 分节（火山方舟模型/产品发布公告），支持 `row_filter` 提供方过滤、从模型 ID 尾缀 `YYMMDD` 解析精确日期、`row_filter` 防止友商模型混入。
- `hf_models`：Hugging Face 官方 Models API JSON，按官方组织（如 `mistralai`、`Qwen`、`deepseek-ai`、`moonshotai`、`zai-org`）拉取最新模型权重，生成开源生态条目。
- `html`：通用 HTML 列表链接解析（默认配置用于腾讯混元官方社区快讯页），自动提取卡片内 `<h3>` 标题、正文摘要与文本内日期。

## 3 预置源与初始种子数据

- `config/intel_sources.json` 内置 21 个真实可运行的官方源（OpenAI RSS、Anthropic sitemap+详情页、DeepSeek 新闻 sitemap、Kimi/智谱/MiniMax/火山方舟 Markdown 源、DeepMind/Google AI RSS、Meta Newsroom RSS、Qwen 官方博客 RSS、Hugging Face / NVIDIA / Stability 博客 RSS、腾讯混元官方社区 HTML，以及 Mistral/Qwen/DeepSeek/Moonshot/智谱官方 Hugging Face 模型源）。
- `config/intel_seed.json` 随仓库附带 **278 条真实近期条目**（覆盖 17 家 AI 公司，含官方 RSS、官方文档、官方模型卡以及少量已核实的媒体报道，媒体报道的 `is_official` 标为 false 并在前端显示「媒体/转载」徽标），全部 URL 与日期真实可溯，非占位假数据。
- 首次启动（`intel.db` 尚未有数据时）自动导入默认公司与采集源，并在 `OMNI_INTEL_AUTO_SEED` 未显式设为 `0` 时导入种子数据（单飞锁内完成，避免并发首访读到半成品空库）。
- **生产定时任务约束**：本项目默认不在生产服务器开启后台定时调度（`.env` 中 `OMNI_SCHEDULER=off`）。数据更新通过**手动同步按钮**、CLI `omni intel sync`、Web 同步接口，或外部采集节点/集群推送完成，不会自行在服务器留下真实定时任务。

## 4 API 一览

### 公开只读接口（无需登录）

- `GET /api/intel/overview`：统计卡片、有数据的公司列表与计数、分类计数、热门标签、焦点条目、最新公告。
- `GET /api/intel/companies`：公司字典与分类字典。
- `GET /api/intel/items`：查询参数 `company`（支持逗号分隔多个）、`category`、`q`、`tag`、`days`、`official=1`、`sort`（`latest` / `discovered` / `views`）、`page`、`page_size`（最大 100）。
- `GET /api/intel/items/<id>`：详情（摘要、正文、标签、相关推荐，自增浏览数）。

### 认证写入/管理接口

方式一：**Bearer 令牌**（用于集群节点、扩展、外部脚本），令牌需具备 `feed:ingest` scope：

```bash
# 单条、数组或 {"records":[...]} 均可
curl -X POST https://<host>/api/intel/ingest \
  -H "Authorization: Bearer omni_xxx" \
  -H "Content-Type: application/json" \
  -d '{"title":"某公司发布新模型","summary":"摘要","url":"https://example.com/news/1","company":"openai","category":"model","published_at":"2026-12-30T12:00:00+08:00"}'
```

方式二：**登录 Cookie 会话 + `X-Requested-With: omni` 请求头**（CSRF 校验）：

- `POST /api/intel/ingest`：会话推送记录入库。
- `POST /api/intel/sync`：body `{}` 触发后台异步同步全部启用源；body `{"source_ids":["src_..."],"wait":true}` 同步拉取指定源并返回详细结果。
- `GET /api/intel/sync-status`、`GET /api/intel/sources`：查询同步状态、源列表与最近日志（需登录）。
- `POST /api/intel/sources`：新增/更新数据源（按 `id` upsert）；`{"action":"delete","id":"src_..."}` 删除源配置。
- `POST /api/intel/items/update`：更新 `title`/`summary`/`category`/`is_featured`/`is_official`/`tags`。
- `POST /api/intel/items/delete`：按 `id` 删除条目。

## 5 与采集脚手架、分发总线（omni.feed.v1）打通

1. **推送直连**：任意 omni 节点、浏览器扩展或采集脚本抓取到记录后，直接 POST 到 `/api/intel/ingest`（Bearer `feed:ingest` 令牌）。记录缺 `company` 时系统按域名与关键词自动匹配公司。
2. **分发总线自动镜像**：`feed.ingest_envelope` 写入数据集 `ai.news` 或 `ai.announcements`（可用环境变量 `OMNI_INTEL_DATASETS` 覆盖，逗号分隔）时，会把通过校验的记录自动镜像写入 `intel.db`（报告中返回 `intel_mirror` 统计），镜像失败不影响主分发流程。
3. **手动同步 CLI**：
   ```bash
   omni intel stats            # 查看库统计与各公司条数
   omni intel sync             # 手动拉取全部启用源
   omni intel sync --source src_kimi_changelog
   omni intel ingest records.json --company openai
   omni intel list --company deepseek --limit 10
   ```

## 每日简报（每日 07:00 定时采集 + 生成）

1. **数据表**（位于 `intel.db`）：
   - `intel_digests`：以 `digest_date`（`YYYY-MM-DD`）为主键，存标题、时间窗口（ISO 与 epoch）、Markdown 正文、`generator`（`rule` 或 `llm:<model>`）、`status`（`ok`/`rule`/`fallback`）、`error`、`stats`（窗口内新发布条数、样本数、覆盖公司数、分类分布）、`item_ids`、`triggered_by`、`omni_task_id`、创建与更新时间。
   - `intel_kv`：记录 `last_auto_digest_date` 实现定时去重与停机补跑。
2. **定时线程**：`web.serve()` 启动时调用 `intel.start_daily_scheduler()`（仅当 `OMNI_INTEL_DAILY_ENABLED=1`）。守护线程每 20 秒检查一次：当前北京时间已过 `OMNI_INTEL_DAILY_TIME`（默认 `07:00`）且 `last_auto_digest_date != today` 时，原子占位后执行「同步所有启用的官方源（容忍个别源失败）→ 生成当日报」。
3. **LLM 与兜底**：`_build_llm_digest` 遍历候选用户调用 `cfg.load_registry(user_id=uid)` + `cfg.provider_key_available` 找到首个有 Key 的 tier（默认 `weak`），调用 `providers.chat(..., enable_thinking=False, temperature=0.3)`；失败或缺 Key 走 `build_rule_digest`（速览统计 + 今日头条精选 + 官方公告 + 模型与开源 + 公司产品动态，全部带真实链接）。
4. **omni 工作台同步**：`_sync_digest_to_omni` 通过 `store.create_task` / `store.put_asset(state="已生成")` / `store.finish_task(status="done", artifact_asset=...)` 写入一条已完成的简报任务，复用同日 `omni_task_id`，不会在工作台留下 `running` 僵尸任务。
5. **空窗补充**：`collect_digest_items` 主查询严格按 `published_ts` 半开区间 `[start_ts, end_ts)` 取窗口内新发；若不足 8 条，额外拉取近 7 天 Top 40 条并标记 `_in_window=False`，规则引擎与 LLM prompt 均分开处理，正文单列「近期重点回顾」小节。定时单次逻辑封装在 `tick_daily_scheduler()`，可独立单测。
