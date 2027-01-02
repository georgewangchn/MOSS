# Changelog

本文件记录对用户可感知的变更。格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号唯一事实源为 `src/moss/__init__.py`（`__version__`）。

## [Unreleased]

### Fixed（M14 · 演示就绪——客户现场条件下五条路径缺陷，本机实测暴露）

- **超长文档静默归零**：60 条决策的纪要一次发送，模型输出撞 `max_tokens=4096` 被截断
  （`finish_reason=length`），JSON 解析失败后报「无治理对象」、退出 0。现在**自适应分块**：
  块被截断就对半再试直到放得下；某块仍失败则响亮报出、其余块保留。实测 60 条一条不少。
- **docx / pdf 上传当场崩**：CLI 直接 `open(encoding="utf-8")` 读二进制。改走既有的 `FileSource`
  （解析器），文本走编码回退 UTF-8 → GB18030（此前 `errors="replace"` 把 GBK 中文变乱码静默喂模型）。
- **SOCKS 代理环境裸 traceback**：`httpx.Client()` 对 `socks://` 抛 ImportError / ValueError。
  转成可读错误（指出 socksio / unset 代理），`moss ingest` 退出 1；同时删掉「Continuing with
  empty result → 无治理对象」这条静默路径。
- `moss doctor` 加**演示卫生**两项：检测到代理环境变量（可能剥离鉴权头）；`serve` 绑定 0.0.0.0
  且未设 `MOSS_API_TOKEN`（局域网任何人可读写）。
- 配套：`MoDou/docs/三Runtime_现场演示手册.md`（预检 / 十分钟叙事 / 接招表 / 问答卡 / 不夸大清单）。

### Fixed（M13 · 赋值即校验——万步回环模拟暴露的类型腐坏）

- **`Decision` 开 `validate_assignment`**：`update_decision(deadline="…")` 经 `setattr` 可把 str 塞进
  `datetime` 字段，pydantic 默认不校验赋值——类型腐坏在治理图里潜伏到持久化才在离因果很远的
  地方崩（`'str' object has no attribute 'isoformat'`），且事务回滚不恢复内存图（版本先 +1 再被刷回）。
  模型就是类型边界：现在合法日期**字符串被正确强制转换**，垃圾值就地拒绝。全套 217 passed——
  没有任何既有路径依赖宽松赋值。万步回环模拟修后 10000 步六不变量零违反。

### Added（M12 · LLM 对齐即合并建议——万场景模拟的决定性发现）

- **疑似重复 = 标题改写带 ∪ 抽取时 LLM 的 `candidate_matches` 对齐**。叙事重提实验（30 个小说 /
  电视剧 / 教科书原型 × 换说法）：同一批数据按标题分去重只命中 **8/26**，而抽取时给模型看既有决策
  列表，其 `candidate_matches` 对齐 **26/26、零错对齐**——包括标题分为 **0.00** 的对
  （「上月偏差纠正预防措施」vs「CAPA」）。标题不是稳定的键；引擎只把 LLM 对齐用于 issue→decision
  链接、决策去重仍看标题分（冻结层不动）。非冻结解法：`review.aligned_existing_ids` 把 LLM 自己的
  对齐变成确认环的合并建议（标题带看不见的重提也能指到正确目标），`update` 关系的重提不进批量采纳
  （`related` 只标记不排除，对齐到不存在的 id 忽略）。

### Changed（M11 · 标题规范为名词短语——从源头减少改写）

- **抽取提示词加 TITLE STYLE 规则**：决策标题 = 决策对象的规范名词短语，去掉引导动词
  （启动/推进/完成/开展/进行/组织/提交/将）与过程填充词（撰写/工作）；示例标题同步改为名词短语
  （「推进供应链改革」→「供应链改革」）。同一对象在多份报告里产出**同一标题**，重提时才能被引擎
  去重命中而不是新建重复。
- deepseek-flash 30 份语料实测（同模型同语料）：**title F1 0.66 → 0.84**，owner 0.38 → 0.57，
  deadline 0.66 → 0.84，owner_role 0.40 → 0.63（字段指标随标题对齐一并回升——此前被错对齐低估）；
  改写带文档 13 → 5、对数 14 → 5；决策匹配 43/66 → 57/66。domain 持平（与标题无关）。
  这是第 9 轮结构性根因的**源头解法**，与第 10 轮的人工合并互补：源头少改写，剩下的在人裁决处合并。

