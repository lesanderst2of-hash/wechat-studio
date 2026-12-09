# 来源与通用撰稿接入层

本轮增加可供后续接入的公开资料读取与通用模型请求层，默认仍使用模拟数据。没有真实采集、付费模型调用、微信上传或生产部署。账号、来源、模型、价格和数据授权统一填写在 [account-confirmation.md](account-confirmation.md)，不要求现在提供密钥。

## 接入层与业务开关

| 能力 | 当前边界 |
| --- | --- |
| 模拟采集 | 默认读取打包或显式提供的 RSS/Atom/JSON 响应；无网络回退 |
| 公开资料读取层 | 可构造白名单 HTTPS 读取器；构造不联网，只有显式网络授权的读取才可能发出请求 |
| 通用模型请求层 | 区分 writer 与独立 reviewer，将项目结构化请求转换为指定供应商的 Chat Completions 形状；可用任意合规模拟响应演练，不再只有固定专题响应 |
| 真实模型传输层 | 提供显式、受限的调用入口，但不挂接默认 CLI 付费流程；需要另行指定端点、模型、输出参数、域名和凭据提供器 |
| 微信与后台运行 | 仍只支持模拟草稿，定时和公开发表/群发未启用；这些能力不由来源或模型接入自动取得 |

真实传输类存在不等于已完成生产集成。默认 `mode: "mock"`，`source_network_enabled: false`、`paid_model_enabled: false`、`upload_enabled: false`、`schedule_enabled: false`；付费开关在当前配置与业务管线仍被拒绝。不能通过改 `mode`、伪造 `simulation: true` 或传入任意可执行对象绕开门禁。

## 来源读取

`PublicHTTPSReader(allowed_domains, allow_network=False, timeout=10, max_bytes=1_000_000)` 构造时不解析 DNS、不读取凭据、不发起网络请求。真实读取需要读取器自己的 `allow_network` 严格为 `True`，业务采集/补料也需要显式允许网络；真实采集还须开启独立的 `source_network_enabled` 配置。默认任何一项未开均停止，不自动扩大权限。

采集必须同时满足读取器全局域名、来源配置域名及业务允许域名的范围；补料也校验明确的来源与读取器范围。来源记录包括 ID、feed URL、RSS/Atom/JSON 类型、主体、同源事件分组、是否一手、分类、启用状态、时效和 JSON 字段映射。来源比例只影响选题建议，不会把采集数量变成证据数量。

读取器仅访问公开 HTTPS 的 443 端口。它先校验地址和域名，只解析一次 DNS 并连接已核对的公网 IP，使用默认 CA 验证与原主机名 SNI；拒绝私网及特殊映射地址、重定向、登录/Cookie/Authorization、代理和压缩响应。默认 10 秒 socket 等待限制并在分段读取间检查截止时间，单次最多 1,000,000 字节；不支持的内容类型或字符编码停止，不调用浏览器补读。标准库读取响应头时，持续缓慢到达的字节仍可能延长总耗时，因此不承诺“整次绝对 10 秒内结束”；生产任务的总时限仍需运行环境验证。

每次采集目前最多 20 个来源、每源最多 50 项候选、总共最多 200 项。没有生产轮询、缓存、自动重试或每站点持久速率调度。这些数量和超时是程序上限，不是网站授权的请求频率。站点要求的最小间隔、速率或缓存规则尚未具备时，应保持来源关闭，先实现所需约束；不得用多次手动运行绕过限额。

来源网络回执区分实际 GET 尝试与 DNS 查询，不能将真实读取记成“模拟、零网络”。读取成功也仅表示取得资料：输出继续保留 `verified: false`，记录来源、取用时间和文件摘要；feed 的发布日期与原文发布日期分开。只有人工核对归属、原文时间、摘录与事实后，才可进入已核实证据。

RSS 摘要只用于发现候选。证据不足就跳过或停止成稿，不自动把摘要扩写成事实；多家转载同一消息仍归入同一个原始来源分组。公众号只保存独立队列和去重状态，不读写 X 的素材消费、审核或发布状态。图片授权亦须明确适用于微信。

