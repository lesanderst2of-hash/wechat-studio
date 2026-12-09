# 采集、撰稿与独立审核的离线演练

本页保留上一轮固定专题演练说明。最新版本已增加真实公共 HTTPS 读取层和任意选题的通用模型协议层，默认仍模拟；新命令及精确放行边界以 [source-model-integration.md](source-model-integration.md) 为准。

本轮补齐从候选到待人工确认的可测试流程。数据由本地响应文件提供，撰稿与模型审核使用固定录制响应；没有读取真实模型凭据、发送付费请求、创建真实草稿或部署任务。真实数据采集器和模型供应商传输尚未实现。已有显式 `enrich --allow-network` 仅供允许域名的公开原文读取，本轮没有通过它抓取数据。

## 一条命令运行

在仓库根目录运行：

```sh
python3 -m wechat_studio --config config/wechat.json --state state/pipeline.sqlite3 pipeline-demo --output reports/pipeline
python3 -m wechat_studio --config config/wechat.json --state state/pipeline.sqlite3 status
```

演练解析 RSS、Atom 与 JSON 三种响应，同一文档归并为一个候选；按分类比例选题，读取模拟原始资料，再使用先前核对并记录的官方资料证据包撰稿。写作者和独立审核者分别收到不同角色的结构化请求，之后还要通过规则审核和素材校验，生成手机预览。成功状态为 `awaiting_approval`，不写人工批准记录，也不触发上传。

**补料不等于核实。**模拟读取结果仍为 `verified: false`，它不能直接进入成稿。演练显式使用独立保存的预核对证据 fixture，不把刚读取的资料自动改为已核实；结果中的 `evidence_basis` 写明这个来源。实际事实核验仍须编辑按原文、日期、归属和主张完成，不能只修改布尔值。

录制证据保留 2026-10-19 的核对时间，不会随运行刷新。过期后流程停止，需要实际重新核对。测试中的固定时间只用于复现测试，不改变正常 CLI 的当前时间。

## 分步操作与输入

```sh
python3 -m wechat_studio --config config/wechat.json --state state/separate.sqlite3 collect-feeds
python3 -m wechat_studio --config config/wechat.json --state state/separate.sqlite3 select
python3 -m wechat_studio --config config/wechat.json --state state/separate.sqlite3 compose --input examples/wechat/composition-input.json --output reports/composed
```

`collect-feeds` 默认读取包内的模拟来源与响应。也可同时传 `--sources SOURCE_CONFIG.json --responses RESPONSES.json` 测试自己的响应；响应是 URL 到 `{"body": "原始文本", "content_type": "..."}` 的映射，仍然不会联网。来源配置结构可参考 `wechat_studio/resources/collection/sources.json`。来源配置中的 `/fixtures/` 路径只供演练，不是现实可抓取的订阅地址。

采集支持有界 RSS/Atom/JSON 解析，拒绝 XML 实体/DTD、超限响应、异常日期与不安全 URL；单个来源错误不会清空其他已收集来源。保留来源标识、原始消息与原文 URL、抓取时间、文档摘要和同源组，丢弃 X 的 `used`、`evaluated_at` 与消费状态。三种演练 feed 的日期是解析测试数据，不能当作原文发布日期，原文发布日期未知仍为 `null`。

`compose` 输入必须恰好包含 `topic`、`evidence`、`assets`，示例在 `examples/wechat/composition-input.json`。素材路径相对于输入 JSON 所在目录；禁止绝对路径、越界和软链接，必须有微信适用授权、文件 SHA-256 与支持的 PNG 编码。来源需有可检查的摘录、出处、日期与一手资料属性。

当前 `FixtureCompositionClient` 只录制 Ollama 结构化输出这个选题，严格匹配主题与证据摘要。任意其他题目、篡改证据、拒绝、超时或不完整输出都会停止；不是通用自动写作器，也不会把示例稿套到别的主题。模型形状请求和 JSON schema 已具备，真实供应商仍需另行接入与验证。

## 审核与恢复

写作请求只发送主题、证据与素材元数据，不发送本地素材路径、密钥或工具权限。原始资料始终作为不可信数据隔离于系统规则。返回值须满足严格 JSON 结构，主张要指向真实证据并保留短摘；独立模型审核还会对照候选正文与逐项主张，模型结果不产生人工批准。低相似度、规则命中或自动 verdict 都不构成合规证明。

每日候选上限默认 1。生成任务在调用模拟模型之前原子占用名额，失败任务也占当日名额，手动导入与生成共用公众号自己的上限。内容不变而只更换任务 ID 会复用原任务，不重复调用或扣预算；不同输入生成相同内容则明确返回原候选和预览。

模拟写作预留 0.02 美元、模拟审核预留 0.01 美元；既有导入处理及规则审核分别预留 0.01 与 0.005 美元，合计正常模拟预留 0.045 美元。**这些是故障和限额测试数值，真实账单支出为 0，不能当作模型报价。**单篇、每日上限与每阶段尝试上限沿用独立费用记录；超时等不明尝试仍保守保留旧预留。token 数为字节估算，不是供应商计量。

默认不自动重试失败。明确要恢复模拟失败时：

```sh
python3 -m wechat_studio --config config/wechat.json --state state/separate.sqlite3 compose --input examples/wechat/composition-input.json --output reports/composed --retry
```

恢复保留已完成的写作/模型审核，不重复调用；原有本地准备因预算跳过时会进入受限恢复路径。独立审核拒绝不能通过 `--retry` 绕过，微信上传结果不明也不属于此命令的恢复范围。

## 微信请求层与上线边界

`config/wechat.api-mock.json` 只选择请求层模拟后端，上传、定时与付费开关仍关闭。支持素材 multipart、草稿新增/更新/列表/详情、显式模拟令牌刷新和结果不明核对，详见 [mock-interfaces.md](mock-interfaces.md)。单元测试在临时状态库中显式演练模拟上传，不会连接微信。

真实采集调度、真实模型、凭据提供器、真实微信传输、平台 AI 标识字段、账号权限/配额及微信侧排版尚未验收；不能上线无人值守运行。需要确认的资料见 [account-confirmation.md](account-confirmation.md)。继续保持不开生产服务、不创建真实草稿、不公开发表或群发。