### Added（M10 · 合并而非重复——确认环的人工合并）

- **`moss review approve <pe> --merge "抽取标题=既有决策ID"`**（可多次；Web 同步 `merges`）：人认定
  「这条抽取的就是既有决策 X」——不新建，抽取带来的非空字段作为**更新**落到 X（既有标题为准），
  记一条进展，只对实际应用的字段记来源（`ref=merge:<pe>`）。承诺字段变了，M6 版本钩子自然推版本。
- 这是第 9 轮结构性根因（改写带 [0.4, 0.7) 的近似重复进不了引擎去重）的**非冻结解法**：合并阈值
  0.7 在冻结层不动，重复决策不再静默进图，而是在人裁决的入口被认定为「同一决策的更新」。
  收件箱决策卡与分派卡在疑似重复时显示「合并到既有决策」选择器。两道 fail-loud 在事务外：
  合并目标必须存在、标题必须真在本条抽取里。全程引擎公共 API，零冻结层改动。

### Added（M9 · 标题改写带可见）

- **改写带**：真实基线里 15 对「漏抽↔多抽」有 12 对是**同一决策换了说法**
  （`_title_match_score` ∈ [0.40, 0.70)），0 对 ≥0.70——同一个分数也是引擎的去重阈值，周报换个
  说法重提同一决策就会新建一条重复决策。合并阈值在冻结层不动；只让改写带在**人裁决的地方**可见：
  `moss eval` 报告逐文档标注改写带对（区分「真漏抽」与「换了说法」）；待确认详情对 `decisions[]`
  也标「疑似重复」（此前只对 `assignments[]`），收件箱决策卡显示；`batch_candidates` 排除 ≥0.5
  的近似重复——批量自动采纳是无人把关的路径，语料里真正不同的决策两两 0 对 ≥0.50，零误报。

### Fixed（M8 续 · 抽取崩溃可分辨）

- **崩溃与「文档没决策」可分辨**：抽取器两条终端路径（`Extractor.extract` / `AgentExtractor.ingest`）
  此前崩溃后返回空结果，`moss ingest` 对空结果走「无治理对象」分支、退出 0——用户看到的一样。
  `ParsedResult` 加 `extract_error`，崩溃时带原因；`moss ingest`（文本）见到它红字提示并**退出 1**，
  邮件 daemon 路径只记录不退出（一封坏邮件不该停掉守护进程）。
- **边界归一做成全函数**：`List[dict]` 字段被给成标量时包成单元素列表，非 dict 项包成描述——
  校验失败成为真正例外，一个坏元素不再丢整份文档。
- `moss eval` 记录抽取崩溃：抽取器带 `extract_error` 返回时逐文档记 `_error`——M8 那个缺陷
  本该在 eval 里以显式错误浮出来，而不是记成零命中。

### Fixed（M7 · 真实板 dry-run 暴露）

- **决策的验收结论跟着导入顺序走**：一个决策绑着 design + N 条 item 时，MoDou 的信封全落在同一
  条决策上，`latest_verdict` 取「最新一封」——哪个 subject 最后导入是任意的。design 级评估是聚合，
  应代表决策：Update 内容带 `kind=`，`latest_verdict` 优先最新 design 级信封，无则退回任意最新。
  修复前同一决策 `feedback-status` 说 DEVIATION 而 `moss show` 显示 INCONCLUSIVE。
  锁 T-10（design 级代表决策）/ T-11（最新 design 复验胜出 + 无 design 级时退回）。

### Fixed（M8 · 真实 LLM 暴露的静默丢决策）

- **抽取静默丢决策**：LLM 常把 `governance_gaps` 写成字符串列表（`["未明确目标"]`），而
  `ParsedResult` 要求 `List[dict]` → 校验失败 → `Extractor` 捕获后**静默返回空结果**，整份
  文档的决策全部丢失、用户看不到任何错误。`ParsedResult` 加边界归一：字符串项包成
  `{"description": s}`、`null` → `[]`——LLM 的 JSON 是不可信输入，边界负责归一而非拒绝
  （parse, don't validate）。预存缺陷：第 2 轮改动前的提示词下同一文本 3/3 复现。
  deepseek-flash 30 份语料实测：静默失败 **8 → 0**，决策匹配 **31/50 → 34/50**，
  title F1 **0.63 → 0.66**（召回 +6，精度 −2）。