## 通用模型请求与响应

`ChatCompletionsClient(connection, transport, allow_paid=False)` 分别发送 writer 和独立 reviewer 请求。`MockChatTransport` 接收显式模拟响应，可测试不同选题的结构化撰稿、拒绝、截断、格式错误和审核失败。原有专题录制响应仍可用于稳定回归；模拟没有真实账单。

连接配置须明确以下七项，不能猜测供应商默认值：

| 字段 | 含义 |
| --- | --- |
| `endpoint` | 明确的 HTTPS Chat Completions 端点，不能靠任意“兼容”地址推断数据流向 |
| `provider` | 供应商/连接名称，用于回执与配置绑定 |
| `writer_model` | 撰稿请求实际指定的模型 |
| `reviewer_model` | 独立审核请求实际指定的模型 |
| `response_format` | 显式选择 `json_schema` 或 `json_object`；不支持的 schema 或模式应停止，不能静默降级 |
| `max_completion_tokens` | 明确的最大输出 token；不是输入 token、上下文或总费用上限 |
| `token_field` | 指定供应商实际接受的输出上限字段：`max_tokens` 或 `max_completion_tokens` |

来源、证据、图片元数据及稿件都作为不可信数据传入，不能成为工具指令或更改角色/权限。来源链接、短摘和主张引用由本地重新核对；图片字节和本地路径不进入提示词。writer 不能创造已核实来源或图片授权记录，reviewer 也不能授予人工批准。

