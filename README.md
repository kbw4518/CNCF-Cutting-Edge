# 云原生前沿 · Research Radar

面向 Kubernetes、AI Infra 和 AI Agent 系统研究的本地资讯与选题工作台。基于 `reader`、Flask 与 SQLite 构建；原始采集记录、研究画像、AI 评估缓存、需求凝练与历史榜单均保存在本机，仅监听 `127.0.0.1`，无需外部 Redis、消息队列或云端数据库。

## 环境要求

- **Python**：3.11 或更高版本
- **操作系统**：推荐 Windows 10 / 11（原生支持当前 Windows 账户 DPAPI 密钥加密、无控制台原生窗口启动器 `launcher.pyw` 与计划任务桌面通知）；Linux / macOS 可通过 `python -m radar` 命令行运行，并使用环境变量 `RADAR_LLM_API_KEY` 提供模型密钥
- **Node.js**（可选）：18+，仅用于运行前端交互单元测试 `node --test tests/test_app_js.cjs`

## 快速启动与每日任务

### 1. 首次安装与启动
Windows 双击 `start.cmd`，或执行：

```powershell
powershell -ExecutionPolicy Bypass -File .\run.ps1
```

首次运行会自动创建 `.venv` 虚拟环境并安装 `requirements.txt`，随后启动本地服务 `http://127.0.0.1:8765/`（服务仅监听本机回环地址）。默认会自动探测本机代理 `http://127.0.0.1:7897`，未开启则直连当前网络。

### 2. 日常无窗口启动（推荐）
依赖安装完成后，日常可通过无控制台窗口的启动器运行（也可为其创建桌面快捷方式）：

```powershell
.\.venv\Scripts\pythonw.exe -X utf8 .\launcher.pyw
```

`launcher.pyw` 会自动复用已在运行的服务并直接打开 `/brief`（今日必读），后台预热资讯与需求缓存，并提供原生系统控制弹窗；当网页正在执行采集或 AI 评估时，会阻止误关服务以保护数据完整性。

### 3. 配置每日自动更新任务（北京时间 09:00）
可注册 Windows 计划任务 `CNCF_Research_Radar_Daily` 每天定时运行 `run_scheduled.pyw`（错过计划后开机自动补跑，静默执行并在完成后弹出桌面通知）：