- **评估基线入库**：`docs/eval/2027-01-01-deepseek-flash.md`——首份真实 LLM 的字段级 P / R / F1
  基线（title 0.66 / owner 0.34 / deadline 0.65 / owner_role 0.43 / domain 0.25）。契约字段
  「只在明示时抽取」在真实 LLM 上验证通过：5 例定向探针 4/4 显式例精确、零幻觉，agent 与
  ingest 两条路径一致；对抗例（标题像目标、文中明说未定）目标为空。已知局限：模型改写标题
  （「X初稿」→「启动X撰写」）使字符重叠度低于 0.7 对齐阈值，记为漏抽 + 多抽。

### Added（M6 P2 · 契约字段抽取）

- **抽取提示词索取契约字段**：`decisions[]` / `assignments[]` 新增 `goal` / `acceptance_criteria` /
  `evidence_requirements` / `constraints` 四个可空键（`prompts.py` 与 `agent_extractor.py` 两条路径）。
  规则沿用「只在明示时抽取、不推断」：文本明示「目标是… / 验收时须… / 预算不超过…」才抽，否则
  `goal=null`、列表 `[]`；**禁止从标题推导目标、禁止编造验收标准**。收件箱确认卡可人工改这四个字段。
  此前这些字段只能手工 `moss amend` / `review approve --set` 录入——回环跑在空基准上，MoDou 对
  每条决策都报 BASELINE_DEFICIENT，信号退化为噪音。
- `moss eval` 不受影响：度量按固定 `DECISION_FIELDS` 计分，预测里的契约键在合并时即被丢弃。

### Added（M7 学习回环 · 三 Runtime 回环闭合）

- **`moss feedback-import <dir>`**：消费 MoDou 的 `modou/feedback@1.1` 验收反馈——三 Runtime
  回环的最后一环（此前 MoDou 的反馈写进无人读的目录，MOSS 对 feedback 零命中）。按文件名
  时间序扫 `FB-*.json`，按 `decision.id` 匹配，每封落为决策上一条 `source=modou` 的进展更新。
  **反馈是信息不是裁决**：不改 `status / progress / risk`——决策 owner 声明 `DONE`，MoDou 独立
  评估，两个来源分开，分歧即信号（`moss show` 可见）。`feedback_id` 幂等；未匹配 id 与坏文件
  逐条列出、退出 1。注：`OPEN` 决策收到首条反馈会转 `RUNNING`（`add_update` 既有语义）。
- **`moss feedback-status`**：决策层验收分布——已评估数、结论分布（PASS / DEVIATION /
  INCONCLUSIVE / BLOCKED）、未评估数，以及 **DONE 但未经独立评估**的数。只报告不设门：
  按范围声明，非软件决策本就不经 MoDou。`moss show` 加「MoDou 验收」行显示最新结论。
- **驾驶舱可见**：`/api/dashboard` 带 `acceptance` 块（在 RBAC 裁剪视图上计算，owner 只看自己的）；
  状态栏加「未经评估 N」，N>0 红色高亮；详情面板加「MoDou 验收」行；更新时间线把 MoDou
  反馈标为独立来源。此前这个数字只在 CLI——PM 不敲命令就看不见，回环在实践中未被观测。
  状态栏「未经评估」**可点击**：看板只显示声明 DONE 却未经评估的决策，再点恢复之前的过滤；
  过滤中点看板标签即退出。
- **安全**：详情面板更新时间线的 `u.content` 改为 HTML 转义——M7 新增了从反馈文件到 Update
  的摄入路径，而该处此前未转义（新 source 接上既有 sink）。

### Added（M6 决策契约与导出 · 研发方案 P1）

- **决策契约字段**：`Decision` 新增 `goal` / `acceptance_criteria[]` / `evidence_requirements[]` /
  `constraints[]` / `version`（schema 5→6；旧库自动迁移，旧行 `version=1`、列表为空）。
  `version` 是**承诺版本**——只在 `title / goal / 三组列表 / owner / deadline` 变更时 +1，
  `status / progress / risk_level` 等执行态流转不推版本；与 `rev`（乐观并发号，每次落库 +1）
  互不替代。递增收口在审计钩子：每决策每事务至多一次，同事务内新建的决策出生即 v1；
  递增本身记入哈希链审计（`field=version` 行）。
