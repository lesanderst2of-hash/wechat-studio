# PR #3 微信官方契约核对记录

复查日期：2026-10-19。复查起点：`d6a222489e6f27ff4a4334a27754f0d3c61e644f`。**本轮再次尝试读取微信官方文档，但未成功取得正文；不能将官方契约核对标记为完成。** `api_contract_confirmed` 保持 false，真实运行检查继续阻塞。

本页把“代码已有的保守假设”“缺少的官方依据”和“账号持有人必须确认的权限”分开记录。离线模拟只验证程序按给定契约工作，不能证明契约与微信当前实现一致，也不能证明账号有权限。

## 官方来源和获取结果

| 接口/主题 | 官方入口 | 本次结果 |
| --- | --- | --- |
| 稳定令牌 | [旧版 stable token](https://developers.weixin.qq.com/doc/offiaccount/Basic_Information/getStableAccessToken.html)、[新版调用凭据](https://developers.weixin.qq.com/doc/service/api/base/api_getaccesstoken.html) | 网页获取失败，无正文 |
| 新增草稿 | [service](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_add.html)、[旧版](https://developers.weixin.qq.com/doc/offiaccount/Draft_Box/Add_draft.html) | 网页获取失败；隐藏浏览器打开 service 页返回 `ERR_CONNECTION_CLOSED` |
| 更新草稿 | [service](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_update.html) | 网页获取失败，无正文 |
| 草稿详情 | [service](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_getdraft.html)、[subscription 候选入口](https://developers.weixin.qq.com/doc/subscription/api/draftbox/draftmanage/api_draft_get.html) | 网页获取失败，无正文；候选路径本身也未核实有效 |
| 草稿列表 | [service](https://developers.weixin.qq.com/doc/service/api/draftbox/draftmanage/api_draft_batchget.html)、[subscription](https://developers.weixin.qq.com/doc/subscription/api/draftbox/draftmanage/api_draft_batchget.html) | 网页获取失败，无正文 |
| 正文图片 | [新版候选入口](https://developers.weixin.qq.com/doc/service/api/material/permanent/api_uploadimage.html) | 网页获取失败，无正文；候选路径有效性未核实 |
| 永久素材 | [新版候选入口](https://developers.weixin.qq.com/doc/service/api/material/permanent/api_addmaterial.html)、[旧版](https://developers.weixin.qq.com/doc/offiaccount/Asset_Management/Adding_Permanent_Assets.html) | 网页获取失败，无正文 |
| 草稿产品与接口权限 | [产品指南](https://developers.weixin.qq.com/doc/service/guide/product/draft.html)、[权限说明](https://developers.weixin.qq.com/doc/offiaccount/Getting_Started/Explanation_of_interface_privileges.html) | 网页获取失败，无正文 |

另外对三条官方公开文档做了无凭据的只读 HTTPS 获取，TLS 握手以 `UNEXPECTED_EOF` 结束。没有访问 `api.weixin.qq.com`，没有登录后台、使用 Cookie、绕过验证码/权限或安装额外工具。搜索出现的 SDK、博客、转载和镜像未作为契约依据，也未复制其代码或测试响应来伪装官方样本。

以上链接是待核对的官方入口或候选入口，不代表已读到内容或已确认其当前 URL。恢复文档访问后，开发者需记录实际最终 URL、获取时间、文档版本/内容摘要、字段依据和复核人。也可由持有人提供不含密钥和账号隐私的官方文档导出供离线复核；导出材料本身不构成真实调用授权。

## 必须逐项核对的契约矩阵

| 路径（当前实现） | 当前本地约定 | 缺少的官方核对项 | 当前处理 |
| --- | --- | --- | --- |
| `POST /cgi-bin/stable_token` | `grant_type=client_credential`、AppID/Secret、`force_refresh=false`；期望 token 与正整数有效期 | 实际端点/字段、缓存与失效规则、共享刷新影响、有效期、错误码、限额 | 有效期本地保守截断，真实调用关闭，不强制刷新 |
| `POST /cgi-bin/material/add_material?type=image` | multipart 单份基础 PNG、固定 `media` 字段、期望永久 ID，可缺 URL | 适用封面素材类型是否为 image 或其他类型、格式/字节/像素/比例、权限与配额、响应 URL/ID | 不根据第三方资料改 type；保持待核实 |
| `POST /cgi-bin/media/uploadimg` | multipart 基础 PNG，期望正文图片 URL，不伪造永久 ID | 图像格式、各端点的真实大小上限、响应 URL 协议/域名、上传后留存/删除语义 | 与封面共用的 5MB 本地上限不是平台限额；接入前须分开确认 |
| `POST /cgi-bin/draft/add` | 单篇 `articles` 列表；当前 9 个字段；期望 `media_id` | 必填/可选、`article_type` 等当前扩展、封面/作者/摘要规则、内容字符与字节上限、AI 声明字段、错误码 | 未确认的新字段不自动填充；完整回读后才记成功 |
| `POST /cgi-bin/draft/update` | 指定 ID、`index:0`、单篇 `articles` 对象；成功码 0 | 当前请求结构、部分更新语义、多篇稿处理、并发/CAS 能力与拒绝码 | 本地固定已知前置内容基线；无服务端 CAS 保证 |
| `POST /cgi-bin/draft/get` | 期望单条 `news_item`，投影全部现有文章字段 | 可选字段是否缺省、默认值、只读字段、平台重写 HTML/URL/图片的规则 | 缺字段不补空值；不明变化进入 UNKNOWN，保持严格核对 |
| `POST /cgi-bin/draft/batchget` | offset/count/no_content；期望 total/item_count/item；ID 扫描两轮一致 | 字段类型、分页上限/顺序/一致性、no_content 支持及分页重复语义 | 查询有界；不稳定、超限或唯一内容匹配仍不能证明本程序创建 |

其他兼容边界：作者、摘要非空是本地限制；正文目前有 400KB HTML 字节上限，尚未核实平台独立字符限制；媒体仅接受 HTTPS 的指定微信 CDN 域名，若平台返回 HTTP 或其他域名会停止而不是擅自升级/放宽。不得把这些保守设置称为官方平台要求。

## 离线修复与剩余阻塞的责任边界

本轮代码修复、测试和恢复检查见 [PR #3 复查交付](pr3-review.md)。更新重试的版本基线、目标未决写入互斥、TLS 密钥日志保护、撤权检查和 journal 只读诊断均可用合成数据验证；这些修复不依赖账号凭据。

以下仍需开发核对或后续受控验收，不能要求持有人只勾选开关代替：当前官方契约、接口专用媒体规格、可选字段兼容与 AI 标识、真实授权入口及费用衔接、实际 TLS/微信行为、真实草稿和手机端排版。能访问官方正文前，契约状态仍为未核验。

必须由持有人确认的账号、权限、安全渠道、素材使用与实际测试授权统一在 [集中确认清单](account-confirmation.md)，不在文档中索取真实 secret。首次真实验证、部署、付费模型、发表与群发各自需要明确范围，本次均不执行。