```powershell
$root = (Get-Location).Path
$action = New-ScheduledTaskAction -Execute "$root\.venv\Scripts\pythonw.exe" -Argument "-X utf8 `"$root\run_scheduled.pyw`"" -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Daily -At 9:00AM
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName "CNCF_Research_Radar_Daily" -Action $action -Trigger $trigger -Settings $settings -Description "Research Radar 每日自动采集与增量评估"
```

- **执行流程**：先评估并归档到期热榜，再采集资讯、论文、活动与需求，随后做增量 AI 评估并导出简报。
- **单实例协同**：网页服务正在运行时，定时脚本会复用同一服务进程触发更新；网页关闭时独立执行，重复实例自动跳过。
- **手动补跑**：`powershell -NoProfile -ExecutionPolicy Bypass -File .\run_daily.ps1`（当天已执行则跳过）；强制立即采集可执行 `.\.venv\Scripts\python.exe -m radar collect`。
- **结果与日志**：`data/last-run.json` 保存任务结果与各阶段耗时；`data/daily-task.log` 保存计划任务日志；`data/collection-notices.md` 保存会议、期刊的新发现与待补清单（可在「信息源」页下载）。部分来源失败时标记为「部分完成」（退出码 `0`）并保留旧数据，任务整体异常时返回非零退出码。

## 工作台页面与交互

| 页面入口 | 路径 | 核心内容 |
| --- | --- | --- |
| 今日必读 | `/brief` | 默认工作台首页：聚合近 7 天未读高分动态、每日固定精选论文、最新需求方向、近期北京活动与云原生会议 |
| 研究热榜 | `/` | 技术与开源动态、模型动态两榜切换，均支持日榜、自然周榜和自然月榜及历史期次回看 |
| 按需查看 | `/?view=all` | 从研究画像方向切入，支持关键词、主题、来源、内容类型、未读状态及论文待核验状态筛选 |
| 我的收藏 | `/saved` | 跨技术资讯与系统论文的统一收藏夹，按相关度与时间集中回看 |
| 需求发现 | `/demands` | 从 HN / Lobsters / V2EX 一线讨论、跨仓 Discussions、生产复盘及 RFC / KEP / SEP 中跨源凝练论文级系统研究方向 |
| 年度会议论文 | `/conferences` | 当年已结束顶会的完整论文评分排名、主题筛除分布与阅读状态分流；未结束会议保留占位 |
| 全部论文 | `/papers` | 优先阅读跨源精选、arXiv 周榜 / 月榜与最新期刊总榜（不含会议论文） |
| 云原生会议 | `/cloud-conferences` | 年度全球会议时间线、往届公开议程、讲义 / 回放 / 代码资料及按研究画像的导览与排序 |
| 北京活动 | `/events` | 北京线下 CNCF、开源、Agent 与 AI 活动，支持按形式、费用、审核门槛、企业与学生友好筛选 |
| 全局搜索 | `/search` | 跨动态、论文、需求线索、会议演讲与线下活动的一站式检索，支持研究方向词自动扩展 |
| 信息源 | `/sources` | 最近采集耗时、待处理异常及按模块（技术、模型、会议、期刊、活动、需求）分组的渠道健康状态 |
| 研究画像 | `/personalization` | 研究背景与目标、优先方向、Chat Completions 模型接入、自动评估开关与每日 token 预算 |

### 界面与键盘快捷键
支持浅色 / 深色主题切换（右上角按钮，状态保存在本地浏览器）。阅读列表页内置键盘流操作（按 `?` 可随时呼出说明）：
- `/`：聚焦顶部全局搜索或页内搜索框
- `j` / `k`：在可见卡片之间向下 / 向上移动焦点
- `o`：展开或收起当前卡片的摘要与评估详情
- `Enter`：在新标签页打开当前卡片原文链接
- `r` / `s`：将当前卡片标为已读 / 加入收藏

日榜每天、周榜每周日、月榜每月末 23:59 到期；下次每日任务先用本机已有数据评估并归档到期榜单。技术榜在候选评估齐全后归档，模型榜在相关来源检查通过后独立归档，归档后永久保持发布时的内容和评分。

## 每次采集如何处理论文

1. **会议**：每天探测已配置会议的当年新届次，检查未完成会议的目录；已补齐并归档的届次不再重复抓取摘要。未结束会议留白，日期或摘要无法取得时列出待补事项。仅覆盖 `sources.json` 中配置的会议及其官网地址模板。
2. **期刊**：每天检查 Crossref 是否出现新的已公开卷期，也回查当前卷期的索引增量，收录同一期后来补登的论文。新论文尝试从 Crossref、OpenAlex、Semantic Scholar、arXiv 等公开接口严格匹配（标题 + DOI 或标题 + 作者）补齐摘要；未取得的资料列入待核对清单。
3. **arXiv**：通过 arXiv 官方 RSS 的首次公开公告日期结合 Catchup 历史目录核齐本月及跨月本周的完整时间范围，不使用 50 篇搜索截断充当完整目录。未变论文不重写，不把重复抓取当作更新。
4. **排序**：每日任务复用目录、论文信息和本地补充文件均未变的批次。有变化时更新批次，标题、摘要与目录核对齐全后发布完整排名；等待补齐期间也可对已有摘要的论文先行增量评估。

期刊与会议论文以 DOI、归一化链接及保守的标题 / 作者交集去重，不猜测合并同名论文。正式发表、在线发表、印刷出版、论文集公开、预印本首次公开及修订分别记录证据，绝不把会议举办日或数据库入库日冒充发表日。

## 资料与存储结构

```text
materials/                  # 本地导出副本与人工补充资料（Git 默认仅保留 README.md）
  conferences/<venue>/<year>/
  papers/<journal>/<year>/v<volume>-i<issue>/
  papers/<arxiv-source>/<year>/<month-or-period>/
  frontier/<source>/<year>/<month>/
data/                       # 本机运行数据库与配置（Git 默认仅保留 README.md）
  demands.sqlite3           # 需求线索、渠道核验及采集记录
  feeds.sqlite3             # reader 原始记录、来源状态、已读和收藏
  personalization.sqlite3   # AI 评分缓存及 token 调用账本
  paper-library.sqlite3     # 论文批次、目录核对记录、补充摘要和完整排名
  entry-cache.sqlite3       # 可重建的清洗与分类读取缓存
  ranking-history.sqlite3   # 已归档的历史热榜快照
  personalization.json      # 画像、模型设置及 DPAPI 加密密钥密文