- **`moss export-decisions`**：导出 `moss-export@1` 决策契约文件（Assurance Runtime / MoDou 的
  消费契约）。无 `--out` 打印 stdout，`--out` 原子落盘；`--id` 可多次、任一不存在退出 1；
  `--status` 过滤。每条决策带锚点 `MOSS-DEC-<id>@v<n>`，`deadline` 严格 `YYYY-MM-DD`，
  缺失字段诚实输出 `null` / `[]`。
- `moss amend` 新增 `--goal`、`--acceptance-criterion` / `--evidence-requirement` / `--constraint`
  （可多次；给出即整体替换，传空串清空）；`moss show` 显示版本、目标与三组列表。
- `moss review approve --set` 支持契约字段；list 字段接受 JSON 数组串或单值；无 owner 的文档
  （没有 assignment）也能把契约字段落到决策。
- Web `PATCH /api/decisions/{id}` 支持契约字段（`[]` 显式清空，未传的不动）；驾驶舱详情面板
  显示版本 / 目标 / 三组列表。

### Added（#39 CI 质量门禁 · 研发方案 P2）

- **质量门禁只在 CI**，不影响运行时与降级矩阵：`ruff check .`（E9/F/B/I；不开 E501 与 UP，
  冻结引擎层仅对遗留项做 `per-file-ignores`，文件零改动）、`mypy`（`ontorepo/` + M1–M5 新模块，范围见
  `[tool.mypy].files`）、`scripts/ci_quality_guard.py`（业务写入不得走 legacy `save()`，
  允许表只含 reset / 导入路径）、`pytest --cov-fail-under=50`（基线 52% − 2，仅 Java+agent 作业判定）。
  `[dev]` extras 补 ruff / mypy；本地复现命令见 CONTRIBUTING「质量门禁」。

### Fixed

- `moss restore` 的审计主体取登录会话时引用了未导入的 `Storage`，`NameError` 被兜底
  `except` 吞掉 → 主体静默回退 `system`。现正确取当前登录用户。
- `review show` 子命令函数名 `show` 覆盖了顶层 `moss show` 的模块级名字（CLI 注册不受影响，
  但 `main.show` 引用指向错误函数）——改名 `review_show`。
- 清理 30+ 处未用导入 / 空 f-string、5 处 `raise … from`、`zip(strict=)` 显式化；
  `IntentAgent` 两处 `rstrip` 多字符集合写法加注（行为不变）。
- `test_stale_threshold_shared_by_models_and_compiler` 把 `NOW` 硬编码为 2026-12-27，
  `OwlCompiler.compile` 用实钟——跨过 7 天阈值后即失败（日期敏感测试）。现锚定真实 now。

### Added（M4 治理内核演进 · 研发方案 P1）

- **治理参数外置到 DSL**（`params:` 段，`ontorepo/params.py`）：`p0_window_days` / `stale_days` /
  `poll_interval_s`——客户按制度改阈值不必改代码发版，受 `moss onto` 版本化治理
  （`moss onto diff` 判为 non-breaking）。`MOSS_PARAM_*` 环境覆盖仅 `DEBUG=true` 生效。
  两套推理路径读同一份（`compute_priority`、`decision_is_stale`、`OwlCompiler` 的 STALE）。
  驾驶舱轮询间隔来自 `params.poll_interval_s`。
- **优先级 / 停滞规则外置到 DSL**（`rules:` 段，`ontorepo/rules.py`）：条件是本体表达式，
  由定义类同一个闭世界求值器 `cwa.evaluate` 求值；`class: GovernedDecision` 直接引用定义类；
  时间语义经 computed 布尔 `isDueSoon` / `isStaleRaw` 桥接（阈值来自 `params`）。
  组内首条命中即返回；无规则命中抛 `RuleError`（不静默 P4）。HermiT computed 绑定与
  Python fallback 都调同一评估器——单源不漂移（128 组全分支等价矩阵 + HermiT 等价测试守护）。
  结构校验（`moss onto validate`）：重名 / 同条件重复 / 非法 then / 缺组。
- **推理缓存**（`reason_cache.py`）：指纹 = 决策字段 + 更新 + 分钟桶；驾驶舱轮询命中零开销，
  写操作无需清缓存（指纹自然变）；命中返回深拷贝；`/api/hermit?force=1` 强制重算；
  `moss_reason_cache{result=hit|miss}` 指标。`owl_ontology`（冻结层）零改动。

### Added（M3 角色与权限 · 研发方案 P1）

