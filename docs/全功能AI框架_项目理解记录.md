# 全功能 AI 框架项目 理解与选型记录 说明书

| 文件类别 | 项目理解记录 |
| --- | --- |
| 适用范围 | 立项讨论、架构设计、开源选型评估 |
| 编制日期 | 2026-12-17（2026-12-24 修订） |

## 1 项目定位

（一）目标形态

抽象框架。输入端为素材资料与用户需求；中间为 AI 能力层（本地 LLM 与厂商云 API、数据库、可调用组件、MCP、非 AI 数据类 API、Skills）；输出端为用户成品。

（二）能力边界（按三轮需求补充收敛）

1. 模型侧：LLM、图像生成、视频生成、语音合成与识别，本地模型与厂商云 API 均可切换。
2. 代理侧：swarm 多智能体协同、computer use、联网搜索与抓取、代码执行沙箱。
3. 集成侧：MCP 工具、Skills、普通 REST API、数据库读写。
4. 交付侧：成品文件（文档、PDF、音视频、网页），长任务可恢复。
5. 进化侧：框架可按要求升级自身，对象含提示词、技能、编排与源码。

（三）设计原则（经讨论定稿）

1. 框架不绑定单一模型供应商；更换模型以配置为准，调用代码不变。
2. 能力以统一接口接入；工具接入以 MCP 为标准，技能以 SKILL.md 目录规范为标准。
3. 视频与图像生成属异步提交型任务，须有任务表、轮询与断点恢复。
4. 自我升级须限定可改范围，经隔离与评测后晋升，不满足条件即回滚。
5. 质量为唯一优化目标；不设多租户、权限审计、内容审核等治理功能，单用户本地运行。
6. 约束仅置于入口、出口与旁路；编排过程不设规则，固化模板允许脱轨。
7. 判停权归模型：由导演角色综合需求、当前稿、评审意见、历史轮次与 token 用量输出 stop、continue 或 ask_user；分数阈值判停取消。
8. 预算不截断：用量达到预警线（默认 0.8）或导演请求确认时，任务暂停并保存断点，由用户选择继续（预算翻倍）或停止（交付当前最优稿）。

## 2 系统分层

（一）分层、职责与开源映射

| 层次 | 职责 | 开源映射 |
| --- | --- | --- |
| 输入层 | 素材解析、清洗、分块、入库；需求接收与结构化 | Docling、RAGFlow、Crawl4AI |
| 编排层 | 任务规划、多智能体拓扑、状态机、人工介入、检查点 | Microsoft Agent Framework、Agno、LangGraph、Google ADK、OpenAI Agents SDK、DeerFlow 2.0 |
| 能力层 | 模型网关、媒体生成执行、工具与技能、搜索、电脑操控 | LiteLLM、Vercel AI SDK、LLM Gateway、ComfyUI、MCP 与 FastMCP、SearXNG、Cua、Browser Use |
| 数据层 | 元数据、任务状态、向量、对象存储 | Postgres 与 pgvector、MinIO |
| 输出层 | 模板渲染、格式转换、音视频混流 | Pandoc、Typst、Playwright、LibreOffice headless、FFmpeg |
| 长任务层 | 持久化执行、断点恢复、审批挂起 | DBOS、Temporal、Inngest、Trigger.dev、Hatchet |

（二）三条控制线

1. 模型控制线：模型密钥与限流集中在网关，编排内核只认统一端点。
2. 工具控制线：内部函数、REST API、第三方 MCP server 统一注册为工具，以白名单开关控制可调用范围。
3. 升级控制线：候选版本经隔离与评测后晋升，评估器、回归集与内核记账代码列入禁改清单。

（三）关键判断

1. 开源侧没有单个项目覆盖全链路；能覆盖多段的是 DeerFlow 2.0 与 Agno（含 AgentOS）。
2. LLM 接入存在事实标准（LiteLLM、Vercel AI SDK）；视频生成接入没有统一标准，须自定 provider 接口与异步协议。
3. 多模态生成执行层以 ComfyUI 为事实标准：本地模型与商用 API 节点统一在同一节点图内，可被程序调用。
4. 自我升级类项目在 2026 年集中出现，按被改对象分三档：L1 配置级、L2 编排级、L3 源码级。风险随档位递增。
5. 素材库为系统唯一共享状态：用户与智能体同通道写入，成品回写为素材，以版本链与状态位维持可检索性。
6. 开源侧没有单品覆盖「共维护多模态素材库、路由编排、评估回炉、自我升级」的组合，宜以自建资产层加现成组件组合。

## 3 开源选型结论

（一）整平台候选

| 项目 | 规模 | 许可证 | 适配点 | 约束 |
| --- | --- | --- | --- | --- |
| Dify | 约 163k 星 | Apache 2.0 加附加条款 | 知识库、可视化工作流、工具与 MCP、多模型、API 发布五段覆盖 | 多租户对外运营须书面授权；前台 LOGO 不得修改；中间层受插件框架约束 |
| Langflow | 约 157k 星 | MIT | 画布加 Python 自定义组件；flow 可发布为 API 或 MCP server | 权限、审计、多租户须自补；2026 年披露多次 RCE 与未认证漏洞 |
| Coze Studio | 约 22k 星 | Apache 2.0 | 工作流、插件、知识库、多端发布 | 开源版功能少于商业版，仓库更新节奏一般 |
| BISHENG 毕昇 | 约 13k 星 | Apache 2.0 | 企业级工作流、RAG、评测、可观测、权限 | 默认组件多，资源门槛高 |
| MaxKB | 约 23k 星 | GPL-3.0 | 单容器部署，RAG、工作流、MCP 工具 | GPL 传染性，对外分发前须评估 |
| FastGPT | 约 30k 星 | Apache 2.0 加附加条款 | 知识库问答与轻量工作流，中文生态 | 多租户 SaaS 须书面授权 |
| RAGFlow | 约 96k 星 | Apache 2.0 | 复杂 PDF、扫描件、表格深度解析 | 属素材层，不作编排层 |
| n8n | 20 万星以上 | Sustainable Use License | 非 AI 数据 API 接入，1600 以上集成节点，AI 节点编排 | 非 OSI 开源；对外提供服务须购买授权；2026 年披露严重 CVE |

Flowise 于 2026 年停止维护并归档，不进入候选名单。

（二）逐能力位主力

| 能力位 | 主力 | 备选与要点 |
| --- | --- | --- |
| 统一模型网关 | LiteLLM（MIT，100 家以上厂商） | 图像生成与编辑、TTS、ASR、embedding、rerank 覆盖完整，视频生成支持较新且覆盖有限；2026 版兼任 MCP Gateway 与 A2A 转发 |
| 统一模型网关（备选） | LLM Gateway（AGPL-3.0） | 提供 /v1/images 与 /v1/videos，已接 Veo、Seedream 等；项目规模小 |
| 统一模型网关（TS） | Vercel AI SDK（Apache 2.0） | text、image、speech、transcribe、video 收进一套 provider 接口 |
| 媒体生成执行 | ComfyUI（GPL-3.0） | 本地模型加 API Nodes 调闭源模型；社区节点 6 万以上；可经 /prompt 调用；已有 Comfy MCP |
| 多智能体编排 | Microsoft Agent Framework（MIT） | 顺序、并发、handoff、群聊、magentic 五种拓扑；检查点与回退调试；覆盖 Python、.NET、Go |
| 多智能体编排（备选） | Agno（Apache 2.0）；Google ADK（Apache 2.0）；LangGraph（MIT）；OpenAI Agents SDK（MIT）；CrewAI（MIT） | Agno 自 v2.5.2 起由 MPL 改为 Apache 2.0，teams 四种模式，AgentOS 运行时；ADK 以 A2A 与 MCP 为一等公民；LangGraph 的 langgraph-supervisor 已于 2026-09 归档，官方改推 subagents-as-tools；OpenAI Swarm 已停更 |
| computer use | Cua（MIT，约 36k 星，沙箱桌面与驱动，CLI 与 MCP） | Browser Use（MIT，约 124k 星，限浏览器）；Stagehand（MIT）；Chrome DevTools MCP（BSD-3）；Windows-MCP（MIT）；Agent-S（Apache 2.0）；Midscene.js（MIT）；UI-TARS-desktop 仓库已归档，模型仍开源；另一路径是直接调用厂商 hosted computer use |
| 搜索与抓取 | SearXNG（AGPL-3.0）加 Crawl4AI（Apache 2.0） | Firecrawl（AGPL-3.0）；Perplexica（MIT）；Tavily、Exa、Brave 有官方 MCP server，接入成本最低 |
| 工具与技能 | MCP（FastMCP 4.x）加 Agent Skills（SKILL.md） | FastMCP 4.2 可经 MCP 发布 skills；DeerFlow 与 Agno 内置自有 skill 体系 |
| 长任务 | DBOS（状态落 Postgres）或 Temporal | 视频生成属提交与轮询型，须有断点恢复 |

（三）推荐路线 A：自建抽象层

组合：Agno 或 Microsoft Agent Framework 作编排内核；LiteLLM 管文本、图像、语音网关；ComfyUI 或自建 provider 适配器管图像与视频；Cua 管电脑操控；SearXNG 与 Crawl4AI 管搜索抓取；MCP 统一工具；SKILL.md 做技能；DBOS 管长任务；Postgres 与 pgvector、MinIO 管数据与对象。工作量为数千行，换取中间层完全可控与许可证风险最小。

（四）推荐路线 B：现成骨架改造