```

每次采集自动向 `materials/` 导出结构化的 `raw.json` 与可读的 `raw.md`，内容未变化则不重写。补充缺失论文时，不要编辑系统生成文件，只需将原始 PDF 或 UTF-8 Markdown（如 `papers.md`）放入对应会议或卷期目录，并在页面点击「读取补充资料」。PDF 在本机提取正式摘要，不上传文件、不调用大模型；Markdown 模板格式如下：

```markdown
# 论文完整标题
DOI: 10.xxxx/example

## 摘要
完整摘要正文。
```

`sources.json` 中的 `frontier_archive_since` 限制前沿资讯导出到 `materials/frontier/` 的起始日期；数据库始终保留完整历史记录、收藏与已保存评估。更多细节参见 `data/README.md` 与 `materials/README.md`。

## AI 接入与缓存复用

研究画像页支持任何兼容 OpenAI Chat Completions 的模型服务（填写基础地址，不含末尾 `/chat/completions`；远程服务须使用 HTTPS，本机服务支持 HTTP）。调用仅发送研究画像与待评估文本，绝不将学校字段或 API 密钥发送给第三方信息源。密钥在 Windows 下使用当前账户 DPAPI 加密保存，也可通过环境变量 `RADAR_LLM_API_KEY` 注入。

- **输入粒度**：资讯每批最多 10 条（标题 + 最多 650 字符摘录）；独立论文每批最多 5 篇（发送完整摘要）。
- **幂等缓存**：按研究画像、模型、提示词与实际输入内容生成 SHA-256 缓存键。相同内容只评估一次，跨日榜 / 周榜 / 月榜、重新发现或重启服务直接复用。学校名称、日期、每日预算与自动开关变化不会使评分失效；修改研究目标、方向或模型后自动切换至新缓存键。
- **上榜门槛**：热榜采用模型个人相关度，至少 50 分、建议 `read` 或 `skim` 且证据把握非 `low` 才上榜；按需查看完整保留未评估、低相关与待核验条目。
- **预算与重试**：初始默认每日预算为 `20,000` token，可在研究画像页调整（范围 `1,000`–`1,000,000` token）。所有请求计入账本，失败最多指数退避重试 5 次；超时或接口未返回 `usage` 时按字节保守预留记账。预算不足时保留已完成进度，次日继续；也可通过 `data/personalization.json` 顶层设置 `"budget_unlimited_day": "YYYY-MM-DD"` 临时豁免指定北京时间日期的限额，次日自动恢复。
- **零隐式调用**：浏览页面、筛选、搜索、切换卷期、提取本地 PDF 与导出 Markdown 均绝不调用大模型。

## 云原生会议

`/cloud-conferences` 按月份展示全球云原生与系统会议（配置见 `cloud-conferences.json`）。北美 KubeCon 等大型会议的主会、CNCF 同场专题与赞助方专题按官方场次 ID 自动合并去重，议程页明示各渠道核对状态，读取失败时自动保留上一版有效数据。

- **自动发现**：每日任务在每周一额外扫描 Linux Foundation 官方云原生会议日历，将符合范围的新届次去重后加入时间线（记录于 `data/cloud-conference-discovery.json`）。
- **资料与讲义提取**：持续探测公开议程、讲义、回放与代码仓库链接，并限量从相关技术场次的公开 PDF 讲义中提取文本片段（保存在 `data/cloud-conference-slides.json`）供深度复评。
- **两阶段研究排序**：共享研究画像与每日 token 预算，每轮最多 AI 初评 80 场、结合讲义材料复评 20 场；未初评场次提供可解释的规则匹配导览。

## 北京线下活动

`/events` 独立聚合北京线下的 CNCF、开源、Agent 与 AI 开发者活动（配置见 `event-sources.json`），全程不调用大模型、不自动报名、不提交或保存任何账户与报名者隐私字段。

- 结构化记录活动时间、地点、主办方、票种价格、报名状态、参与门槛与核验来源。零元条件票与付费票并存时明确标注为「混合票」，未知票价绝不推断为免费；多渠道合并时若时间不一致会主动提示核对主办方。
- 支持按活动形式（沙龙 / Meetup、实战工坊、黑客松、峰会）、费用、是否需审核、相关技术企业及「明确欢迎学生」筛选。聚合结果保存在 `data/events.json`。

### 腾讯公众号活动发现

北京活动页内置公开公众号搜索线索发现（`https://so.qq.com/ihome`）：每日以包含当前年月的关键词温和检索（间隔 5 秒，同日复用缓存；遇验证码或 HTTP 401/403/429 立即停止，不绕过访问限制）。检索到的公众号文章仅折叠展示在页面下方「搜索发现 · 待核验」区，不根据摘要猜测活动时间、费用或资格，也不计入已确认活动数。

