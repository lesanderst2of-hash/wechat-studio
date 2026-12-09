# 微信公众号离线草稿 MVP

本项目是独立仓库 [wechat-content-studio](https://github.com/lesanderst2of-hash/wechat-content-studio)，开发分支为 `feat/offline-draft-mvp`。它只准备、审核和预览公众号稿件；人工确认后可演练模拟草稿上传。没有真实微信接口调用、公开发表、群发、付费模型调用或定时任务。

## 开发前核验与 X 保护边界

2026-10-19 10:56（Asia/Shanghai），主任务对现有 X 服务做了只读核验；当时 VPS 运行版本为 `69c327e…`，GitHub `main` 为 `62c4029…`。两者不同，因此没有把旧说明文档或本地副本当成线上版本。本次没有部署或改写 X 的服务、队列、数据库、配置、预算和发布回执。线上状态会继续变化；这些信息是上述时间点的观察，不是当前实时保证。

X 原有目标每天 10 条、每天随机连续停发 5 小时、最小间隔 45 分钟，以及原有采集、审核、预算、排队和发布逻辑继续保留，评论系统继续暂停。原 X 调度测试与流程回归在原项目的校验副本执行；公众号项目不复制 X 业务代码、不把 X 包设为依赖。

早期查看过的 `x-autoposter` 是无 Git 元数据的旧快照。`wechat-content-dev-20261019` 仅作原 X 代码校验副本，没有加入公众号功能，也不作为部署目标。公众号实际代码、状态、测试和文档均在本独立仓库。

已审查可借鉴的能力包括 RSS/JSON 采集、安全网络读取、来源记录、主张证据、独立审核、费用预留、回执核对和本地预览设计。复用的是明确的设计和中立 JSON 输入边界，没有把原 X 发布链路接入本项目。

- X 的 `news.used`、`evaluated_at`、队列和内容任务会消费素材，公众号不读取或写入这些状态。导入中立快照时丢弃 `used`、`evaluated_at`、`status` 等平台消费字段；公众号去重只在自己的状态库内生效。
- RSS 摘要只能发现线索。正式草稿需核对允许访问的原始资料，并保存来源链接、发布/取用时间、出处和支持主张的原文证据。多家转载同一消息共用一个 `origin_id`，不能变成多份独立证据。
- X 附件的 `x_attachment` 授权不能沿用。每个公众号图片单独记录 `scope: "wechat"`、作者/权利人、授权依据、来源和文件摘要；自制素材也记录制作依据。
- 公众号故障、预算不足或上传结果不明只影响公众号自己的任务。两个仓库没有运行依赖，也没有共享的素材消费标记。

## 本版工作流与真实能力

工作流为：模拟采集或导入候选 → 按配置提出选题 → 原文补料及证据核实 → 录制响应撰稿或导入结构化稿件 → 独立模型审核与规则审核 → 配图排版 → 本地手机预览 → 人工逐项确认 → 模拟上传草稿。新增命令和模拟范围详见 [content-pipeline.md](content-pipeline.md)，微信请求层见 [mock-interfaces.md](mock-interfaces.md)。

原有 `MockComposer` 保留为离线结构化稿件导入；新增 `FixtureCompositionClient` 从选题和证据构造写作与独立审核请求，使用专题绑定的录制响应，不调用真实模型，不能写任意新主题。规则审核独立于稿件导入，检查可机械验证的证据格式、时间、原文摘录、标题长度、素材授权、重复表达等；它不能自行证明所有事实、标题兑现或著作权合规，因此人工审核始终是必经步骤。相似度只是辅助信号。审核者姓名属于本地人工署名，不是微信身份或组织身份认证。

没有充分资料、质量不达标或预算不够时，任务停在失败/跳过状态，不通过强行扩写补足数量。每天默认最多准备 1 篇候选；当天失败的候选也占用额度，避免反复尝试造成超量。相同稿件重复导入返回既有记录，不重新计费或生成第二份稿。

默认内容分类为 AI 工具实践、产品更新解读、项目介绍，比例为 50% / 30% / 20%。正文约 800—1500 个非空白字符；这是可配置的编辑范围。文章围绕可核实事实重新组织，不逐段换词、拼接转载、编造亲测/经历/数据或通过错字规避检测。金融、医疗等高风险主题以及需证明的体验表述转人工复核。涉及 AI 标识及原创声明时，以实际账号和当前平台要求另行确认；本版不申请原创声明。

## 安装与配置

需要 Python 3.11 及以上。源码运行无需安装第三方依赖；许可证与固定构建工具版本见 [dependencies.md](dependencies.md)。以下命令均在本独立仓库根目录执行。

```sh
python3 -m wechat_studio --config config/wechat.json --state state/wechat.sqlite3 status
python3 -m wechat_studio --config config/wechat.json --state state/wechat.sqlite3 demo --output reports/demo
```

CLI 不传 `--config` 时使用内置安全默认值；修改 `config/wechat.json` 后请显式带上 `--config`。`--config`、`--state` 是全局参数，放在子命令之前。每个实验使用单独 `--state` 和输出目录；不要把 `--state` 指向任何其他项目的数据库。

| 配置 | 默认值与含义 |
| --- | --- |
| `mode` | `mock`；其他模式直接拒绝 |
| `schedule_enabled` | `false`；本版拒绝启用定时任务 |
| `upload_enabled` | `false`；只能另建本地测试配置允许模拟上传 |
| `paid_model_enabled` | `false`；本版拒绝启用付费模型 |
| `daily_candidate_limit` | `5`；可设 0—20，0 表示不准备新候选 |
| `topic_directions` | 每日批量只保留这些方向里的热点；默认 11 个方向，可改关键词、权重和角度 |
| `timezone` | `Asia/Shanghai`；每日候选和预算的统计时区 |
| `body_min_chars` / `body_max_chars` | `800` / `1500` |
| `max_source_age_days` | `14`；来源取用时效；更新解读同时核对消息发布日期 |
| `categories` | 三个分类权重之和必须为 1；只影响选题建议 |
| `budget.per_article_usd` | `0.10`；每篇独立预留上限 |
| `budget.daily_usd` | `1.50`；公众号独立每日预留上限，按 5 篇的默认额度 |
| `budget.max_attempts` | `3`；同阶段或同上传操作的尝试上限 |
| `feedback_min_samples` | `20`；达到门槛也只出人工复盘建议 |
| `source_allowed_domains` | `[]`；默认不允许读取任何原始资料站点 |
| `draft_only_auto_approve` | `false`；打开后，规则审核通过才自动填审核者和清单，发表与群发仍拒绝 |
| `draft_auto_reviewer` | `草稿箱自动审核`；自动批准时写入，须与作者不同 |
| `alert_command` | `null`；失败时要执行的绝对路径参数列表，不经过 shell |

预算使用整数微美元记账。模拟撰稿、规则审核也经过预留检查，用于离线验证超限停止；模拟结算的真实支出为 0，`simulated_reserved_usd` 是预算演练值，不是模型账单。不确认结果的预留不会被悄悄清除。真实模型调用和账单核对尚未接入。

独立状态库默认为 `state/wechat.sqlite3`，只包含 `wc_` 表；模拟远端回执按完整状态文件名单独保存为 `state/wechat.sqlite3.mock.sqlite3`。不同状态库不会共用模拟回执。若存在旧版 `wechat-mock.sqlite3` 且本库已有上传操作，先停在人工历史核对；专属回执库丢失时也会停止，不能靠新建空库把未知上传当作不存在。如果错选包含 X 或其他业务表的已有数据库，程序拒绝初始化；未知数据库版本在改表或改权限前拒绝。不要上传状态库、日志、账号凭据或私人授权记录到仓库。

素材目前仅接收经完整 CRC、结构和有界解压校验的基础 PNG：8 位、非交错、灰度/RGB/灰度透明/RGBA，且不含额外块。JPEG、GIF、WebP 及带额外块的 PNG 会明确返回 `image_decoder_unavailable`，不会伪称已解码，也不会自动移除元数据或 AI 标记。本地尺寸/解压安全上限不代表微信实际媒体规格。

## 常用操作

### 候选、补充资料与准备稿件

`collect` 导入中立候选 JSON 数组。每项至少有 `url`、`title`，并可包含 `summary`、`published_at`、`publisher`、`category`。同一 URL 重复导入只保留一份候选；它不更改其他平台的素材状态。

```sh
python3 -m wechat_studio --config config/wechat.json collect --input candidates.json
python3 -m wechat_studio --config config/wechat.json select
```

`select` 只给出选题建议；没有合格选题时返回空建议。它不会把 RSS 内容直接当成可发表文章。

若需读取原文，先在独立测试配置中将网站域名加入 `source_allowed_domains`，再明确允许本次网络读取。仅访问白名单内的公开 HTTPS 资源，不跟随重定向、不登录、不执行页面脚本、不携带凭据。读取失败不自动扩大权限。

```sh
python3 -m wechat_studio --config config/wechat.read.json enrich --url https://docs.ollama.com/capabilities/structured-outputs --output reports/original.json --allow-network
```

该命令只保存原始资料，不自动宣布事实已核实，输出 `verified: false`。人工需要检查原文、归属、发布日期、摘录和主张后，将核验结果整理进稿件输入；不要直接把此标记改成 true 来代替核验。

结构化文章示例见 [article.json](../examples/wechat/article.json)。主要字段为 `id`、`title`、`abstract`、`author`、`category`、`sections`、`sources`、`claims`、`assets`、`ai_assisted`、`originality_declaration`。每条重要主张记录 `source_ids`、`evidence_quote`；来源记录 `origin_id` 和核对时间。素材路径相对于输入 JSON 所在目录，不允许绝对路径、软链接或越出目录。

```sh
python3 -m wechat_studio --config config/wechat.json prepare --input article.json --output reports/previews
python3 -m wechat_studio --config config/wechat.json status
```

成功准备后返回本地 `preview` 路径和 `awaiting_approval` 状态。用浏览器打开手机预览 HTML；审核标题、摘要、正文、封面、内文图片、AI 使用说明和来源说明。排版文件采用内联样式，正文文本转义，第三方 HTML 和脚本不直接进入预览或微信正文。封面和内文图片嵌入预览，不依赖第三方图片热链。

重复 `prepare` 会在同状态库进程锁内恢复中断的 `candidate` / `drafted` 任务，仅重放本地模拟步骤；旧的未结算费用预留保留，新尝试仍受预算和次数限制。已经审核、批准或上传的任务不会借此重写。预算耗尽或可恢复的本地失败需显式操作：

```sh
python3 -m wechat_studio --config config/wechat.json retry ARTICLE_ID --output reports/previews --confirm-retry
```

`retry` 不适用于终审失败、已批准、上传结果不明等任务，不会突破每日新候选限额。需要修改内容的稿件应重新组织并重新审核，不能继承旧批准。

### 人工确认与模拟上传

```sh
python3 -m wechat_studio --config config/wechat.json approve ARTICLE_ID --reviewer 审核者姓名 --confirm-content
```

`--confirm-content` 表示审核者已经逐项核对事实、时效、来源归属、标题兑现、独立组织、图片授权、AI 标识和原创声明。不要只为了改变状态而使用。作者和审核者须不同；命中高风险、经验记录或相似表达标记时，还需 `--ack-manual-flags` 记录已完成对应人工复核。修改稿件、预览或素材后需重新审核。

默认上传关闭。仅要测试模拟回执时，可创建独立 `config/wechat.mock-upload.json`，内容为 `{"upload_enabled": true}`，其余参数继承内置安全默认值；它仍然没有真实上传能力。

```sh
python3 -m wechat_studio --config config/wechat.mock-upload.json upload ARTICLE_ID --confirm-upload
```

适配层集中管理模拟素材上传、草稿创建、更新、操作核对和状态查询。操作使用稳定指纹，结果不明或失败后先查询已保存的操作结果，再决定能否重新尝试。重复调用不会创建重复模拟草稿；令牌过期演练会停在对应状态。本版没有真实令牌，令牌过期测试完全由模拟适配器注入。

| 状态/回执 | 能说明什么 |
| --- | --- |
| `awaiting_approval` | 本地成稿、规则审核和预览完成，尚未人工批准 |
| `approved` | 已记录本地人工确认 |
| `draft_uploaded` 且 `simulation: true` | 模拟适配器保存了草稿回执；不是微信服务器成功回执 |
| `upload_failed` / `token_expired` | 上传失败或模拟令牌过期，需要处理后核对 |
| `upload_unknown` | 结果不明；先查状态，不盲目重试 |
| 公开发表 / 群发 | 本版均未实现；状态输出中的真实数量恒为 0 |

如果素材丢失或来源已过期，仍可单独核对已有模拟回执，不重新上传：

```sh
python3 -m wechat_studio --state state/wechat.sqlite3 reconcile ARTICLE_ID
```

该命令只查询已有模拟操作，可更新本地回执；不会创建媒体或草稿，不要求开启上传。只有核实对应草稿内容与已记录操作一致时才报告 `confirmed: true`。缺回执库、权限失效或状态不明不会被当成成功；真实微信的远端核对策略仍未实现。

命令退出码：`0` 表示该操作完成；`2` 表示输入/配置错误或操作异常；`3` 表示审核未通过、预算等原因停止、上传未确认或上线条件未满足。自动化调用必须同时检查退出码和 JSON 状态，不能仅以命令输出了 JSON 判为成功。

### 反馈与复盘

```sh
python3 -m wechat_studio --config config/wechat.json feedback import --input feedback.json
python3 -m wechat_studio --config config/wechat.json feedback recommend
```

反馈至少记录唯一 `id`、`scope`、`observed_at`、`period_start`、`period_end`、`measurement_method` 和各可用字段的 `definitions`。文章级反馈还需 `article_id`、真实 `platform_article_id` 和 `simulation: false`；只有实际取得平台数据后才填写。不存在的指标保持 `null`，不能填 0。阅读次数、去重人数、分享次数等统计口径不可混用。

`reads`、`shares`、`article_follows_attributed` 是文章级指标；账号关注净变化使用账号级 `account_follows_delta`，不得分摊给某篇文章。文章新增关注必须提供明确 `attribution_basis`。重复快照只算同一篇文章的一个样本。当前只输出样本和人工复盘提示，不修改分类权重；即便达到最低样本数，也需比较同一观察窗口和统计口径，不能凭一两篇高阅读稿改变方向。

同一篇本地文章与平台文章身份一对一绑定，不能换平台 ID 制造新样本。观察时间按实际时区转换比较，未来数据拒绝导入；历史坏记录/冲突会排除并报告数量。统计口径和归因依据必须是非空文字，布尔值或对象不能代替。

### 只读运行和上线检查

```sh
python3 -m wechat_studio --config config/wechat.json doctor --target local
python3 -m wechat_studio --config config/wechat.json doctor --target wechat-draft
python3 -m wechat_studio --config config/wechat.json doctor --target automated
```

`doctor` 不创建状态库、不改权限、不读取密钥、不联网。它检查本地配置、运行环境、包资源、路径及可只读核对的状态版本，分别列出真实草稿和自动运行的阻塞项。已有 WAL 数据待核对时保守报告状态快照不可确认，不创建旁路文件或自动清理。开模拟上传不等于具有真实微信权限。完整结论见 [launch-review.md](launch-review.md)。

## 验收与结果解释

在仓库根目录运行：

```sh
python3 -m unittest discover -s tests -v
```

`tests/test_x_isolation.py` 的 3 项隔离测试已在 2026-10-19 通过：检查无 X 包依赖；在独立进程阻断 X 路径、X 导入、网络和外部命令后执行默认 `status`；检查定时、付费模型和 live 开关仍被拒绝。测试只使用临时伪 X 文件，不接触真实 X 状态。

完整验收还覆盖跨平台消费状态隔离、公众号素材授权、RSS 证据不足、同源转载、重复任务、每日数量、独立人工确认、预算预留耗尽、上传失败、结果不明、重复核对、令牌过期和 HTML 清理。完整执行结果和 X 原流程回归的环境/重跑说明见 [acceptance.md](acceptance.md)；不能把单个隔离测试通过当作整套验收完成。

真实验证与模拟验证须分开记录：

- **真实只读验证**：原 X 服务/任务状态核验；示例资料页面的公开可访问性与官方出处核对；本地代码实际执行和预览文件实际打开。
- **模拟验证**：稿件导入响应、费用预留、规则审核流程、微信素材/草稿操作及失败注入。没有发生真实模型计费、微信草稿创建、公开发表、群发或生产部署。
- **人工核验范围**：公开示例稿的来源、归属、表达和自制图片记录用于展示流程；不能证明将来任意稿件已经过合规审核。测试中的虚构文章与数字不能当作真实运营成绩。

## 账号接入前仍缺的信息

需由账号持有人确认以下实际信息，不能预先假定个人号有或没有某项能力：

1. 公众号类型、主体、认证状态，以及后台当前显示的实际接口权限。
2. 是否具有所需素材、草稿创建/更新/查询、阅读分析等开放接口权限；接口配额和账号约束。
3. 账号 AppID、密钥保管方式、令牌管理方案，以及服务器出口 IP 白名单/其他持久授权要求。**不要把密钥发进聊天、提示词、仓库、日志或前端。**需要配置时停在凭据接入步骤，另行确认安全的提供方式。
4. AI 辅助内容的当前标识要求、编辑责任人、人工审核者，以及原创声明的实际适用条件。
5. 封面、内文图片或后续视频在微信范围内的有效授权；X 授权不自动覆盖。
6. 是否允许某些官方资料站点的公开只读访问；真实模型若以后接入，需要另行确认供应商、模型、单价和独立预算。
7. 真实数据导出/读取方式、字段定义、时间窗口、文章身份绑定及可验证的关注归因能力。

本版不绕过扫码、验证码、权限或平台限制，也不通过模拟网页登录补足未经确认的接口能力。确认上述信息后仍需单独实现并审查真实适配器、权限预检、凭据管理和微信侧回执核验，才能讨论受控接入。

## 部署与回滚步骤（本次不执行）

1. 审查独立分支和测试结果，保留当前 X 发布版本、配置、任务及评论暂停状态；公众号不进入 X 的服务目录、调度单元或数据库。
2. 在独立目录建立 Python 环境，检出审查通过的固定提交，仅使用本项目依赖。复制安全默认配置；保持 `mode=mock`，全部运行/上传/付费开关关闭。
3. 给公众号独立状态目录设置访问权限。运行本地 `status`、示例稿、审核和隔离测试；如需模拟上传，仅在单独测试库、测试配置演练。
4. 本版到此为止：不安装生产服务、不加入 cron/工作流、不创建真实草稿、不公开发布。真实接口接入前先向账号持有人确认必要权限、凭据及白名单。
5. 回滚时停止公众号进程（本版没有后台常驻进程），将公众号配置和代码退回上一个审查提交。先备份独立的 `wechat.sqlite3`、`wechat.sqlite3.mock.sqlite3`、旧版回执库（如有）、持久示例资源和预览文件；恢复与该版本相容的备份。结果不明的操作回执保留用于核对，不靠清空状态来重试。
6. 不回滚或重置 X 的配置/数据库/队列。由于公众号没有接入 X 执行链，公众号撤回不需要改动 X。

状态中的素材和预览仍使用绝对路径；正式运行需固定独立数据路径，并整体备份。新安装包已可从任意工作目录首次运行示例，但不代表旧队列可随意跨机器搬动。迁移后必须重新生成并重新审核，未知上传先核对；不要悄悄改路径以继承旧批准。