- **RBAC**（`moss/rbac.py`，tenant-agnostic——租户列由 #30 追加）：四内建角色
  `admin`（治理管理员）/ `owner`（决策负责人，限本人负责）/ `dept_manager`（部门管理者，
  限绑定部门，未绑 = 不限）/ `auditor`（只读审计）；权限 `decision:read|write|review|ingest_direct`、
  `audit:read`、`metrics:read`、`admin:*`。表 `roles / permissions / role_permissions /
  user_roles(department)`；内建角色只播种一次（清空某角色权限后重启**不**回退，fail-closed）。
- **每个 API 路由一个鉴权执行位**：`@protected("<perm>")` 声明，启动扫描 `/api/` 非开放
  路由——漏声明直接启动失败并列出。主体解析：会话 Cookie → 用户；Bearer 服务令牌 →
  `service`（管理员权限，但无「人」的身份——不能采纳）；未配置令牌 = dev（与历史行为一致）。
  无主体 401；无权限 403 + 审计 `deny` 行；`/api/status` 移出开放路径（匿名 401）。
- **范围裁剪**：决策负责人 / 部门管理者的 `list_decisions` / `dashboard` / `graph` /
  `hermit` / `compile` / `alerts` / `status` / `brief` 只见范围内数据（整图按范围裁剪后再
  推理）；越界读写按 404 处理（不泄露存在性）+ deny 审计。整体性操作（`checkpoint`、
  `--direct` 直入图）不对范围主体开放。
- 用户：`display_name`（与决策 owner 文本对齐）、`disabled`（停用后下一请求 401）；
  缺省角色——首个用户 admin（引导），其余 auditor（最小权限）；
  `moss user add --role --display-name`、`moss user role set|rm|list`、`moss user disable`。
- 审计主体（D5）：Web 用户 → `user_id`；服务令牌 → `service:token`；dev → `system`；
  `decided_by / confirmed_by` 仍为用户名（可读）。
- CLI 确认环与 `--direct` 对登录用户按角色校验（未登录 = dev，机器信任）。

### Added（M5 可观测性 · 研发方案 P1）

- `GET /api/metrics`（Prometheus 文本，零依赖手写渲染；不在开放路径，设令牌后需
  Bearer）：图的规模 gauge 在抓取时从库的当前状态算（`moss_decisions_total{status}`、
  `moss_issues_total{severity}`、`moss_pending_extractions{status}`、`moss_audit_rows_total`、
  `moss_schema_version`，与 `moss status` 一致、重启不归零）；serve 进程的计数器 /
  直方图：`moss_http_request_duration_seconds{route,method,status}`（route 取路由模板，
  未入路由的数字段折叠成 `{id}`）、`moss_reason_seconds{path=hermit|python}`（推理
  入口计时包装，`owl_ontology` 零改动）、`moss_extraction_total{result=ok|empty|failed}`
  与 `moss_extraction_seconds`、`moss_reasoner_*`（来自 `reasoner_stats()`）。
- 结构化日志：`MOSS_LOG_JSON=true` → `moss.*` logger 输出 JSON 行（ts / level /
  module / tenant / correlation / msg / exc）；correlation 取自 Engine 审计上下文，
  同一事务的日志可聚合。文本模式缺省不变；`llm_client` 的调用轨迹由 print 改为
  logging（CLI 仍可见）。
- `moss doctor`：数据目录可写 / 磁盘 / DB 可读与代数 / 审计链 / 推理路径（HermiT vs
  Python-Fallback）/ LLM（档位 + 出网策略 + 可达性；守卫拒绝判故障）/ 技能 / 收件箱。
  `!` = 降级（预期态）、`✗` = 故障；任一 ✗ 非零退出。

### Added（M5 备份 / 恢复 · 研发方案 P1）

- `moss backup [--out DIR]`：治理库用 sqlite backup API 做在线一致快照（副本切
  DELETE 日志模式，单文件无 WAL 边车）+ `events.jsonl` + `ontology-build/` +
  `manifest.json`（版本 / schema 代数 / 计数 / 逐文件 sha256）。manifest 最后写——
  没有 manifest 的目录就是半成品，一律视为无效备份。默认落 `<workspace>/backups/
  <时间戳>`（数据目录外，reset / 清理数据不波及；容器内即 `/data/backups`）。
  **不含** `credentials` 与 `.env`（秘密带外恢复）。定时用系统 cron / systemd timer。