DeerFlow 2.0：2026-02 重写，MIT，星数 35k 涨至 77k。内置单主智能体加 11 层中间件加动态子智能体、沙箱、长期记忆、可插拔 skills（自带深度研究、数据分析、图表、音视频创作等十余个）、Tavily 与 Brave 与 DuckDuckGo 搜索、Jina 抓取、MCP、飞书与 Slack 与 Telegram 入口、OpenAI 兼容模型、Docker 部署，基于 LangGraph。缺口：定位为成品 harness，迭代快，接口稳定性须自测；媒体生成与电脑操控靠 skill 调外部能力。剩余工作为把混元图像、Seedance 类 API 包成 skill 或 MCP tool，把 Cua 接成电脑操控 skill。

## 4 自我升级设计

（一）三档作用对象与候选项目

| 档位 | 修改对象 | 代表项目 | 机制与许可 |
| --- | --- | --- | --- |
| L1 配置级 | prompt、skill、工具描述、记忆 | PenguinHarness（2026-08，Prism-Shadow/penguin-harness） | Optimizer 与 Evaluator 闭环：评测、看轨迹定位失分、改提示词与 Skill 与配置、严格更高分才接受；CONTRACT.md 限定不碰内核 |
| L1 配置级 | 同上 | Prime Agent（Prime Intellect，2026-08，MIT，约 17.8k 星） | Continual Harness 把 prompt、记忆、skill、可复用子智能体变为 agent 可增删改的状态对象；/refine 读自身轨迹做最小改动 |
| L1 配置级 | 同上 | EvoAgentX（MIT，约 3.4k 星，最近提交 2026-10） | 自然语言目标生成 workflow，用 TextGrad、MIPRO、AFlow、EvoPrompt 进化提示词与工具组合与拓扑；带 HITL |
| L1 配置级 | 同上 | GEPA、DSPy（MIT） | 提示词进化器，可作 L1 的优化算法件 |
| L2 编排级 | 拓扑、工作流、工具集 | auto-harness（NeoSigma）、kayba-ai/autoharness | 输入 Agent 文件与 Benchmark，coding agent 读失败案例改 system prompt 与 tools，自维护 eval 回归；autoharness 管候选、迭代与 champion，可接 Codex CLI 与 Claude Code 作提案器 |
| L2 编排级 | 同上 | google-research/harness2；AFlow（MIT）；GEAR（2026-10，rsi-gear/gear） | GEAR 改提示词、工具、技能、工作流、上下文管理，权重不动，GEPA 为基座 |
| L3 源码级 | 框架自身代码 | OpenEvolve（Apache 2.0，约 8k 星，v0.4.1 2026-11） | AlphaEvolve 开源实现：LLM 变异程序加 MAP-Elites 与岛屿种群，给定评分函数即可进化代码 |
| L3 源码级 | 同上 | Darwin Gödel Machine（Apache 2.0）；SICA（MIT）；ADAS（Apache 2.0） | 研究实现，改 agent 代码、工具、工作流、提示词，不作生产组件 |

单一用途项目：DeerFlow 2.0 roadmap 含分层记忆与自演化轮次；Hermes Agent（MIT）四层记忆加经验技能；Letta（Apache 2.0）记忆与提示词自编辑；Evolver（EvoMap，GPL-3.0，核心模块已混淆）。

（二）门禁回路（六个约束）

1. 限定范围：评估器实现、回归集与 rubric、内核的用量记账与解析列入禁改清单。
2. 隔离：git worktree 或分支加容器沙箱，每个候选独立版本号与快照。
3. 评测：固定 benchmark 加回归集；被测 agent 不可见 rubric；严格更优才晋升，持平或下降回滚。
4. 留档：diff、轨迹、分数入库，可审计、可重放。
5. 单写者：同一时刻仅允许一个候选晋升，champion 只由门禁写入。
6. 人工审批：L3 源码级晋升须人工批准；L1、L2 按分数自动晋升。

（三）组件选型

PenguinHarness 的契约加 Optimizer 与 Evaluator 闭环对应 L1 与 L2；Prime Agent 的 Continual Harness 对应状态层设计（prompt、skill、subagent 的可变状态与版本管理）；auto-harness、kayba-ai/autoharness 对应评测流程；EvoAgentX 与 GEAR 对应编排搜索与进化算法；OpenEvolve 对应 L3 候选生成，仅对白名单模块开放。

（四）与策略固化的关系

自我升级的 L1 与 L2 按第 8 节策略生命周期执行：候选由轨迹归纳产生，经固定回归集回放，严格更优才晋升。模板固化与提示词微调共用同一套版本号与回退指针。

## 5 风险与约束

（一）许可证

Dify 附加条款（多租户授权、LOGO 不得修改）；n8n 非 OSI；ComfyUI GPL-3.0；MaxKB GPL-3.0；LLM Gateway AGPL-3.0；SearXNG、Firecrawl AGPL-3.0；Evolver GPL-3.0 且核心混淆；EvoAgentX 在第三方榜单显示 NOASSERTION，以仓库 LICENSE 为准；Open WebUI License，50 用户以上不得移除品牌；Immich AGPL-3.0；Remotion 对自动化剪辑产品按渲染计费，个人与三人以下团队免费。

（二）维护状态

Flowise 已归档；AutoGen 进入维护模式，后继为 Microsoft Agent Framework；UI-TARS-desktop 仓库已归档；OpenAI Swarm 停更；langgraph-supervisor 2026-09 归档；RouteLLM 于 2024-08 后停更，仅作研究基线；Helicone 于 2026-03 被收购，2026-07 进入维护模式。

（三）安全

Langflow 2026 年披露多次 RCE 与未认证漏洞；n8n 2026 年披露严重 CVE；React 类未认证接口在公网部署前须加固；自我升级存在刷分风险，被测 agent 不可见 rubric。

治理裁剪后的残余风险：运行形态为单用户本地，无权限隔离、内容审核与执行沙箱，对外提供服务前须补齐；素材库为唯一状态，剪辑命令误操作可致源素材丢失，须保留输出不覆盖源路径校验与独立备份；密钥以明文存于项目根 apikey.txt，仅限本机使用，不得提交至公开仓库。

（四）成熟度

DeerFlow 2.0、PenguinHarness、Prime Agent、GEAR 均于 2026 年发布，接口变化快；Darwin Gödel Machine、SICA、ADAS 为研究代码；AWM 为研究代码（ICML 2025）；Letta Context Repositories、Mem0 v3 均于 2026 年发布，接口变动快。

## 6 素材库：共维护与回写

（一）定位

素材库为系统唯一共享状态。用户与智能体均为写者，成品回写为素材，素材库随使用持续增长。框架由此从流水线变为带状态与记录的循环系统。

（二）资产模型

单一 asset 对象覆盖全部形态，字段为：id、类型、内容 hash、父版本、来源、生成参数（模型、提示词、参数、任务 id）、状态位、依赖链。文本、图像、视频、音频、数据仅解析器与索引方式不同，不分库存储。

（三）写入规则

1. 所有写入经统一通道，携带 actor、父版本、模型、提示词、参数与任务 id。
2. 只增不覆写，冲突以新版本解决；相同内容 hash 去重。
3. 状态位分五档：原始、已解析、已生成、已校验、已弃用。检索默认召回已校验素材，草稿须显式指定。

（四）视频摄取

抽帧、转写、场景切分构成独立摄取管线；检索先按标题与转写，帧级索引后置；摄取失败保留原始文件与状态位。索引与存储量级高于文本一个数量级，须单独估算。

（五）可行性判断

可行，难点四处，按代价排序：共写一致性（误删、重复、覆盖用户编辑）；视频摄取管线；视频生成的异步与按次计费（任务表、结果缓存、失败重试不得重复计费）；污染与血缘（生成物依赖链须可回溯，弃用素材不得进入后续任务）。

（六）可参考件

Letta Context Repositories（2026-02，git 式记忆文件系统，自动版本与合并）；Mem0 v3（2026-04，single-pass，只增不覆写，带来源）；Immich（AGPL-3.0，v3.2.2，自托管媒体库，缩略图、人脸与语义搜索）；Open WebUI（知识库、MCP、子智能体、定时任务、图像生成、Notes 与 Channels，Open WebUI License）；AWM（Agent Workflow Memory，ICML 2025，成功轨迹蒸馏为自然语言工作流再注入提示词）。

## 7 多模型路由与评估回炉

（一）五个决策

| 决策 | 判定者 | 判据 | 硬约束 |
| --- | --- | --- | --- |
| D1 自办或派发 swarm | 编排器在 auto 下设调度者模型判定，用户可强制 single 或 swarm | 需求复杂度、多视角必要性、剩余预算、历史同类任务与按模式统计的评分和 token 消耗 | 剩余预算低于 policy.swarm.min_budget_tokens 时不调用调度者直接 single；角色数 2 至 4（policy.swarm），按剩余预算除以 tokens_per_role 截断，可承担角色数低于下限则退回 single；每角色可指定 strong、mid、weak 档位，非法档位回退 worker 默认档；swarm 首轮实际调用为调度 1 次、角色并行 N 次、汇总 1 次；评审附系统生成的执行记录，候选文本自述不计为执行证据 |
| D2 模型档位 | 路由器，不由 agent 自选 | 任务类型、难度分、剩余轮次 | 弱模型仅接可验证任务（抽取、打标、转写、格式转换）；升档记录理由 |
| D3 角色指派 | 编排器按角色池 | 规划、撰写、修订、评估、导演分工，各自独立会话 | 评审与生成不得复用同一上下文；评审盲评；同模型不同角色允许 |
| D4 评估与续轮 | 评估器出分；导演角色输出续停决定 | 独立评分、需求对齐、预算余额、历史轮次 | 评估器只出分，不决定续停；导演只决定续停与修改重点；预算临近由程序暂停询问用户；导演输出连续两次解析失败即停 |
| D5 剪辑 | 确定性工具执行，模型只出剪辑计划 | 时长、画幅、字幕、响度、素材边界 | 不覆盖源文件；计划可预演；输出另存为新资产 |

