# WorkBuddy 选择性复用与本轮交付

此分支从 `2d1ebca4bdf3e4010f663bd850c314aeb088bf97` 继续补齐现有公众号项目，分支名为 `feat/workbuddy-selective-reuse`。未另建内容系统，未安装 WorkBuddy，未修改宿主技能、角色或 X 项目。审计固定在 `cba04015d50bf25051db771f967cfd3b20650de6`；可变的 `main` 链接也按这个提交审查。

具体复用清单、依赖风险和源码摘要见 [复用审计](workbuddy-reuse-audit.md)，实际复制范围及许可证见 [第三方声明](../THIRD_PARTY_NOTICES.md)。直接复制仅限九行 `join_lines`，未复制上游人设或完整提示词。完整 MIT 原文和声明随安装包分发。

## 本轮能力

| 部分 | 实现与边界 |
| --- | --- |
| 写作规划 | `planning.py` 生成目标读者、读者问题、文章角度、证据提纲和待补清单。提纲就绪不是事实证明或上传批准。 |
| 通用撰稿 | 既有任意选题请求加入规划；写作和独立审核仍为两次模拟请求。未补齐的事实、经历、数据或引语在调用前停止；改提纲也会改变生成任务绑定。 |
| Markdown 导入 | `markdown_import.py` 的同一解析结果用于正文审核和 HTML 排版，避免检查一份内容却输出另一份。只支持明确列出的语法；原始 HTML 转义，危险 URL、外部图片、坏语法和待补标记停止。 |
| 素材与预览 | `asset:id` 仅引用清单内、具有公众号用途依据且哈希相符的本地 PNG。封面、正文图、摘要和来源显示在离线手机预览。表格可转卡片，但不要求每篇使用。 |
| 热点与对标 | `topic_signals.py` 只审查本地快照；精确重复去重不等于事件聚类。各成员原始标题、链接和时间保留，证据与授权仍未知。描述性统计权重只是可配置假设，不连接 wxrank、不改选题比例。 |
| 草稿回读 | `readback.py` 比较归一化正文及段落、链接、封面、图片顺序与 alt；保留代码空白，容许安全的纯展示样式和实体变化。报告只存摘要、计数和差异原因。 |
| 未知结果 | 保持原始操作哈希绑定；仅草稿操作保存可核对的原始 payload 快照。旧记录没有快照时仅接受原始内容精确匹配。回读不一致或查询失败进入 UNKNOWN，保留历史回执，不能清库盲传。 |
| 提交时内容绑定 | 任何媒体写入前把已核对哈希的正文和图片替换数据冻结在内存；不会在媒体操作之后无校验地重读正文，从而把后来编辑的文字当作已审核稿。 |
| 统一提交路径 | 新排版继续经过原 Workflow 与微信适配接口，没有引入上游上传器。API 形状的本地模拟是接口演练；旧纯模拟后端保留历史兼容，禁止在有上传历史的状态库中切换后端。 |
| 本地 dry-run | `upload ID --dry-run` 重新核对本地审核、预览和素材，输出待提交摘要，不创建适配器，不需要上传开关或人工上传确认，不产生微信写入。 |

没有新增运行依赖；构建版本仍固定 `setuptools==80.9.0`。没有公开发表、群发或 `--reviewed` 放行入口。既有每天最多一篇、分类比例、每篇/每日预算和尝试上限继续由公众号独立配置管理，质量不足就停止。

通用输入检查也会拦截正文、提纲和快照中的嵌入 URL 凭据，包括常见编码后的用户名口令、令牌查询和片段字段；错误仅返回固定代码。它是辅助拦截，不能代替“不读取真实凭据、不将私人资料放入输入”的边界。

## 本地复查

在项目目录运行，或安装本地构建的 wheel 后使用相同命令。以下均不要求账号凭据；示例来源过期时会停止，必须重新核对原文，不能只改时间。

```sh
python3 -m wechat_studio editorial-plan --input examples/wechat/composition-input.json --output reports/editorial-plan.json
python3 -m wechat_studio --state state/workbuddy-compose.sqlite3 compose --input examples/wechat/composition-input.json --plan reports/editorial-plan.json --responses examples/wechat/model.responses.json --output reports/workbuddy-compose
python3 -m wechat_studio --state state/workbuddy-markdown.sqlite3 prepare-markdown --input examples/wechat/workbuddy.article.json --markdown examples/wechat/workbuddy.md --output reports/workbuddy-markdown
python3 -m wechat_studio --state state/workbuddy-markdown.sqlite3 upload wx-workbuddy-markdown --dry-run
python3 -m wechat_studio --state state/workbuddy-markdown.sqlite3 doctor --target local
python3 -m wechat_studio --state state/workbuddy-markdown.sqlite3 doctor --target wechat-draft
```

最后一项预期返回 `3`，列出真实接入阻塞。待补提纲返回 `3`；错误输入返回 `2`。示例停在 `awaiting_approval`，没有批准或真实上传。编辑 `workbuddy.md` 后须重新准备和审核，不能更改已批准文件后复用旧批准。