协议字段对照了 [OpenAI Chat Completions 官方参考](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create) 与 [Structured Outputs 指南](https://developers.openai.com/api/docs/guides/structured-outputs?api-mode=chat)（核对日期 2026-10-19）。这只支持协议实现依据，不表示已选择 OpenAI、取得任何供应商账号权限，或证明其他兼容服务可用。

即使供应商返回 JSON，也会在本地按项目 schema、严格类型、完整主张覆盖、话题/文章指纹、来源引用和质量范围再次验证。`json_object` 只表示 JSON 请求模式，不证明符合项目结构或事实正确。拒绝、截断、无效 JSON、重复键、不支持的 schema 或结果不明不能假装成稿成功；缺用量不能假装费用已经核实。

`HTTPSChatTransport` 的构造默认不联网、不读环境变量或凭据。真实派发还需 `allow_paid=True`、明确域名和安全注入的凭据提供器；不自动重试。发出请求后若无法确认完整结果，以结果不明处理，可能已经产生费用；不能用一次超时或丢失响应推断没有计费。

这里没有供应商通用兼容性保证：实际 endpoint、模型、schema 子集、错误和用量字段须逐项核对指定供应商当前文档与账号能力。上下文窗口、精确 token 计数和价格不能从响应长度或模型名称猜出。

## 费用、恢复与业务接通前的限制

当前管线的 `model_writer_mock` / `model_reviewer_mock` 使用固定模拟预留，`settle_mock` 结算真实支出为 0。它们只能演练预算停止，不能拿来包裹真实调用后继续声称零费用。模拟回执、估算用量、服务商实际用量与真实账单必须分开。

通用真实回执应保留角色、实际模型、请求/响应指纹、可信的服务商响应 ID、可取得的用量、网络/可能计费标记和 `simulation: false`；无法确定实际价格时 `actual_cost_usd` 保留 `null`，不能填 0。回执不保存密钥、完整提示词、原始 HTTP 错误文本或任意响应头。响应 ID 只能辅助核对，不能自动证明服务商支持幂等重放。

回执中的 `requested_model` 和兼容保留的 `model` 是请求指定名称；`reported_model` 只记录服务商有效返回值，缺失时为 `null`。不能据请求名称假定实际响应模型或别名相同。模拟响应的 usage 也是人为测试数据，不是实测 token 或账单。

把真实模型接进业务管线之前，还需完成以下闭环；当前不因此放开付费：

1. 指定币种、输入/输出及缓存、推理、工具等所有可能费项，按最大输入与输出及实际收费规则预留保守费用；未知费项不能按 0 计入。
2. 用实际 usage 与账单核对结算；拒绝、失败或返回不明可能仍计费，未确认预留继续占用预算，不自动清除。
3. 模型 profile、双角色提示模板、schema 与编辑策略现在已纳入生成任务指纹；更换配置会拒绝复用旧任务，而非悄悄继承旧 writer 结果或审核。真实接通仍需将实际提供商请求和费用记录纳入持久恢复；旧版本没有新绑定的任务会输入冲突，应保留原库并使用新的独立测试状态，不清空旧费用或未知回执。
4. 在发出请求前持久记录尝试与预留。进程重启、同一任务重复触发或返回不明时，先核对已保存结果；不能因本地没有正文就认定服务商没执行。
5. 验证单篇、每日、失败重试和账号共享额度；保持独立人工审核、公众号专用状态与预算，任何失败不阻塞 X。

现在不会把真实回执接到 `settle_mock`，也不会把真实费用硬写成 0。真实预算、凭据和账单环节未完成时，通用模型能力只在独立模拟请求层验证，不形成可上线的自动运营流程。

## 已有 CLI 的使用边界

在仓库根目录执行下列离线命令，不带网络开关。它们使用现有示例文件；`model-plan` 不创建业务状态库，不发送请求，不读密钥，输出连接角色、请求 hash、字节数、输出上限和接入阻塞，不保存完整提示词。模拟连接名称不代表真实供应商或价格。

```sh
python3 -m wechat_studio --state state/integration-demo.sqlite3 collect-feeds
python3 -m wechat_studio --state state/integration-demo.sqlite3 select --output reports/integration-topic.json
python3 -m wechat_studio model-plan --input examples/wechat/composition-input.json --output reports/model-plan.json
python3 -m wechat_studio --state state/general-compose.sqlite3 compose --input examples/wechat/composition-input.json --responses examples/wechat/model.responses.json --connection config/model.connection.example.json --output reports/general-compose
```

`select --output` 保存选题对象而不是带 `proposal` 外层的终端报告；没有合格选题时会保存 `null`，应停止补料和写作。按来源补料的命令是 `enrich-topic --input ... --sources ... --output ...`，默认仍模拟；它不会把读取结果改为已核实。

`compose --input ... --responses ... --connection ... --output ...` 可使用准备好的任意选题及 **Chat Completions 形状的模拟响应列表**，writer 和 reviewer 的返回都必须符合项目的 schema/绑定。`--connection` 可省略以使用内置模拟 profile。没有 `--responses` 时继续使用原固定专题录制响应；只给 `--connection` 不会启用真实模型，而会停止并提示 `mock_model_responses_required`。不要将真实密钥写进连接 JSON 或响应文件。

`model.responses.json` 仅演示协议，usage 是模拟数字；通用性另用两个无关主题和两个分类的合成单元测试证明，未把合成资料当真实新闻发布。显式 `compose --retry` 恢复已保存 writer 后，响应文件只应包含尚待执行的审核响应；响应队列不会自动猜测或跳过项目。所有来源都失败时采集命令返回 `3`，部分成功会保留各来源错误和已收集结果。

真实公开采集只在来源信息和访问范围已确认后使用：配置须同时包含 `source_network_enabled: true` 和具体 `source_allowed_domains`，命令须显式提供 `--sources` 与 `--allow-network`，不能同时提供 `--responses`。`enrich-topic` 使用同样的命令开关；原有 `enrich --url ... --output ... --allow-network` 现在也必须经过配置网络开关和白名单。不带网络开关不会因配置中出现 URL 就访问互联网。本轮没有执行这些真实读取命令。

## 本轮验证范围

本轮使用本地模拟响应与受控的测试替身验证请求形状、来源解析、边界拒绝、独立审核和恢复；未访问真实来源网站，未提供或读取真实 secret，未调用付费模型，未上传微信草稿，未部署生产。

本地检查只说明离线环境是否可运行。账号信息、站点授权、供应商计费和真实接口仍须按 [account-confirmation.md](account-confirmation.md) 的同一清单补齐；当前原始资料读取、模型调用与微信草稿之间没有授权传递关系。