（二）模型与工具件

路由：LiteLLM（MIT，企业目录单独许可，约 5.5 万星，自带 simple-shuffle、cost-based、latency-based 等策略）；RouteLLM（Apache 2.0，仅作研究基线）；Arch-Router-1.5B（按 Domain 与 Action 路由，底座固定）；Plano（约 6.9k 星，活跃）。

剪辑：ffmpeg-skill（MIT，2026-09-03 创建，v4.37.0 2026-11-30，42 个工具，默认暴露 12 个，先探测后操作、优先无损、拒绝覆盖源文件、生成审片页）；editly（MIT，声明式 JSON 剪辑）；Remotion（自动化剪辑产品按渲染计费）。

（三）风险四条

1. 循环失控：判停交模型后，模型可能高估改进空间而多开轮次；以预算预警暂停询问用户、导演输出解析失败两次即停作为兜底。
2. 自评偏差：评审与生成共用上下文或同一提示角色则偏松；评审须另起会话、独立角色、盲评、rubric 前置固定。同模型不同角色合法，强制异构模型的要求取消。
3. 成本倍增：视频按次计费，轮次线性放大成本；以任务级 token 预算、预警线暂停询问与用量记账应对。
4. 判定开销与漂移：每轮增加一次导演调用；判据依赖模型判断，供应商模型换版本会使历史判断失效，须固定回归集定期复测。

## 8 编排器与策略生命周期

（一）三层分离

| 层 | 内容 | 变更权限 |
| --- | --- | --- |
| 编排内核 | 用量记账（token 累计、预警线比较）、导演输出解析、策略与角色格式校验、任务指纹 | 代码级改动，须通过测试 |
| 策略库 | 角色池（planner、writer、reviser、director 的提示词、档位、温度）、评估器池与权重、质量档映射、预算默认值与预警比例、合格线 pass | 改动生成新版本，回归集通过后生效 |
| 能力注册表 | 模型端点与档位映射、MCP 与工具、skills、剪辑器、生成 API | 增删登记，不改编排逻辑 |

（二）内核的边界

内核只承担执行事实与解析，不做业务判断。判停、修改重点与是否询问用户由导演角色的提示词约定；角色派发、消息拼装与循环由编排器执行；轮次、候选数、评估器数、权重、预算与角色提示词均为配置数据。归属测试：交给被约束对象后会失去兜底的事实，留在程序里；判断与策略归提示词与配置。据此布局：

| 项 | 归属 |
| --- | --- |
| token 用量记账与累计 | 内核（程序记账，模型不心算） |
| 预算预警比较（已用达到上限乘预警比例） | 内核（一次数值比较） |
| 导演输出解析（JSON 与 verdict 枚举） | 内核（解析失败按约定兜底） |
| 配置格式校验与任务指纹 | 内核（启动前一次） |
| 判停、修改重点、向用户提问 | 导演角色（提示词约定） |
| 角色派发、消息拼装、轮次循环 | 编排器 |
| 独立评分与盲评 | 评估器（独立会话，只出分） |
| 暂停、断点保存与恢复 | 编排器与存储 |
| 账本、评估、素材 | 旁路写入（只增不覆写） |
| 策略、角色、档位、评估器配置 | 配置数据 |

（三）固化门禁

1. 候选资格：同一任务指纹连续 5 次同路径成功（评分过线或经人批）。
2. 验证：回归集 30 至 50 条，含失败反例；模板回放质量分不低于自由编排，成本或时延至少一项改善。
3. 上线：生成新版本号，带紧急停用开关与回退指针。
4. 探索流量：5% 至 10% 流量固定走自由编排。
5. 模板只给起点；执行中可脱轨，脱轨轨迹记为候选新模板。

（四）退化触发

线上指标漂移（成功率、评分、人工介入率、重试率、单位成本任一越阈）、外部事件（模型版本更新、API 下线、新模态接入）、定时回归复跑掉分。触发后模板降为观察状态，流量回到自由编排，并生成待微调任务。微调粒度三档：换提示词与参数、改模板节点与连线、换档位表条目。

（五）约束位置

约束置于出口、旁路与恢复点：入口仅登记任务指纹，不拦不改写；中间无规则；出口为独立评分与导演判停；旁路为账本、评估、监控的异步写入，不阻塞、不参与决策；恢复点为预算预警或导演请求确认时的暂停与用户答复。质量档为对外的唯一旋钮：

| 档位 | 候选数 | 评估器数 | 并行多路 |
| --- | --- | --- | --- |
| 快速 | 1 | 1 | 否 |
| 标准 | 3 | 2 | 否 |
| 极致 | 5 | 3 | 是 |

轮次不设预设上限，由导演模型逐轮判断。预算默认 40000 tokens，预警比例 0.8；达到预警线或导演输出 ask_user 时任务转入 waiting，用户选择继续后预算翻倍续跑，选择停止则交付当前最优稿。

## 9 治理裁剪与质量机制

（一）已砍项

多租户隔离、RBAC、密钥托管、内容审核、合规日志、工具分级授权、代码执行沙箱。运行形态为单用户本地；密钥由配置中的 api_key_file（项目根 apikey.txt）读取，未设置时回退环境变量 api_key_env。治理项在对外服务时须补回，返工成本高于预留。

（二）保留项（属质量机制）

1. 质量实验记录（原决策账本）：任务、模型、提示词版本、轮次、评分、成本、耗时；为固化判定、退化检测与回归集真值的唯一来源。
2. 独立评估器加固定 rubric 加盲评：评审另起会话、独立角色、只出分；评估器按维度分工，当前 3 维（需求对齐 0.5、内容质量 0.3、结构与可读 0.2），分歧样本转人工。同模型不同角色允许，强制异构模型的要求取消。
3. 回归集与版本回退。
4. 输出不覆盖源素材。
5. 判停由导演角色按提示词约定输出；导演输出解析失败连续两次兜底停止；预算临近暂停询问用户，不作截断。

（三）加码项

多候选择优：同任务生成 3 至 5 个候选，按加权评分选优。退出条件由导演角色综合评分、评审意见、历史轮次与用量判断。

（四）已接受风险

剪辑命令误操作可致源素材丢失，以路径校验加独立备份应对；无权限隔离，运行边界为单用户本机；模型判停可能多做或少做轮次，以预算预警暂停与用户确认兜底；单轮 token 用量事先不可精确预估，预算值可被单轮超出，暂停发生在轮末。

## 10 人格机制（persona）

（一）定位

模型无状态，每次调用从零开始。“切换人格”在实现上由三件事组成：加载角色配置、切换档位、更换评审侧重。同类任务自动沿用做法的效果由命中检索实现，与模型记忆无关。人格为带版本与状态位的数据对象，由决策账本与评估记录蒸馏产生。

（二）对象字段

| 字段 | 作用 |
| --- | --- |
| id、name、version | 标识、显示名；每次修订版本加 1 |
| scope | 匹配域：意图族、模态、输出形态、复杂度桶 |
| exemplars | 2 至 5 条代表性需求文本，供相似度匹配 |
| prompt | 角色定位、口吻、结构惯例，拼入 system 提示 |
| stage_tiers | 覆盖 plan、draft、refine、director 各阶段的档位 |
| evaluator_extra | 追加评审维度与权重，不能删除全局维度 |
| evidence | 来源 task_id、样本数、均分、平均轮次 |
| status、stats | 状态位（草稿、试用、生效、归档）；命中次数、回退率、均分 |

（三）与当前实现的接口点

1. 命名：角色池（roles.json）与人格（personas）分开存放，角色池保留工序分工，人格承载领域经验。
2. 匹配标签：当前任务指纹只按需求文本计算，不能区分意图。人格匹配另取意图族与输出形态两个标签，最小实现为一次轻量分类调用加关键词重叠，不引入向量依赖。
3. 命中挂点：orchestrator.run 入口的 route 决策由固定 explore 改为先匹配 persona；命中记录 persona_id 与 version，未命中记录探索标签。
4. 评审维度：评估器池支持全局维度加人格追加维度，权重归一化与全局维度不可删由内核校验。
5. 存储：新增 personas 表（版本化，旧版保留）与事件表（命中、脱轨、新建、退回）。

（四）生命周期

1. 命中：用户手动指定优先；未指定时按 scope 标签加 exemplars 相似度匹配，第一名过阈值且领先第二名一个间隔才命中。命中只提供定位、偏好与评审侧重，流程路径由编排器决定；执行中判定不适用时允许偏离，账本记录原因。
2. 未命中：走自由编排，登记 scope 标签。
3. 自动新建：同一 scope 累计 3 至 5 条成功轨迹且均分达标，由决策账本与评估记录蒸馏出草稿；草稿经回归集回放不低于自由编排才转试用，第一版须经用户确认。
4. 修订：改 prompt、补维度、调档位，版本加 1；回归掉分回退上一版。