本轮审核版本已更新，旧人工批准不能自动继承新规则。对尚无任何上传操作历史且正文与预览未变化的旧本地稿，可以运行 `recheck ID` 撤销旧批准并用当前规则复查，再由独立审核者重新批准；已上传或结果未知的稿不能通过此命令重置。

热点快照由使用者在允许范围内自行提供；命令不下载榜单、不自动加入候选或证据。`--commit` 记录声明的来源版本，字节哈希绑定实际输入，但不单独证明输入来自该提交。

```sh
python3 -m wechat_studio hot-signals --input /absolute/path/to/latest.json --commit cba04015d50bf25051db771f967cfd3b20650de6 --output reports/hot-signals.json
```

## 示例与验收证据

- [Markdown 示例稿](../examples/wechat/workbuddy.md)、[证据与媒体清单](../examples/wechat/workbuddy.article.json)、[提纲](../examples/wechat/workbuddy.editorial-plan.json)、[手机预览](../examples/wechat/workbuddy-preview/preview.html)、[资料核对说明](../examples/wechat/workbuddy-example-notes.md)。沿用项目既有 Ollama 专题进行新导入路径验收，未伪称新选题、亲测或模型实测。
- [本轮测试及验证记录](workbuddy-validation.json)、[安装包验证](package-validation.json)。测试数来自本项目运行，不包含上游测试数；历史报告保留原来适用范围。
- 真实验证仅包括：固定提交源码与许可证审查、公开官方资料只读核对、本地构建/安装/命令运行和浏览器本地布局检查。公众号接口、令牌和故障均为本地模拟；没有真实账号验收。

最终本项目 **355 项测试全部通过，0 失败、0 错误、0 跳过**，资源告警按错误处理；Ruff 与补丁格式检查通过。固定构建版本生成的 wheel 已实际安装，从无关目录验证 11 个命令场景，完整 MIT 与复用声明均在包内。Markdown 示例规则统计 1232 字，待人工审核；完整正文、三个来源链接和两张图的 API 回读只在临时本地模拟服务中测试，交付示例自身没有批准或上传。X 本轮仅做架构/运行隔离测试和本地校验副本的受管文件核对，旧的 X 全套结果保留历史身份，不冒充本轮生产核验。

## 剩余风险及账号确认

目前能运行离线工作台，仍不能上线真实草稿或无人值守运营。账号主体、认证、素材/草稿/统计权限、现行官方契约和配额、AI 标识入口、原创声明适用条件均待确认。没有按个人或企业类型推断权限。真实微信传输、凭据管理、白名单、远端一致性及幂等验证仍需开发；输入账号信息不等于已经具备这些能力。

回读 v2 的字号、行高与对比度检查是本项目为防止隐藏正文而选择的保守门禁，不是微信官方媒体或内容规范。无法证明安全的样式变化会被视作不一致，可能需要人工核对；它不能模拟所有客户端主题、布局或浏览器样式。真实草稿接入后仍须验证实际显示，不把归一化哈希相同当作完整合规证明。

来源读取范围、访问与引用授权、频率和持续采集要求、素材微信用途、独立审核责任人也需确认。真实模型还缺供应商与角色版本、数据外发许可、完整单价及费用上界结算。现有规则、引用片段匹配和相似度只做辅助；不能证明整篇事实、标题兑现或版权合规。完整待确认项集中在 [账号、权限和授权清单](account-confirmation.md)，当前无需提供 secret。

真实指标仍按实际可取得的数据保存，缺失为 null；账号净增不分摊到单篇。现有复盘只提建议，不因一两篇高阅读自动调比例。

## 后续部署与回滚步骤

本轮没有部署。这些是账号及授权确认后仍需执行并记录的步骤：

1. 先审查代码与许可证、确认账号/来源/素材/模型各自的范围。真实传输与费用闭环补齐后，在独立环境验证素材、草稿及当前 AI 标识，另行取得真实草稿验证确认。
2. 使用公众号专用运行用户、固定数据目录与独立配置；默认继续关闭定时、付费和上传。不能修改或引用 X 的队列、消费状态、审核、预算及评论开关。
3. 停止公众号进程并确认退出，整体备份主库、对应 mock 或 API journal/server 库、素材、预览及配置；对凭据使用独立安全备份渠道。用一致的备份验证恢复，不能只复制活跃 SQLite 主文件。
4. 安装锁定版本的包，在新独立测试状态执行离线演练、故障恢复、预算与手机排版验收。真实草稿需受控验证和后台回读；未知操作先核对，不重传。通过后才讨论独立调度，公开发表和群发仍不在本版。
5. 回滚时先停公众号进程并完整留存升级后的状态和 UNKNOWN 回执。代码基线为 `2d1ebca4bdf3e4010f663bd850c314aeb088bf97`；回退使用与该版配对的独立数据备份。旧版不具备本轮回读和待补门禁，不能直接继续处理新队列或绕过 UNKNOWN。不能回到上传前快照后重建同稿。

本次 `wc_operations.expected_payload` 是可空的增量列，旧记录不会伪造快照；API 前置快照增加归一化版本前缀，旧非空 raw 快照不自动改造成新证明，无法确定时继续 UNKNOWN。不得通过删除列、日志或回执强行恢复上传。需要恢复的稿件应在保留历史并对账后重新审核。
