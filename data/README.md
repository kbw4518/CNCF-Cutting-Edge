# data 目录说明

本目录保存本地工作台运行所需的 SQLite 数据库、状态快照与个人设置。Git 仓库默认忽略除本说明文件外的所有运行时数据，首次启动服务时会自动初始化以下文件：

| 文件或目录 | 保存内容 |
| --- | --- |
| `feeds.sqlite3` | 自动采集条目的原始标题、来源摘要/正文、作者、日期、链接、元数据及来源健康状态。 |
| `feeds.sqlite3.search` | `reader` 的本地搜索索引元数据。 |
| `entry-cache.sqlite3` | 可重建的清洗、规则分类与日期整理缓存；删除后会自动从 `feeds.sqlite3` 重建。 |
| `paper-library.sqlite3` | 固定范围的论文批次、目录核对记录、补充文档导入结果、阅读分流状态和已发布完整排名。 |
| `personalization.sqlite3` | AI 评估结果缓存、调用记录与每日 token 用量账本。 |
| `ranking-history.sqlite3` | 到期归档的历史研究热榜（日榜、周榜、月榜）固定快照。 |
| `demands.sqlite3` | 需求发现原始线索、渠道核验状态、运行记录及主题跟踪/已读/忽略偏好。 |
| `personalization.json` | 研究画像、模型接口设置及当前 Windows 账户 DPAPI 加密保存的 API 密钥密文。 |
| `.session_key` | 本机随机生成的 Flask 会话与 CSRF 签名密钥（切勿公开或上传）。 |
| `events.json` / `cloud-conferences.json` | 北京线下活动与云原生会议的本地聚合缓存（含发现记录与讲义文本缓存）。 |
| `demand-brief.json` | 当前画像下的需求研究方向凝练卡片快照。 |
| `last-run.json` / `daily-task.log` | 最近一次采集任务耗时统计与计划任务执行日志。 |
| `collection-notices.md` | 最新采集更新与待补、待核对清单。 |
| `digests/` | 导出的 Markdown 热榜简报归档。 |
| `*.lock` | 防止跨进程重复执行采集或模型评估的文件锁。 |

`materials/` 是按会议、期刊、渠道组织的本地资料区，便于直接浏览或补充 PDF 与 Markdown（详见 `../materials/README.md`）。本机迁移或备份时，请同时保留 `data/` 和 `materials/` 两个目录；DPAPI 加密密钥仅限原 Windows 账户解密，更换电脑或系统账户后重新输入一次 API 密钥即可。