（五）风险五条

1. 人格过细：按单条需求新建人格会积累大量单样本对象，检索失效。按意图族建立，同 scope 允许合并与归档。
2. 错误命中：相似需求装载不匹配的人格，全流程判断偏离用户意图。以第一名阈值加领先间隔限制，并允许偏离后继续自由编排。
3. 与编排自由冲突：人格把每次做法写死会形成新的限制。人格只提供定位、偏好、评审侧重三项。
4. 评审标准漂移：人格自带评审维度易形成只与自己比较。全局维度为底，人格只追加；盲评与独立会话保留。
5. 记忆误判：人格不含历史对话。多轮调试中有价值的差异（提示词版本、评审意见、参数变化）存于评估记录与决策账本，蒸馏时取自这两表。

（六）对“更全能”的界定

人格机制收益三条：重复领域越做越稳；用户可手动选择、查看、修改人格来源；任务按类型自动进入合适角色。全能程度由能力注册表决定，未接入的模态、工具、数据源不会因角色库增加而自动可用。目标口径定为“经验可积累的一站式平台”。

## 11 借 DeepSeek Harness 的设施

（一）项目事实

DeepSeek Harness（dsh）为 DeepSeek 于 2026-08-13 开源的 MIT 项目，TypeScript 编写，v0.1 开发者预览，基于 Cordis 插件内核；定位为编码类 Agent 运行时，内置 Code mode、Minimal、Standard、Creator 四种预设；提供 append-only 会话日志与轨迹视图，支持 resume、fork、search、replay。其判断“模型可替换，harness 为工程本体”与本项目分层同向。dsh 不提供素材库、评估器、回归门禁与人格蒸馏，这些层由本项目自建。

（二）可借三项

| dsh 机制 | 对应物 | 借用动作 |
| --- | --- | --- |
| preset 与模式：一个模式为一组插件、提示词、循环参数的组合 | 人格、质量档 | 人格改为 preset 声明文件（模板、工具白名单、档位、评审维度）；Creator 模式（运行时检查并组合新预设）作为组合新人物的交互参照 |
| append-only 会话日志：模型所见全部内容入日志，含 system、推理、工具调用与结果、上下文注入 | 决策账本与评估表 | 账本升级为全量输入事件流：每次调用存 messages 快照，按来源标注 system、skill、工具、评审反馈；人格修订可定位到具体注入段 |
| resume、fork、replay 操作同一事件流 | 回归集与晋升门禁 | 历史任务 fork 后换人格重放，以同一事件流比较评分；枚举历史任务生成初始回归集 |

PTC 模式（模型写代码把多轮工具调用合成一次执行）适合自由编排中的多步链路，视频任务的提交、轮询、评估、剪辑计划可合为一次执行。

（三）不照搬的一点

dsh 将循环、调度、存储全部做成可替换插件。本项目把可替换范围放在内核之外：策略、角色、工具、技能、模型端点、界面、人格均为配置或插件；内核保留的 token 记账、导演输出解析、预算预警比较与配置校验不参与替换。理由：模型自估 token 偏低，判停输出须有解析兜底，成本记录与解析须由程序承担。

（四）三条路线

| 路线 | 内容 | 代价与风险 |
| --- | --- | --- |
| A 借概念，不换栈 | Python 侧 persona 做成 preset JSON；账本升级为全量输入事件流（只增）；加 replay 子命令，用新人格重放历史任务比较评分 | 一至两百行，无新依赖；人格蒸馏与回归门禁取得数据基础 |
| B dsh 作能力执行后端 | 编码、文件批处理、电脑操控类子任务交 dsh 运行（npx @deepseek-ai/dsh，本机 Node 22 已具备）；内核只管派发、评估、晋升 | 双栈维护；v0.1 会破坏兼容；插件数量上万存在供应链风险；Docker 沙箱本机未装，属已裁治理项 |
| C 迁到 dsh 插件生态 | 编排器重写为 Cordis 插件 | 现有 Python 内核作废；省下工具执行层，收益不足 |

建议路线 A 先做，路线 B 留作后续接入选项。

## 12 当前实现（v0；编排流程已由第 14 节 v0.1 oct 循环取代）

（一）代码与配置

| 路径 | 内容 |
| --- | --- |
| omni/kernel.py | Budget 用量记账、parse_decision 导演输出解析、parse_dispatch 调度输出解析、validate_policy 格式校验、fingerprint |
| omni/store.py | SQLite 素材库（内容寻址 blob、五档状态位、父版本链、只增不覆写）、任务表（档位、派发设置、预算、用量、待确认问题、断点）、决策账本、评估记录、task_history 派发历史查询（同指纹任务与按模式统计） |
| omni/config.py | 加载 models.json、policy.json、roles.json；密钥读取 |
| omni/providers.py | OpenAI 兼容端点调用（DashScope 兼容模式），超时与重试 |
| omni/evaluator.py | 独立评审：盲评、按维度加权、只出分；接收系统生成的执行记录 |
| omni/orchestrator.py | 编排器：派发决策（single 或 swarm，结合预算与历史，按预算截断角色数并分配角色档位）、规划、候选生成、swarm 角色并行调用与汇总、评估、导演判停、修订循环、预算暂停与 resume 续跑、旁路写入 |
| omni/cli.py、omni/web.py、omni/static/index.html | 命令 run（--dispatch auto\|single\|swarm）、resume、tasks、show、assets、serve；本地 Web 页面与 API |
| config/roles.json、config/policy.json、config/models.json | 角色池（planner、writer、reviser、director、dispatcher、worker、aggregator）、评估器与质量档与预算与 swarm 参数（角色数上下限、派发门槛、单角色 token 估算）、模型与档位映射 |
| apikey.txt | 密钥与允许调用的模型名（qwen4-35b-a3b），由 models.json 的 api_key_file 引用 |
| tests/test_kernel.py | 29 项单元测试 |

（二）任务流程

需求入库（原始）→ 派发决策：任务设置 single 时直接单路；swarm 时强制多角色；auto 时先看剩余预算，低于 min_budget_tokens 则跳过调度调用直接 single，否则把预算视图、历史同类任务与按模式统计交给调度者模型，输出 mode、角色清单与各角色档位（解析失败按 single 兜底）；编排器按剩余预算与 tokens_per_role 截断角色数，可承担数低于 min_roles 时退回 single，账本记录预算、历史摘要与截断前的角色数 → 单路走规划后生成候选；swarm 走 2 至 4 个角色并行调用（各自产出以 kind=role 入库，父节点为需求，按角色指定档位调用），由汇总者合并为候选 → 独立评审逐维出分（评审输入附系统生成的执行记录：模式、角色清单、实际调用）→ 导演依据需求、当前最优稿、评审意见、历史轮次与用量输出 stop、continue 或 ask_user → continue 走修订并进入下一轮（swarm 的后续轮次走修订，不重复派发角色）→ 预算预警或 ask_user 转 waiting 并保存断点 → 用户回复 continue（预算翻倍）或 stop → 成品状态位按 pass 线（7.0）定为已校验或已生成。账本与评估记录经旁路线程写入，写入失败不阻塞成品。

（三）模型接入

当前账号密钥仅允许 qwen4-35b-a3b，strong、mid、weak 三档均指向该模型；角色差异由 roles.json 的提示词与温度表达。该模型为推理模型，思考 token 计入 completion_tokens；评估器调用 max_tokens 设为 600，避免 JSON 被截断。实测 quick 档一轮 2149 tokens，评分 9.00，导演输出 stop。

（四）验证状态

单元测试 29 项通过，覆盖派发解析、单路与 swarm 调用次数、角色素材父子链、强制 swarm 覆盖单路决定、调度解析失败兜底、执行记录进入评审输入、调度输入含预算与历史、预算不足跳过调度、按预算截断角色数、角色档位传递与非法档位回退。真实调用：

1. 强制 swarm（任务 t_f88f55094c，quick）：调度 3 角色（机制分析、数据支撑、表达精炼），角色并行产出后汇总，3 轮回炉，评分 8.00 → 8.00 → 9.00，12437/40000 tokens，耗时 66 s，成品 3 句、无角色分工等元内容。
2. auto（任务 t_ea15ecaeee，quick）：调度者判定 single（220 tokens），规划后单次撰写，1 轮，评分 9.00，2657/40000 tokens。
3. auto 带历史（任务 t_f55e16cc71，quick）：调度输入含预算 40000 与同类需求 5 条历史（swarm 3 角色 12437 tokens 评分 9.00，single 2657 tokens 评分 9.00），调度者判 single（理由“三句话简答，单点任务，历史派发无提分”），2 轮回炉，评分 9.00，5990/40000 tokens。
4. 强制 single（Web 任务 t_9938250bae）：跳过调度调用，2 轮回炉，4495 tokens。
5. Web：首页含派发选择控件，/api/run 接收 dispatch 并校验非法值返回 400；任务详情可读到派发决策的预算与历史摘要。等待确认任务经 resume 恢复为 done 已由单元测试与 Web 冒烟覆盖。Web 服务启动命令为 python -m omni serve --port 8765。

## 13 未决问题

