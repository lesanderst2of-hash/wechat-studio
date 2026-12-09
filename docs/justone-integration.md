# Just One API：三平台并联检索

## 本次范围

在现有 `wechat_studio` 包内新增 `justone_sources` 子包；基于 PR #3 的
`feat/wechat-draft-live-layer`（`731f52df380a60209ac85f448101fe79838dab3d`）。
沿用 Python 3.11+、标准库和现有包发现配置，无新增运行依赖。

这是可单独运行的**素材发现/接口验收入口**，不是生产内容管线。它不修改现有
`collect-feeds`、`compose`、微信上传、数据库或任何 X 项目状态，也不绕过它们的门禁。
输出 JSON 供本地核查；尚未自动导入选题队列，不能把搜索摘要直接当作已核实证据。

## 核对的接口

2026-10-22 核对供应商官方文档：

| 来源 | 方法及路径 | Token 位置 |
| --- | --- | --- |
| 公众号 | `POST /api/weixin/search-article/v1` | URL 编码表单体 |
| 知乎 | `GET /api/zhihu/search/v1` | 查询参数 |
| 小红书 | `GET /api/xiaohongshu/search-note/v4` | 查询参数 |

固定生产地址为 `https://api.justoneapi.com`。微信公众号的专用文档明确要求
`application/x-www-form-urlencoded`，因此不能套用通用指南的 GET 鉴权方式。

文档：[微信](https://docs.justoneapi.com/zh/api/wechat-official-accounts/article-search-v1)、
[知乎](https://docs.justoneapi.com/zh/api/zhihu/keyword-search-v1)、
[小红书](https://docs.justoneapi.com/zh/api/xiaohongshu-rednote/note-search-v4)、
[使用与错误码](https://docs.justoneapi.com/zh/usage)。

本次未取得可核验的完整响应示例，也没有 Token 进行实测。因此请求契约已核对，
响应字段映射仍为保守的 `best_effort`，不宣称已验证服务可用性、返回数量或正文完整性。
单元测试的数据是明确构造的合成样例，不是真实采集记录。

## 运行

在该分支的仓库根目录执行。默认不读取 Token、不联网、不建立业务数据库：

```sh
python3 -m wechat_studio.justone_sources '人工智能' --sort latest --period week
```

先查看请求计划，再在本机通过隐藏输入进行**单平台、单次**测试：

```sh
python3 -m wechat_studio.justone_sources '人工智能' \
  --sources zhihu --max-requests 1 \
  --live --allow-billable --prompt-token \
  --output reports/justone-zhihu-first.json
```

该命令真实调用供应商，可能消耗免费额度或余额。确认账户权限、价格和 Token 消费限额后，
三平台各请求一页：

```sh
python3 -m wechat_studio.justone_sources '人工智能' \
  --sort latest --period week \
  --live --allow-billable --prompt-token \
  --output reports/justone-three-first.json
```

也可通过运行环境注入 `JUSTONEAPI_TOKEN` 并去掉 `--prompt-token`。
`.env.example` 只是模板，模块**不会自动读取 `.env`**；不要把密钥放进命令参数、提交、PR、截图或日志。
输出文件必须尚不存在；POSIX 下新文件权限为 `0600`。`reports/` 已由原 `.gitignore` 排除。

参数：`--sources wechat zhihu xiaohongshu`；`--sort relevance|latest|hot`；
`--period all|day|week|half_year`；`--timeout 120`；`--max-requests 3`。
平台时间/排序枚举分别转换，不保证三家搜索语义或结果时间完全一致。

## 请求、费用和安全边界

默认只展示计划；真实运行须同时提供 `--live --allow-billable` 和 Token。
一批最多三路并行，每个选中平台仅第一页。默认每个客户端对象最多预留三次请求，
整个批次先检查额度，不够则零请求停止。重复平台自动合并；同一客户端后续调用共用剩余额度。
没有自动重试、翻页、正文补抓、定时任务、模型调用或微信发布。

**请求次数不是金额预算，也不是跨进程/每日上限**。每次重新启动程序都会重置本地次数限制。
本模块不知道账户余额、接口单价或剩余免费次数；`actual_cost` 保持 `null`，
`potentially_billable` 为 `true`，不能把超时当作未计费。并发时其他平台的请求可能已经发出，
一个平台失败不会撤回其他请求。请先在供应商控制台设定 Token 消费上限；不要自动循环重跑。

仅向固定 HTTPS 主机发送请求，验证证书，拒绝重定向，禁用环境代理、HTTP 调试输出和
TLS 密钥日志。网络异常不输出含 Token 的 URL；原始供应商错误文本不进入报告。
业务错误保留状态和业务码，支持无效 Token、限流、配额、权限、余额及 Token 消费上限错误。
默认 socket 超时 120 秒、响应上限 4 MiB；不承诺整批绝对墙钟时限。

## 输出和待验收事项

每个平台独立返回成功/失败。可识别的数据统一保留平台、原始 ID、标题、作者、原链接、
短摘要、原始发布时间、采集时间和去重键；不构造缺失 URL，不把采集时间冒充发布时间。
每平台最多规范化 50 条，超出标记 `truncated`；只按同平台 ID/URL 等身份去重，不因同标题
合并不同作者，也不把多平台转载当成多个独立证据。

所有条目强制 `verified: false`、`primary: false`、`rights_status: unknown`、
`review_status: pending`，并标明外部内容不可信。取得 API 数据不等于取得转载、改编或图片授权。

无法识别结构会标记 `unrecognized`，部分无法映射标记 `partial`，不会伪装成“成功但无结果”。
仅明确空列表标记 `empty`。CLI 退出码：`0` 为计划完成或全部可解析；`2` 为配置/文件错误；
`3` 为平台错误或字段映射需核查；`130` 为用户中断。`0` 也不等于事实或授权已审核。

需要排查返回结构时，加 `--include-raw`，只在本地保存已做已知 Token/敏感字段脱敏的
`provider_data`。这不是完整的个人信息匿名化；不要公开原始响应，不要把 Cookie 等当作公开素材。
得到真实样本后，应逐平台核对字段、时间和原链接，再另行对接已有候选队列，保持证据审核不变。

## 本次验证

```sh
python3 -m unittest discover -s tests -p 'test_justone_sources.py' -v
python3 -W error::ResourceWarning -m unittest discover -s tests -p 'test_justone_sources.py'
```

本次在 Python 3.13.5 下完成 29 项新增离线测试，覆盖请求契约、三路并发、限额、部分失败、
错误码、非 JSON、重复 JSON 键、响应大小、字段映射、去重、密钥脱敏、默认零网络和文件保护。
另做 Python 3.11 语法解析及 CLI 计划模式验证；没有声称测试完整 Python 版本矩阵。
**没有重跑原有整套回归测试，没有进行真实 API 调用、真实费用验收或生产部署。**
