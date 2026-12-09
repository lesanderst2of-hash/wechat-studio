# 微信草稿接口模拟契约

本页描述本地 SQLite 模拟模式，CLI 当前仍只允许这种模式。**本轮所有验证均使用模拟传输，没有读取真实凭据、生产部署、真实素材上传或微信草稿创建。**底层新增受保护的 HTTPS/令牌和保守对账接入层，具体状态以 [本轮交付](wechat-draft-integration.md)为准。`https://mmbiz.qpic.cn/mock/...` 只是模拟回执格式，程序不请求这些地址；它不是微信服务器出具的回执。

## 文档核对状态

2026-10-19 尝试读取下列微信官方页面均未成功。这里的端点、请求字段、错误码和分页约定是**待核实的模拟契约**，不是对当前接口规范、账号权限、配额或媒体限制的确认。账号能力未知；不根据个人/企业主体或认证状态推断权限。

- [新增草稿](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html)
- [修改草稿](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html)
- [草稿详情](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_getdraft.html)
- [草稿列表](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_batchget.html)
- [素材管理参考](https://developers.weixin.qq.com/doc/offiaccount/Asset_Management/Adding_Permanent_Assets.html)
- [稳定版调用凭据参考](https://developers.weixin.qq.com/doc/offiaccount/Basic_Information/getStableAccessToken.html)

真实接入前须重新核对文档与该账号后台，补齐 [account-confirmation.md](account-confirmation.md) 的信息。当前没有发布或群发 API，也没有通过模拟网页登录获取权限的路径。

## 两种模拟适配器

默认 `draft_backend: "mock"` 继续使用高层 `MockWechatAdapter`，通过本地操作记录演练幂等与未知结果。新增 `draft_backend: "wechat_api_mock"` 使用 `WechatAPIAdapter` 和注入的 `MockWechatHTTP`，演练请求层、草稿分页与基于内容的核对。两者均要求 `mode: "mock"`，且不会互相冒充对方的历史。

新适配器与原协议保持以下接口：

| 方法 | 输入与结果 |
| --- | --- |
| `upload_media(asset, operation_id)` | 根据 `asset.role` 分流封面/内图；先验证微信范围的授权、文件摘要和受限 PNG 格式，返回模拟素材回执 |
| `create_draft(payload, operation_id)` | 单篇文章，包含标题、摘要、作者、清理后的正文、封面引用与原文链接；返回 `draft_uploaded` 模拟回执 |
| `update_draft(media_id, payload, operation_id)` | 更新明确草稿的第 0 篇文章；更新成功后读取详情核对内容 |
| `find_operation(operation_id)` | 返回 `found`、`absent` 或 `unknown`；不对应任何虚构的微信“按操作 ID 查询”接口 |
| `get_draft(media_id)` | 获取模拟详情，返回正文、回执状态、内容指纹和 `simulation: true` |

另提供 `upload_cover`、`upload_inline_image`、`list_drafts(offset, count)` 与无参数的 `refresh_simulated_token()`。刷新仅使用代码内固定的 `SIMULATION_*` 哨兵，不读取真实 AppID/AppSecret，也不返回令牌给 CLI。令牌过期时立即停止，**不自动刷新后重放写请求**。

`WechatAPIAdapter(journal_path, transport=MockWechatHTTP(server_path))` 的模拟模式中，传输必须是本项目的具体 `MockWechatHTTP` 类型（不接受子类或任意自称模拟的对象），且 `simulation` 必须严格为布尔 `True`；每次请求仍检查这些条件及持久化绑定的模拟服务身份。底层 HTTPS 模式必须另行传入令牌管理器和经确认的账号能力声明，且高层业务工作流拒绝该模式；不能冒充模拟回执。这些检查不代表能够约束任意篡改本地运行代码的行为。

## 请求形状与回执

| 模拟端点 | 本版约定 |
| --- | --- |
| `POST /cgi-bin/material/add_material?type=image` | 封面作为永久图片素材；multipart `media` 部分使用固定文件名 `image.png`，不发送本地路径 |
| `POST /cgi-bin/media/uploadimg` | 正文图片 multipart 上传，模拟响应只提供 URL |
| `POST /cgi-bin/draft/add` | `{"articles": [单篇文章]}` |
| `POST /cgi-bin/draft/update` | `media_id`、`index: 0`、`articles: 单篇文章对象` |
| `POST /cgi-bin/draft/get` | 按 `media_id` 返回 `news_item` |
| `POST /cgi-bin/draft/batchget` | `offset`、`count`、`no_content: 0`，返回总数、条数和分页内容；模拟每页最多 20 条 |
| `POST /cgi-bin/stable_token` | 固定模拟账号/密钥哨兵与模拟有效期，仅测试显式刷新分支 |

这些数值与媒体类型是本地演练约定，**不代表微信目前的线上限制**。标题等文章字段严格限定，正文继续使用 HTML/内联样式白名单；只允许本次授权上传得到的模拟图片 URL。外链图片、脚本、事件属性和凭据内容在请求前拒绝，已有 X 图片授权不能自动沿用。

回执带 `simulation: true`、`receipt_protocol: "wechat_api_mock_v1"` 和原操作输入的 `payload_hash`。封面 `media_id_kind` 为 `wechat_permanent`；内图接口只返回 URL，因此协议中补充的素材 ID 明确标为 **`local_inline_reference`，不是微信返回的永久素材 ID**，不能把它用于封面。草稿状态仅为 `draft_uploaded`，不产生公开发表或群发成功状态。

HTTP 形状模拟会返回例如 `42001`、`40014`、`45009` 等错误，适配层转换成固定错误类型；不把外部 `errmsg` 原文带入日志或回执。请求记录只含方法、端点和字节数，不记录令牌、文章 JSON、图片字节或本地文件名。账号权限等其他拒绝也不会被当作可用能力证明。

写请求成功后仍须读取详情核对。若此时令牌过期、查询失败或返回未找到，写操作保持 `unknown`；这些查询错误不证明刚才的草稿创建失败，不能直接重放创建。

## 幂等与结果不明的核对

客户端操作日志记录操作类型、目标、内容指纹、发送状态、前置草稿快照与回执；同一 `operation_id` 更换输入会被拒绝。模拟服务本身**没有操作 ID 查询或服务端幂等键**，每次真实到达模拟新增端点的请求都可能创建另一份草稿。

新增草稿前保存完整列表/详情快照。结果不明后，适配器重新分页读取列表并取每份详情，连续两轮扫描一致才继续核对；同一模拟服务内，必须恰好有一份内容指纹匹配、且其草稿 ID 不在前置快照里，才记录为找到。正文和作者中不插技术任务标记。

- **零匹配、多份匹配、只有旧草稿匹配、分页不完整、扫描中内容变化**：保持 `unknown`，不能据此重新新增。
- **更新结果不明**：核对明确的目标草稿 ID 与新内容；若更新前已经是相同内容，也不能仅凭当前相同就证明请求执行过。
- **媒体上传结果不明**：本版没有可靠的媒体状态匹配路径，继续保持 `unknown`，不会重传，也不会用草稿查询假造媒体上传结论。
- **操作日志缺失或模拟服务身份变化**：不能把没有本地记录解释为远端不存在；停止或保留未知。不要清库、更换操作 ID 或换后端重试。
- 只有有记录证明尚未发送、或明确失败且没有副作用的模拟结果，才可报告 `absent`；新的写尝试仍受上层次数与预算限制。

内容指纹和前置快照只能辅助判断，不能消除全部歧义。真实微信可能有并发编辑、延迟可见、HTML 规范化、分页变化或字段差异；本地稳定双扫描不证明线上具有一致快照或完整归因。真实传输与真实对账仍须另行实现、验证；无法证明时保留未知，由账号持有人核对，而不是放宽为自动重试。

## 本地运行与验证

以下命令在仓库根目录执行，均是当前 CLI 已有命令。示例配置的上传、付费模型与定时开关全部关闭：

```sh
python3 -m wechat_studio --config config/wechat.api-mock.json --state state/api-demo.sqlite3 demo --output reports/api-demo
python3 -m wechat_studio --config config/wechat.api-mock.json --state state/api-demo.sqlite3 status
python3 -m wechat_studio --config config/wechat.api-mock.json --state state/api-demo.sqlite3 doctor --target wechat-draft
python3 -m unittest tests.test_wechat_api -v
```

`demo` 只准备本地候选和预览，**不会因为选择请求层后端就上传**；`doctor --target wechat-draft` 仍会报告真实接入阻塞，通常返回退出码 `3`。完整模拟上传还需实际查看预览、独立人工审核，并在独立本地测试配置中显式打开 `upload_enabled` 后调用已有 `upload ... --confirm-upload`；这里不自动更改配置，也没有真实上传通道。

已有模拟回执可用 `reconcile ARTICLE_ID` 只读核对远端模拟内容，再更新本地核对记录；它不会新增媒体或草稿。请使用原来的同一 `--config` 和 `--state`，保留状态库、对应的请求日志库与模拟服务库。不要把后端切换当成恢复办法。

现有单元测试覆盖 multipart 两路、创建/更新/详情、跨页读取、重启幂等、未知结果匹配与拒绝、令牌停止/显式模拟刷新、错误响应、内容与素材边界及禁止网络。**这些均是模拟验证，没有真实微信接口、账号权限、排版或运营表现验证。**