1. 框架名称。
2. 素材库资产模型字段定稿（生成参数、依赖链、状态位的具体字段）。
3. 是否预留对外服务接口（当前为单用户本地运行）。
4. 人格（persona）对象是否按第 10 节方案接入，以及提示词与评审维度由谁确认。
5. 是否按第 11 节路线 A 实现全量调用快照与 replay 子命令。
6. 质量评分维度维持当前 3 维，或按任务类型另设 rubric 与权重。
7. 多模态接入顺序：图像生成、视频生成、语音、联网搜索、MCP 与 skills。
8. 自我升级是否开放 L3 源码级，以及晋升审批方式。
9. swarm 角色由调度者每次动态生成，是否沉淀为可复用角色池（与第 10 节人格对象合并管理）。

## 14 v0.1 oct 自主循环实现（2026-12-20）

（一）定位

orchestrator（oct）与用户权限对等，取代第 12 节的固定流水线：每步调用 oct 一次，输出一个动作 JSON，orchestrator 执行动作并把结果（素材、评分、动作履历、用户回复、预算）写回状态后进入下一步；步数上限 40（policy.oct.max_steps）。dispatcher、planner、writer、reviser、director、aggregator 等固定角色删除，roles.json 保留 oct、subagent、compressor 三个角色模板。

（二）动作集

| 动作 | 行为 | 落库 |
| --- | --- | --- |
| answer | 直接作答并交付 | 素材 kind=answer |
| propose_plan | 提交计划与用户对齐，任务转 waiting，可多轮 | 素材 kind=plan，不计入可交付素材 |
| spawn_swarm | 并行派 1 至 4 个子 agent，可带 assets 引用已有素材（总量上限 14000 字，超额度时有摘要的素材改用摘要），每个子任务可指定 max_tokens，缺省不限；输出超过 4000 字的自动压缩为摘要，原文保留 | 素材 kind=subagent，父节点为需求素材；账本逐项记 name、task、tokens、model、tier、max_tokens、compressed；压缩另记 dtype=compress |
| evaluate | 对指定素材按档位 1 至 3 个维度盲评，证据含系统执行记录、用户回复与最近动作 | evals 表与 scores 状态 |
| ask_user | 暂停等用户回复 | 任务转 waiting 并保存断点 |
| deliver | 有效 asset_id 优先于 text；asset_id 与 text 均空则交付当前最佳；按 pass 线 7.0 定已校验或已生成 | 升格成品并结项 |

（三）门禁与恢复

1. 每步顶部检查已用 tokens ≥ 上限 × 0.8 或剩余为 0 则暂停并提示用户；spawn_swarm 与 evaluate 执行前复检；spawn_swarm 在剩余低于 swarm.min_budget_tokens（12000）或接近上限时拒绝执行。
2. 不对 agent 设固定 token 上限：roles.json 不记 max_tokens，kernel 校验时拒绝该字段；子 agent 上限由 oct 在 spawn_swarm.tasks[].max_tokens 逐任务指定，缺省不传、由端点默认；call 内不按预算剩余夹取，超支在下一次循环顶部检查并暂停。子 agent 输出超过 4000 字时自动调用 compressor 压缩为摘要，摘要供 oct 展示与超额度引用，原文完整保留并可交付；动作解析连续两次失败时，有可交付素材则兜底交付，否则任务 failed。
3. resume 接受任意非空文本：stop、停止、放弃、算了、结束触发停止并交付当前最佳；其余文本写入 user_replies 供下一轮 oct 读取；因预算暂停时预算翻倍。
4. providers.chat 增加 enable_thinking 参数。oct 保留思考，subagent、compressor 与评审关闭思考；评审输出仅一个评分 JSON，max_tokens 800。关闭思考后相同提示的 completion_tokens 由 78（含 reasoning_tokens 71）降至 6。

（四）配置

config/policy.json v4：dials 仅配 evaluators 1 / 2 / 3；oct.max_steps 40；swarm.max_agents 4、min_budget_tokens 12000；budget 与 pass 不变。config/roles.json v4：oct（strong，enable_thinking true）、subagent（mid，enable_thinking false）、compressor（weak，enable_thinking false），三者均不设 max_tokens。

（五）验证状态

单元测试 42 项通过。真实调用：一句话任务 1 步完成（705 至 890 tokens）；复杂任务 t_3c17f5f9ff 经 1 轮计划对齐与自由文本补充后派 3 个子 agent 并行产出，评审 6 次得 4.88、3.125、3.50，再派修订子 agent 并交付，全程 6 步、100751/160000 tokens、两次预算确认与翻倍；评审驱动迭代任务 t_9c7f6b7e71 经 3 次派子 agent、2 次评审（7.00/5.00 与 8.00）后交付，11609/20000 tokens；Web 自由文本回复框与 resume 接口冒烟通过。
2026-12-20 取消固定上限变更：真实调用 t_e81b7e995a（长文，4 子任务自定 max_tokens 2600/2800/2800/2800，5 项产出全部触发自动压缩，4 步 80793/120000 tokens，期间暴露并修复 deliver 的 text 优先缺陷）与 t_f1c079d4f9（子任务 max_tokens 9000，17135 字产出自动压缩，3 步 29555/60000 tokens，9.00 分，素材全文交付并标已校验）。

## 15 沉淀机制：低分教训库与端到端回归集（2026-12-21）

（一）低分教训库

1. 存储：store.py 新增 lessons 表（key、dimension、dial、reason、score、hits、task_id、created_at、last_at）。同维度同理由（去除空白与标点后哈希）合并为一行，hits 累加，score、dial、task_id、last_at 更新为最近一次。
2. 写入：orchestrator 在 evaluate 获得评审结果时，对 score < pass 且理由有效的评审调用 record_lesson。无效理由指空、长度小于 4，或以「评估调用失败」「输出无法解析」「（非 JSON 输出」开头。
3. 读取：_oct_messages 每次构造 oct 提示时读取最近 6 条教训（同档位优先，按 last_at 与 hits 排序），附在约束段之后，单条理由截断至 80 字，格式为「[维度 分数 分，同类 N 次] 理由」；教训库为空时不加该段。
4. 回填：python -m omni lessons --backfill 从 evals 表 score < pass 的历史记录回填，教训库非空时跳过，重复执行不重复计数。当前库回填 8 条，查看命令 python -m omni lessons。

（二）端到端回归集

1. 用例：tests/e2e_cases.json 分 offline 与 live 两组。offline 10 条覆盖四份报告机制：直接作答（O1）、计划对齐、自由文本回复、三子任务评审低分修订复评（O2）、教训跨任务带入（O3）、强制 swarm 三角色择优（O4）、预算暂停翻倍（O5）、超长产出压缩（O6）、deliver 素材优先（O7）、ask_user 恢复（O8）、多轮对齐（O9）、空输出子 agent（O10）。live 4 条覆盖真实 API 冒烟，其中 L4 为 opt_in，须显式指定用例 id 才运行。
2. 执行：python tests/e2e_runner.py 跑离线回归（临时库、脚本化模型输出、不联网，约 5 秒）；python tests/e2e_runner.py --live [用例 id] 调真实 API；指定用例时自动带上 depends_on 依赖。
3. 断言：rounds、暂停序列、成品字数、状态位、评分、子 agent 与评审与压缩次数、预算终值、教训库命中、oct 提示包含项。
4. 验证状态：单元测试 48 项通过；离线回归 10/10 通过；真实 API 冒烟 L1、L2、L3 通过（L1 1 步 255 字 1376 tokens；L2 4 步 247 字 9.00 分 9609 tokens，另一次 6 步 24974 tokens；L3 1 步 887 字 1707 tokens）。

（三）后续

1. 教训库当前取全局最近 6 条，未按需求相似度过滤，通用性不足的理由可能进入提示；后续可按维度配额或指纹相似度筛选。
2. persona / exemplar 转正机制（第 10 节）与高分成品引用尚未实现。

## 16 权限放开、pattern 行为模式与超时自动推进（2026-12-21）

（一）oct 权限定位

1. oct 与用户按近乎对等关系运行：派发与否、派发数量、步数、是否调用评审、是否提问均由 oct 自主判断，不再设置固定上限。
2. 删除的限制：policy.swarm（max_agents、min_budget_tokens）整段移除；policy.oct.max_steps 移除；orchestrator 内 spawn_swarm 与 evaluate 的预算前置门禁移除；parse_action 对 tasks（原 16 条）、子任务 assets（原 4 条）、evaluate assets（原 8 条）的截断移除；ThreadPoolExecutor 并发度随任务数放开。
3. 唯一硬约束仍为预算：每步顶部比较已用与 warn_ratio，触线暂停询问；用户回复继续后预算翻倍，并置 budget_grace 放行下一步，避免单步超支后立即再次暂停。单次 spawn_swarm 的调用计入本轮，超支在下一循环顶部体现。（已由第 18 节改为倾向建议：不再强制暂停）
4. 用户建议不构成硬约束：dispatch 保留 auto / single / swarm 三值作为倾向传入 oct 提示；新增 agents 建议人数（CLI --agents、Web 输入框、POST /api/run 字段），仅在 oct 提示中写作「建议约 N 个，可增减」，非法值（非正整数）拒绝。

（二）pattern（行为模式）