## 需求发现

`/demands` 面向计算机系统研究与学术论文选题（配置见 `demand-sources.json`）：从 Hacker News 评论与热议讨论串、Lobsters 系统社区、V2EX 一线实战讨论、跨项目 GitHub Discussions、开发者论坛、生产瓶颈复盘及跨仓库 RFC / KEP / SEP 提案中，凝练具备学术研究潜力的系统问题；`/demands?view=all` 支持按信号层级、技术方向、渠道与状态检索近 60 天原始线索。

四阶段凝练流水线：
1. **反 Bug 规则预筛**：拦截单仓库连接断连、资源泄漏、缺失超时、CI / 文档修补及已有小 PR 修复的局部工程问题。
2. **可研究性初筛（`screen`）**：区分跨层系统权衡机制（`research`）、局部工程修补（`local_fix`）、使用问答（`usage`）与证据不足（`unclear`）。
3. **讨论与一线反馈提炼（`translate`）**：限制单一仓库垄断同一主题，优先保障一线社区声音入选，提炼技术矛盾与评论区焦点（翻译缓存独立于个人画像，切换画像可直接复用）。
4. **论文立意复核与跨源凝练（`assess` → `synthesize`）**：输出通用研究方向命题、核心系统矛盾、社区一线脉搏，以及适配无 GPU 环境的 CPU / 容器最小对照实验构想。

支持按主题卡片执行「跟踪」「标为已读」和「忽略」（保存在 `data/demands.sqlite3`）；仅当入选证据、凝练立意或原帖状态发生实质变化时才重新提示更新，单纯评论数或活动时间戳波动不会触发重复调用模型。

## 命令行与环境变量速查

### CLI 子命令

```powershell
# 启动本地 Web 阅读工作台（默认 127.0.0.1:8765，外部计划任务调度模式）
.\.venv\Scripts\python.exe -m radar serve --port 8765

# 无外部计划任务时，启用进程内定时调度器
.\.venv\Scripts\python.exe -m radar serve --schedule

# 执行当天到期采集（当天已执行则跳过）；强制立即全量采集用 collect
.\.venv\Scripts\python.exe -m radar daily
.\.venv\Scripts\python.exe -m radar collect

# 单独更新子模块
.\.venv\Scripts\python.exe -m radar events
.\.venv\Scripts\python.exe -m radar cloud-conferences --discover
.\.venv\Scripts\python.exe -m radar cloud-conferences --rank --event kubecon-na-2026
.\.venv\Scripts\python.exe -m radar demands
.\.venv\Scripts\python.exe -m radar demand-brief

# 导出 Markdown 热榜简报 / 离线检查所有信息源健康状态（不发起网络请求）
.\.venv\Scripts\python.exe -m radar digest --days 7
.\.venv\Scripts\python.exe -m radar doctor
```

所有命令均支持全局参数 `--data-dir <目录>`、`--config <sources.json路径>` 与 `--proxy <HTTP(S)代理URL>`。

### 环境变量

| 变量名 | 作用 |
| --- | --- |
| `GITHUB_TOKEN` | 可选；提升 GitHub Issues / Discussions / GraphQL 搜索配额（Windows 下也会自动读取当前用户注册表环境变量） |
| `RADAR_LLM_API_KEY` | 可选；提供模型 API 密钥（未设置时在 Windows 下优先读取研究画像页加密保存的本机密钥） |
| `RADAR_PROXY` | 可选；指定采集 HTTP(S) 代理地址（等效于 `--proxy`） |
| `RADAR_EVAL_WORKERS` | 可选；AI 批量评估并发线程数（范围 `1`–`6`，启动脚本默认设为 `3`） |
| `RADAR_DATA_DIR` | 可选；自定义 `data/` 数据存储目录路径 |

## 测试与检查

渠道调研与演进记录见 `SOURCE_NOTES.md`。运行完整离线回归测试：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
node --test tests/test_app_js.cjs
.\.venv\Scripts\python.exe -m radar doctor
```

## 许可证

本项目采用 [MIT License](LICENSE) 开源。