- `moss restore DIR [--dry-run] [--force]`：逐文件 sha256 校验（不符即拒、库不动）→
  备份代数高于当前程序视为降级拒绝 → 探测运行中的 serve（库被占用即拒）→ 原子落库
  （清旧 WAL 残留）→ `_migrate` 向前迁移 → `reason_graph` sanity → 清单计数比对 →
  记一行审计 `reason=restore`（主体 = 登录用户）。

### Added（M1 审计 · 研发方案 P1）

- **字段级审计日志**（`audit_log` 表，schema 4）：Engine 全部写方法经统一写路径
  取「改前快照 → 改后快照」diff，变更字段的 old / new 与业务写**同一事务**提交
  （中途失败整体回滚，无半行）。创建 / 删除记 `field='*'`，修改按字段逐行；
  主体 / 来源 / 原因取自 `engine.audit_context()`（线程本地）——Web PATCH 记会话
  用户或 `service:token`，`moss ingest --direct` 记登录用户 + `reason=ingest-direct`，
  确认环采纳记每个入图决策一行 `reason='approved pe-…'`（含 confirmed_by）、
  驳回记 pending_extraction 整体行。嵌套写（ingest 内部建决策）不重复记行。
- **哈希链防篡改**：每行 `prev_hash ← 上一行 hash`，`hash = sha256(id + 全列)`；
  `moss audit verify` 逐行重算并检查链连续性，篡改 / 删行即非零退出并指明行号。
  `moss audit show <实体id> [--type] [--limit]`、`moss audit list [--limit]`。
- Legacy `engine.save()` / `storage.save()` 路径不产生审计行（与「业务写入勿走
  save」规则一致）。

### Added（M5 交付形态与运维 · 研发方案 P0）

- **容器与离线交付**：`Dockerfile`（多阶段 COPY eclipse-temurin:17-jre，自带
  HermiT 推理的 Java；非 root 运行）、`Dockerfile-slim`（无 JRE 精简变体，
  推理走 Python-Fallback，语义一致）、`docker-compose.yml`（可选 ollama
  profile）；`scripts/bundle.sh` 构建 `dist/moss-offline-<ver>.tar.gz`
  （moss wheel → 按 requirements.lock 的 manylinux wheelhouse → docker
  build/save → DSL + 安装脚本 + sha256 manifest）；`scripts/install.sh`
  现场无网安装（manifest 校验 → docker load → 交互选档 → 启动 → 等健康；
  无 Docker 时 pip 离线回退；幂等）。
- **LLM 配置档与出网拦截**：`MOSS_LLM_PROFILE` 三档——`ollama`（缺省，
  deny）/ `vllm`（内网，deny）/ `cloud`（allow）；`MOSS_LLM_EGRESS=deny` 时
  `LLM_API_URL` 指向公网主机即启动退出（fail-closed，消息含档位、违规主机
  与允许列表）；`MOSS_LLM_ALLOW_HOSTS` 白名单（内置 localhost / 私网 IP /
  `*.local` / host.docker.internal）；守卫进程内缓存——运行中改环境不生效，
  防绕过。`.env.example` 重写为三档示例，缺省口径统一 Ollama。
- **健康检查**：`GET /api/health` 三态（`ok` / `degraded`——无 Java 或无 LLM
  的预期降级 / `down`——DB 不可用，唯一判失败态），含 reasoner_mode、
  llm、llm_profile、tz、version、schema_version；`python -m moss.healthcheck`
  供容器 HEALTHCHECK 使用；open path（设令牌后仍可访问）。
- **schema 代数**：`storage.SCHEMA_VERSION`（当前 3）写入 meta 表，为备份 /
  恢复与跨版本升级判断提供版本基线。
- **客户文档**：`docs/客户文档/` 四手册（安装 / 运维 / 安全 / 管理员，面向
  客户 IT、运维、安全评审、治理管理员四类角色）。

### Added（M2 抽取可信与人工确认 · 研发方案 P0）