1. 定义：§10 的人格对象更名为 pattern，是半固化的行为模式。用户可直接指定，oct 也可从可用列表中自行选用，选用后立即进入后续上下文，后续可改选或停用。
2. 存储：store.py 新增 patterns 表（id、name 唯一、summary、body、source、version、hits、created_at、updated_at）。save_pattern 同名再存为修订，版本加 1，保留 created_at 与 hits；get_pattern 支持 id 或名称（NOCASE）；list_patterns 按更新时间倒序；bump_pattern_hit 累加命中。
3. 用户指定：orchestrator.run 增加 pattern 参数，未知名称抛 ConfigError 且不建任务；命中后 st.pattern 记 id、name、version，tasks.pattern 记名称，route 账本记名称。CLI 为 run --pattern，Web 为表单行为模式选择与 POST /api/run 字段（无效返回 400）。管理命令为 pattern add（同名即修订，支持 --body、--file）、pattern list、pattern show。
4. oct 选用：新增 use_pattern 动作（参数 pattern 取 id 或名称）。未指定 pattern 时 oct 提示列出「可用 pattern」（id、名称、版本、摘要）；命中后写入 st.pattern 并记 use_pattern 账本，未命中记 skipped 且不中断任务；tasks.pattern 只记录用户指定项。
5. 注入格式：当前 pattern 以「当前 pattern（行为模式：名称 vN，id）」附正文；未指定时附可用列表；oct 系统提示与需求冲突时以需求与用户指示为先，并说明 pattern 的定位。

（三）超时自动推进

1. 配置：policy.oct.idle_timeout_seconds 默认 600，可为 0 关闭；内核校验要求数值且不小于 0。
2. 存储：tasks 新增 waiting_since（epoch 秒，暂停时写入，claim_waiting 与 finish_task 清空）与 pause_kind（plan / ask_user / budget）两列；waiting_due 按超时与 pause_kind 过滤，预算类暂停不自动推进。
3. 执行：orchestrator.auto_resume 原子抢占等待任务后，把系统说明（已等秒数、要求自查并优化计划与素材后直接执行勿重复原提问、附此前提问或计划）以 auto 标记写入 user_replies，不翻倍预算；oct 提示中该条带「系统自动推进」标记；账本记 dtype=auto_resume、choice=idle、detail 含秒数与此前提问；sweep_idle 扫描并逐个推进，单任务失败打印后继续；start_idle_watcher 后台线程每 5 秒扫描。
4. 入口：Web serve 启动时自动起扫描线程；CLI 新增 auto（默认循环，--once 单次，--interval 与 --timeout 覆盖间隔与超时）。

（四）入口配套

1. CLI：run 增加 --pattern 与 --agents；show 显示建议人数与 pattern；新增 pattern 与 auto 两个子命令。
2. Web：GET /api/patterns 返回模式列表；POST /api/run 接收 pattern 与 agents 并同步校验；静态页表单新增建议人数输入与行为模式下拉（每 15 秒刷新）；过程视图新增「选用行为模式」「用户未回复 · 自动推进」事件，route 描述含建议人数与行为模式。
3. 兼容迁移：tasks 新列经 _TASK_EXTRA_COLUMNS 增量 ALTER；旧任务 waiting_since 为空时不参与自动扫描。

（五）验证状态

单元测试 56 项通过；离线回归 10/10 通过；真实 API L1 通过（1 步、186 字、1577 tokens）；带 pattern（数据优先）的真实 quick 任务 1 步、1719 tokens、成品 368 字带数字与来源；Web 与 CLI 冒烟通过。

## 17 能力注册表导入导出与自我进化（2026-12-22）

（一）能力注册表

1. 存储：store.py 新增 capabilities 表（id、kind、name、version、summary、spec、body、source、status、created_at、updated_at，UNIQUE(kind,name)）与 evolutions 表（id、kind、name、request、spec、body、summary、status、gate、target、tokens、model、created_at、decided_at）；overview 增加 skills、mcp_servers、components、evolutions、evolutions_pending 五项统计。
2. 模块：新增 omni/capabilities.py，统一管理 skill、mcp、component 三类能力。save_capability 同名同类型再存版本加 1，source 取 user、omni、import，status 取 active、draft、disabled；get 支持 id 或名称，匹配不区分大小写。
3. 技能：spec 含 description、license、allowed_tools、version、metadata，body 为 markdown 指令正文；description 缺失时可由 summary 补足，description 与正文均为必填。导出为 SKILL.md 目录规范格式（YAML 头加正文），导入支持文件或目录内 SKILL.md。
4. MCP：spec 规范为 stdio（command、args、env、cwd）或 http / sse（url、headers）两类；兼容 mcpServers 条目与单服务对象，type 与 transport 互认，streamable-http 归一为 http；stdio 须有 command，远程须有 http(s) url。导出为 mcpServers 标准结构，stdio 条目输出 command、args、env、cwd，远程条目输出 type、url、headers。
5. 组件：spec.type 取 http（url、method、headers、params）、command（command、args、env、cwd）、prompt（template），非法 type 与缺失必填字段拒绝。
6. 编排接入：orchestrator 构造 oct 提示时列出状态为 active 的技能、MCP、组件名称与摘要，供子任务引用与 evolve 判断缺口；未登记能力时不输出该段。

（二）导入导出

1. 总包格式：JSON 对象，字段 omni_bundle 固定为 1，含 exported_at、patterns、skills、mcp、components 五个列表；export_bundle 支持 kinds 与 names 过滤。
2. 单文件识别：import_text 自动识别总包、mcpServers 结构、单个能力对象、SKILL.md（name 与 description 头）、pattern markdown（pattern 头）与 pattern 或能力条目列表，无法识别则报错不落库。
3. 冲突策略：on_conflict 取 skip（默认，跳过同名项）、overwrite（覆盖，pattern 与能力版本加 1）、rename（追加 -2、-3 等后缀）；返回按类别统计的 imported、skipped、renamed、errors 与汇总 ok。
4. pattern：export_patterns 输出 name、summary、body、version、source；pattern markdown 以 pattern 头携带名称，summary 与 version 写入头部。单条导出默认 markdown，多条或无名称导出 JSON。
5. 命令行：新增 export、import 两个顶层命令；pattern 增加 export、import；skill、mcp、component 各含 list、show、add、remove、export、import 七个子命令。
6. Web：新增 GET /api/caps、GET /api/export、GET /api/evolutions、POST /api/caps、POST /api/caps/delete、POST /api/import；总览页行为模式与能力注册表两张卡片各增导入、导出按钮，导入由文件选择后调用 /api/import，导出由 /api/export 生成下载文件。
7. 边界：导出的 MCP env 与 headers 为明文，运行形态为单用户本地，与第 9 节一致；能力注册表当前登记配置与提示上下文，不启动 MCP 进程；组件执行由第 19 节运行时承担。

（三）自我进化

1. 模块：新增 omni/evolve.py。propose(kind, request, name) 面向 skill、mcp、component、kernel 四类生成候选，模型输出统一取 JSON，记录 spec、body、summary、status、gate、tokens、model 到 evolutions 表。
2. L1 门禁：技能、MCP、组件候选经结构校验与登记校验，通过即以 source=omni、status=active 写入能力注册表，evolution 状态记 promoted；校验失败记 rejected，错误写入 gate.errors。
3. L3 内核门禁：第一步由模型从白名单选择目标文件，第二步送入该文件全文生成精确替换片段 edits（old 须在文件内恰好出现一次）；白名单为 omni/orchestrator.py、omni/web.py、omni/cli.py，单文件上限 60000 字；omni/kernel.py、omni/evaluator.py、tests/、config/ 列入禁改，白名单之外的文件拒绝。
4. 隔离与回归：内核候选在临时副本（复制 omni、config、tests）内应用改动，先做语法编译检查，再运行 python tests/e2e_runner.py 离线回归；两项通过后状态记 pending，等待人工批准；任一项失败记 rejected。
5. 批准与回滚：approve 校验目标文件当前 sha256 与候选基线一致，备份原文件至 data/backups/<evo_id>/ 后写入工作区，状态记 applied；文件已变化则拒绝批准并提示重新生成；rollback 由备份恢复原文件，状态记 rolled_back；reject 记 rejected。
6. oct 接入：kernel.VALID_ACTIONS 增加 evolve，parse_action 校验 kind 属四类且 instruction 非空；orchestrator 在 evolve 分支调用 propose，经已记账的调用包装消耗预算，账本记 dtype=evolve 与候选 id、状态、门禁摘要；config/roles.json v6 在 oct 系统提示增加 evolve 动作说明与第 11 条规则。
7. 边界：L1 门禁为结构与登记校验，未做候选间对比评测；L3 回归集为离线 10 条，通过仅代表现有回归集不回退，不代表语义正确；内核候选须人工批准，批准前不触碰工作区文件。

（四）验证状态

单元测试 tests.test_caps 19 项通过，tests.test_kernel 59 项通过；离线回归 10/10 通过。真实调用：evolve gen skill 经真实模型生成 JSON_Config_Validator 并登记为 active（promoted）；evolve gen kernel 生成 overview-version 候选，临时副本离线回归通过后进入 pending，工作区文件未变更。命令行在临时数据目录完成 skill、mcp、pattern、bundle 导入导出与冲突策略验证；临时 Web 服务验证 /api/import、/api/caps、/api/export、/api/evolutions 与总览统计。

## 18 用户输入倾向化：档位、预算、行为模式（2026-12-22）

（一）定位

1. 用户输入的档位、预算、派发、建议人数、行为模式均为倾向建议，不构成硬约束；由 oct 按需求与质量自行权衡，任务字段与账本保留记录。
2. 需要确认、追加参考预算或暂停时由 oct 用 ask_user 发起；用户回复后参考预算翻倍，账本记 budget。

（二）实现

1. 预算：移除每步顶部的强制暂停。已用达到或超过 warn_ratio 时，在 oct 提示中追加「已接近或超过参考预算：继续、收尾或 ask_user 询问用户由你决定」；状态文案改为预算参考、倾向建议、不构成硬上限。等待任务中 pause_kind=budget 的旧断点仍不参与静默自动推进。
2. 档位：oct 提示写作「档位 X，仅建议 evaluate 约 N 个评审维度，可按需增减」。evaluate 动作新增可选 evaluators 字段，取正整数维度数或维度名数组；省略时沿用档位默认评估器子集。权重聚合按实际选中评估器计算，评估账本 detail 记录实际维度名。
3. 模式：pattern 注入注明仅为倾向建议，与需求或用户指示冲突时以后者为准；未指定倾向时仍由 oct 用 use_pattern 选用。
4. 前端：表单标签改为档位倾向、预算参考、模式倾向，档位按钮显示建议 N 维；总览、任务标签、路由事件与等待面板文案改为档位倾向、模式倾向、参考预算、默认参考预算、追加参考预算；进度条与账本继续展示实际用量。

（三）验证状态

单元测试 tests.test_kernel 59 项通过，覆盖参考预算超线继续执行、超出后由 oct 提问、用户回复参考预算翻倍、档位仅作默认建议且 evaluate 可覆盖维度数、旧预算暂停不参与自动推进。

## 19 组件调用运行时与 oct 工具调用（2026-12-22）

（一）定位与范围

1. 组件注册表由登记配置升级为可执行工具：skill 仍作为提示上下文，MCP 仍只登记配置，component 的 http、command、prompt 三类可由 oct 经 call 动作调用。
2. 覆盖场景包括搜索与数据查询（GET、POST JSON、response.path 提取）、图片音频视频同步生成与编辑（二进制响应、response.media_path 加 media_type 支持 URL、data URI、base64，response.filename 指定文件名）、异步生成（poll 轮询）。
3. 所有调用在服务端执行；文本结果与媒体落入素材库，oct 下一轮可见结果并引用素材 id。

（二）组件配置

1. http 组件新增字段 inputs、body、body_type、timeout、response、poll；params 与 query 互认；url 允许 {{参数}} 占位符，运行时校验为 http(s)；模板支持 {{参数}}、{{env.环境变量名}} 与轮询阶段的 {{response.id}}；请求头值拒绝换行符。
2. inputs：参数名、description、required、default、enum；未显式声明参数时，describe_inputs 从模板占位符推断并标注为非显式。
3. response：path 提取文本或 JSON 字段；media_path 指定媒体字段；media_type 取 image、audio、video、file；filename 支持模板；response.headers 用于媒体下载。媒体 URL 下载默认只在同主机时沿用组件请求头，跨主机不转发认证头，除非 response.headers 显式配置。
4. poll：url、method、status_path、done、failed、result_path、interval、max_wait、headers、params、body；启动响应须为 JSON，状态比较不区分大小写，超时或失败抛错。
5. 限制：响应体上限 50MB；文本结果截断至 16000 字；HTTP 错误摘要截断至 300 字；interval 取 0.01 至 60 秒，max_wait 取 0.1 至 1800 秒。

（三）调用运行时

1. 新增 omni/invoke.py：invoke_component、render、describe_inputs；返回结构含 ok、component、status、mime、text、duration_ms；媒体结果另含 asset_id 与 media（type、filename、mime、bytes）。
2. http：同步 JSON 或文本返回；二进制响应或配置 response.media_type 时落库为 image、audio、video 或 file 类型素材，source 为 ai，状态为已生成，meta 含 kind=media、filename、media_type、mime、bytes；base64 自动解码仅在去空白后的长度为 4 的倍数时尝试。
3. command：参数、env、cwd 模板化，shell=False，超时与非零退出码抛错。
4. prompt：按 inputs 与模板渲染，不访问网络。
5. 存储：store.asset_text 对非文本素材返回占位说明，新增 store.asset_bytes；素材原文件由 GET /api/assets/<id>/raw 返回，前端按 media 字段渲染图片、音频、视频或下载链接。

（四）oct 接入

1. kernel.VALID_ACTIONS 增加 call；parse_action 接受 name（或 component）与 args 对象；缺名或 args 非对象时拒绝。
2. orchestrator：状态中列出 active 组件的类型、摘要与参数签名；call 分支解析组件名或 id，仅允许 active 组件；文本结果登记为 tool 素材，媒体结果直接进入 artifacts；失败时把错误写入最近动作与账本，不终止任务；账本 dtype=call，detail 含 ok、component、asset、arg_keys、duration_ms，不记录参数值与密钥。
3. config/roles.json v7：oct 系统提示增加 call 动作说明与第 12 条规则；evolve 组件生成提示补充 inputs、body、response、poll 规范。
4. CLI 新增 call <name> --args JSON 或 @文件；Web 新增 POST /api/call 与 GET /api/assets/<id>/raw。

（五）边界

1. 已注册且 active 的组件在 oct 判定需要时直接调用，不设逐次人工确认；导入来路不明组件等同允许其读取所引用的环境变量并向其 url 发起请求，只应导入可信来源。
2. MCP 仍只登记配置，不启动进程，不能被 call 调用；技能仅作为提示上下文，不执行代码。
3. 媒体素材的评审仍以占位文本送入文本评估器，不提供视觉或听觉评审；异步轮询占用调用轮次，受单次 timeout 与 max_wait 限制。
4. 尚无桌面端与工作文件夹，媒体仅存于素材库 blob，经 Web 原始文件接口读取。

（六）验证状态

单元测试 tests.test_invoke 19 项、tests.test_caps 19 项、tests.test_kernel 59 项全部通过；离线回归 10/10 通过。真实模型 evolve gen component 生成「通用搜索」扩展组件并登记为 active（promoted）。CLI 与临时 Web 服务验证 prompt、command、http 调用、图片素材入库与原始字节读取、缺少环境变量报错。

## 20 工作目录：上传、建目录、下载（2026-12-23）

（一）定位

1. 纯网页阶段的文件交换方案：用户在页面把文件上传到项目内工作目录，按目录浏览、建目录、下载；桌面端尚未实现，访问范围限于工作目录根。
2. 默认根目录为项目内 data/workspace，随 OMNI_DATA_DIR 变化，可由 OMNI_WORKSPACE_DIR 覆盖。

（二）服务端

1. 新增 omni/workspace.py。路径只接受工作目录内相对路径，拒绝绝对路径、盘符、..、保留目录 .trash 与非法字符；解析后再次确认位于根目录内，阻止符号链接逃逸。
2. upload 与 upload_path 同名文件自动加序号（报告 (1).pdf），不覆盖已有文件；单文件上限 100MB；先写临时文件再用 os.replace 原子替换；文件名取 basename 并清洗。
3. list_dir 返回 root、path、parent、entries、truncated；条目含 name、path、type、size、mtime；目录优先排序，排除 .trash，条目上限 5000。
4. mkdir 拒绝已存在路径；delete 将文件或目录移入 .trash/<时间戳>_<名称> 保留；file_for_download 返回路径、文件名、MIME 与字节数。
5. config 新增 WORKSPACE_DIR。

（三）接口与入口

1. Web 新增 GET /api/workspace?path=、GET /api/workspace/download?path=（Content-Disposition attachment，文件名 UTF-8 编码）、POST /api/workspace/mkdir、POST /api/workspace/delete（JSON）、POST /api/workspace/upload?dir=&name=（原始字节流；空文件 400，超过上限 413）。上传请求在 JSON 解析前分流，流式写入 data 下临时文件后移入工作目录。
2. 总览页新增「工作目录」卡片：面包屑、目录与文件列表、文件大小、上传（多选）、新建目录、删除；文件行直链下载。
3. CLI 新增 python -m omni workspace list [path]、mkdir <path>、put <本地文件> [--dir] [--name]、get <path> [--out]、rm <path>。

（四）边界

1. 上传文件只能由用户经页面、CLI 或接口取用；oct 与子智能体尚无读写工作目录的动作，任务不能直接引用已上传文件。
2. 工作目录位于项目内，未做多用户隔离、登录鉴权、容量配额与 .trash 自动清理；Web 仍只监听本机回环。
3. 下载将整文件读入内存；浏览器上传为单文件单请求，单文件上限 100MB。
4. 桌面端、托盘常驻与任意本地目录访问仍未实现。

（五）验证状态

单元测试 tests.test_workspace 9 项、tests.test_caps 19 项、tests.test_invoke 19 项、tests.test_kernel 59 项通过；离线回归 10/10 通过。CLI 验证重名自动编号、list、get 字节一致、rm 移入 .trash、非法路径报错；临时 Web 服务验证 mkdir、上传、列表、下载响应头与字节一致、删除。

## 21 自我进化重做：全权自改、fork/merge 通道与 CLI 会话（2026-12-24）

（一）定位

1. 自我进化（SE）按用户定义重做：omni 对自身组件拥有修改权限，源码、前端页面、提示词与策略配置、pattern、技能、组件均可自改；通道为 fork（隔离副本）→ 门禁 → 合并回主干，失败丢弃副本，已生效改动可回滚。
2. 原内核通道的 3 文件白名单（omni/orchestrator.py、omni/web.py、omni/cli.py）与从未引用的 PROTECTED_PREFIXES 移除，改为整仓可改，受保护路径为 apikey.txt、.workbuddy、data、.git。
3. 仓库基线：D:/tunnel 执行 git init（main 分支），.gitignore 列出 data/、.workbuddy/、apikey.txt、__pycache__/、*.pyc；仓库本地配置 user.name=omni、user.email=omni@local、core.autocrlf=false、core.quotepath=false；基线提交 ecf3938。