- **抽取确认环（人不点头，图不变）**：LLM 抽取结果先进 `pending_extractions`
  独立暂存区（不在治理图内、不参与推理 / 告警 / checkpoint），人工采纳后才入图。
  - CLI：`moss review list | show | approve [--set K=V…] | reject --reason | batch`
  - Web：`/inbox` 收件箱面板（原文 / 抽取字段 / 岗位命中 / 疑似重复高亮、
    一键采纳、覆盖字段直接改、驳回、批量采纳）
  - `moss ingest` / `POST /api/ingest` / 邮件守护进程默认进暂存区；
    `--direct`（治理管理员）直入图
  - 同一文档按内容哈希去重（含已驳回），重复摄入不产生新条目
  - 采纳写字段级来源标注：未改字段 `by=llm`、人工改过 `by=human`，全部带
    `confirmed_by / confirmed_at`——「这个截止日是谁给的」可回答
- **最小用户与会话（D2a）**：`moss user add / passwd`、`moss login / logout`
  （凭据存工作区 0600）；Web `POST /api/login`（HttpOnly + SameSite=Strict
  Cookie）。确认人 `decided_by` 只取认证会话，请求体 / 参数自填无效（401）。
  口令哈希 argon2 优先、缺依赖退化标准库 scrypt。无角色无租户（M3）。
- **抽取准确率度量（#24）**：`tests/corpus/` 30 份标注语料
  （general 会议 / 周报 / 邮件 / 项目报告 + pharma 会议 / 周报）+
  `moss eval [语料目录] [--scene] [--limit]`——决策五字段（title / owner /
  deadline / owner_role / domain）P / R / F1 + 议题 / 进展标题级 F1 +
  错误样本清单，报告写 `docs/eval/<日期>-<模型>.md`。对齐阈值与引擎去重一致。
- **技能磁盘化（#26）**：5 个内置技能迁为随包 `src/moss/skills/<name>/SKILL.md`
  （代码内注册删除，加载来源唯一），`pyproject` package-data 覆盖 pip 安装；
  用户自定义放 `<workspace>/data/skills/`，格式见 `docs/技能自定义格式.md`。

### Fixed

- `_parse_skill_md` 无法切分 body 开头首个 `## 标题` 的潜伏 bug
  （磁盘技能路径此前从未真正执行过）。
- 并发首次建库时 `PRAGMA journal_mode=WAL` 争锁（`database is locked`）：
  `_init_db` 全程持写锁、已是 WAL 的连接跳过模式切换。
- 无 `active_skills.json` 的新工作区默认激活全部 5 个场景技能，
  关键词自动选择开箱即用（老工作区不受影响）。

### Added（M1 数据完整性 · 研发方案 P0）

- 写事务作用域 `Storage.transaction()` / `GovernanceEngine.transaction()`：`BEGIN IMMEDIATE`
  覆盖「读-改-写」整段，事务内对工作图**就地同步**（对象身份不变），多步操作
  （Web PATCH、ingest 整批）单事务提交，失败整体回滚。修复并发写入丢失更新。
- 行级 diff 持久化取代全表 DELETE+INSERT：变更行 upsert、消失行删除；
  `Decision.rev` 乐观版本仅对真实变更递增——组合操作一次提交只 +1。
- `PATCH /api/decisions/{id}` 支持 `If-Match: "<rev>"`：过期版本返回 `409`
  并附当前对象；不带 If-Match 时行为不变。
- 时区（`MOSS_TZ`，缺省 `Asia/Shanghai`）：全部运行时时间戳 aware；
  旧 naive 数据读取时按工作区时区补齐、首次写事务归一带偏移；
  CLI 日期输入（`moss amend --deadline` 等）统一按工作区时区解释。
- `Decision.field_sources` 字段级来源标注（by / ref / at）入模型与存储，
  为抽取确认环（M2）提供「这个截止日是谁给的」数据基础。
- `tests/test_m1_data_integrity.py`：并发零丢失、并发建号无重号、多步回滚、
  rev 冲突、时区往返 / 旧值补齐、diff 幂等等 21 例。

### Changed

- `GovernanceEngine` 全部写方法（create / update / amend / transition /
  assign / add_update / link / ingest）统一经事务作用域；`engine.save()`
  保留为「整图落库」legacy 语义（reset / import / 测试直改内存图专用，
  业务写入请勿使用——见 docstring）。
- `Storage.save()` 由全表重写改为行级 diff（含删除）；`moss reset` /
  `moss migrate` 行为不变。

### Fixed

- 两用户并发修改不同决策时后写覆盖先写（丢失更新）。
- 并发创建决策可能重号。
- 跨时区 / 夏令时下超期、停滞误判（naive datetime 混算）。
- Web PATCH 中途失败留下半状态（负责人已改而状态未改之类）。