（二）实现

1. omni/fsops.py：项目文件与命令工具层。resolve 仅接受项目根内相对路径，拒绝绝对路径、盘符、..、非法字符与越界符号链接；DENY_NAMES 保护 apikey.txt、.workbuddy、data、.git。提供 list_dir、tree、read_file（按行读取，默认 200 行，上限 60000 字，二进制拒绝）、grep（正则加 glob，最多 80 条）、write_file（上限 400000 字）、patch_file（old 须在文件内唯一出现）、mkdir、delete_path、run_command（argv 列表或命令字符串，cwd 限根内，超时上限 300 秒，输出截断 8000 字，非零退出不抛异常）。
2. omni/vcs.py：git 包装。ensure_repo 在无仓库时初始化并提交基线；worktree_add 建分支 omni/evo/<eid> 与 worktree 目录 data/evo/<eid>；staged_changes 输出暂存改动清单；commit_dir 提交 fork；merge 用 --no-ff 合并，主工作区不干净或冲突时中止并报错；remove_worktree 清理目录、分支并 prune；revert 用 git revert -m 1 --no-edit 生成撤回提交。
3. omni/evolve.py：
（1）EVOLVE_KINDS 改为 skill、mcp、component、pattern、kernel。
（2）kernel：fork 内自主编辑。系统提示约定每轮只输出 {"actions":[...]}，工具含 list、read、grep、write、patch、mkdir、delete、run、done；工具结果截断 6000 字回传，最多 18 轮。单写者约束：同一时刻仅允许一个 forked 候选，陈旧 fork 记录自动作废。门禁检查改动非空、未触碰受保护路径、Python 文件 compile、JSON 文件解析、config/roles.json 角色结构、HTML 文件含完整 html 标签与最小长度，运行 tests/e2e_runner.py 离线回归；通过后提交并 --no-ff 合并，删除 worktree 与分支，evolutions 状态记 applied，gate 记 changed、steps、commit、merge_commit；任一环节失败删除副本并记 rejected，错误写入 gate.errors。
（3）pattern：单次模型调用生成 {name, summary, body}，名称清洗去书名号、引号与尾部版本号（v1、第2版）；正文长度限 20 至 12000 字；同名已存在时默认改名 name-2、name-3，指令含修订、更新、修改、完善、优化、调整、补充等词才覆盖，覆盖前保存上一版正文到 gate.previous 供回滚；保存走 store.save_pattern(source=omni)，状态 applied。
（4）rollback：kernel 用 git revert -m 1 撤回合并提交并记 revert_commit；pattern 有 gate.previous 时恢复上一版正文，新建项用 store.delete_pattern 删除。
（5）approve 保留接口，新流程内核候选门禁通过即合并，approve 对 applied 状态返回错误；reject 支持丢弃 forked 候选并清理副本。
4. store.py 增 delete_pattern；kernel.py 的 evolve kind 白名单增 pattern，instruction 上限提到 2000 字；orchestrator 的 evolve 分支在 rejected 时把门禁错误写入最近动作；config/roles.json 升 v8，oct 提示的 evolve 说明改为五类与整仓 fork/merge 语义，规则 10、11 同步改写；web 端 CAP_KIND 增「模式」，EVO_STATUS 增 forked，applied 状态的 kernel 与 pattern 均显示回滚按钮。
5. omni/cli.py 增 agent 子命令：交互会话。可带需求参数或空参进入；等待状态就地打印问题并用 input 收回复，调用 orchestrator.resume 继续，直至交付；交付后回到需求输入，空行、exit、quit、:q、退出结束；非交互输入遇等待时打印 resume 命令并保留断点；参数同 run（--dial、--budget、--dispatch、--pattern、--agents）。

（三）验证

1. 单元测试 124 项通过（新增 tests/test_fsops.py 8 项、tests/test_agent.py 4 项；test_caps 由 19 项增至 25 项，内核用例按 fork/merge 重写）；离线回归 10/10 通过。
2. 真实调用：
（1）python -m omni evolve gen pattern「复盘型」：e_17a9472d56，applied，复盘型 v1，3237 字，source omni。
（2）python -m omni run 告知新建「快评型」：t_5b06dd9f02，2 步，6749/8000 tokens；oct 首步调 evolve kind=pattern，e_2f2f6edcc3 applied，快评型 v1，2151 字，source omni，账本记 evolve pattern:快评型。首轮生成名「快评型 v1」，加名称清洗后回滚旧项并重测通过。
（3）python -m omni evolve gen kernel 改 subagent 提示词：e_7d66b28143，changed=config/roles.json，门禁 compile 与回归通过，merge 05cd0416，主仓生效；rollback 生成 revert 23b8b421，提示词还原。
（4）python -m omni evolve gen kernel 改首页标题：e_1a1e36211f，changed=omni/static/index.html，merge f1f4420f；合并后新进程 HTTP 请求首页返回新标题；rollback fcf9726e，标题还原 OMNI。

（四）边界

1. 未接外部业务落地端，未建固定基准集，进化方向仍依赖任务评分与人工判断。
2. 生成模型单次回复 token 有限，大文件（如 99KB 的 index.html）整页写入须分段或用 patch。
3. 同一时刻仅支持一个 fork；主工作区有未提交改动时合并被拒绝。
4. 真实终端逐字交互未纳入自动化测试，交互逻辑由伪终端单元测试覆盖。

---

编制日期：2026-12-17（2026-12-24 修订）

## 22 账号登录与用户级 API Key（2026-12-27）

（一）账号与会话

1. `omni/auth.py`：users / sessions / api_keys 三表；密码 PBKDF2-HMAC-SHA256（随机盐，210000 轮）；会话 token 随机 32 字节，库里只存 SHA-256，Cookie 为 HttpOnly + SameSite=Lax + Path=/，经 HTTPS 反代（X-Forwarded-Proto: https）时加 Secure，有效期 7 天。
2. 登录页 `omni/static/login.html`；未登录访问 `/` 或 `/api/*` 分别 302 到 `/login`、401 JSON（带 `login: true`）。同 IP 连续 5 次登录失败锁 300 秒（429 + Retry-After）。
3. 管理员可在工作台「配置」页新增/删除用户、重置密码（重置后该用户全部会话失效）；用户可自行改密（保留当前会话）。CLI：`python -m omni user add|list|passwd|remove`。

（二）用户级 API Key

1. 每个用户按 provider 存多条 Key，落库前用 `data/.master_key`（首次随机生成，0600）做 HMAC-SHA256 计数器流加密并附 HMAC 校验；接口与页面只返回 `sk-xxx…abcd` 脱敏提示，不回显完整 Key。
2. 解析顺序：当前登录用户的 Key 优先（未设首选按最久未使用轮换，设为首选固定优先）→ 再回退 `api_key_file` / `api_key_env`（仅 CLI 本地使用）；`config/models.json` 不再要求服务器预置密钥，服务器上原有的 apikey 文件与环境变量已移除。
3. 多用户隔离：tasks / assets / memory 带 user_id，任务列表、详情、素材读取、resume/continue、overview 均按登录用户过滤，跨用户任务返回 404；工作目录、pattern、能力库为团队共享。资产去重条件加入 user_id，避免跨用户命中。

（三）Web 安全

1. 除登录接口外，所有写请求要求 `X-Requested-With: omni` 请求头（配合 SameSite=Lax Cookie 防 CSRF）；响应统一带 nosniff / X-Frame-Options: DENY / Referrer-Policy / Cache-Control: no-store。
2. 对外部署时由 nginx 终止 TLS 并转发到 127.0.0.1:8765；nginx 层的 basic auth 可移除，由应用登录接管。

（四）验证

新增 tests/test_auth.py（18 项）：密码哈希、用户 CRUD、会话生命周期、Key 加密落库/脱敏/轮换/首选/跨用户隔离、provider 按用户取 Key、无 Key 报错、登录跳转/限速、CSRF、任务与素材隔离、管理员用户管理、改密保留当前会话。

## 23 节点画布与模板库设计（2026-12-27）

经三轮苏格拉底式问答对齐，完整设计见 `docs/画布与模板库设计.md`（设计稿，尚未实现）。要点：

1. 画布是节点式、非线性的数据流图（DAG）：节点=一次能力调用或素材，连线=类型化数据依赖，不表示播放顺序。成片顺序由图中有序输入端口（如“成片合成”节点的槽位）决定，时间线视图只是该端口的渲染，不另存第二份文档。
2. 内核最小：只保留与领域无关的机制——图结构检查（无环、引用完整、必填参数已绑定）、拓扑执行（脏传播、内容哈希缓存、失败隔离、预算、按用户 Key 计费）、不可变版本快照与回滚。代码中不出现“短剧/成片/阶段”等视频词汇。
3. 约定数据化：工作流契约（可选）、规则档位（error 阻断 / warn 可强制继续并记录 / off）、端口类型词汇、模板（整片 / 镜头子图，官方 / 个人 / 团队）全部是数据，可改可删，`evolve` 可提案；团队共享模板需管理员发布并限制 `command` 类能力。
4. 协作与计费：人的编辑只标脏不自动调用；点“运行”只执行脏节点；未变化的节点命中缓存不调用 API；模板升级 pin 版本后可看 diff 手动应用。
5. 分期：P1 存储与校验、P2 执行器与接口、P3 画布界面与基础模板、P4 AI 共编与进化提案。
