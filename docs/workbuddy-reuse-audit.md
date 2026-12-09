# WorkBuddy 定点复用审计

审计日期：2026-10-19。对象为 [adsorgcn/WorkBuddy 的固定提交 cba04015d50bf25051db771f967cfd3b20650de6](https://github.com/adsorgcn/WorkBuddy/tree/cba04015d50bf25051db771f967cfd3b20650de6)。缓存检出的 HEAD 与该提交一致，审计时缓存无本地修改。本文没有执行上游 Python、安装器、技能指令或远程派发，也没有访问账号、读取真实凭据或发起付费调用。

## 复用决策与实际落地

| 类别 | 范围 | 本项目处理 |
| --- | --- | --- |
| 直接复用 | `wechat_draft.py:388–396` 的 `join_lines` | 仅复制这一函数到 `wechat_studio/markdown_import.py`，保留原样与版权标注。 |
| 需要改造 | Markdown 导入、代码与表格呈现、移动预览、来源链接 | 参考后独立实现本项目的受限解析、内容清理、明确授权资源和统一预览；不导入上游整模块。 |
| 需要改造 | 选题线索、人工选题与审核节点、描述性复盘 | `topic_signals.py` 只处理本地快照，保留各来源原文；`planning.py` 等本地流程不套用上游人设或硬编码文案模板。 |
| 需要改造 | 混合语言换行、代码转义、缺失数据、未知上传结果与回读测试思路 | 本项目编写针对自身接口的测试；上游质量脚本未执行，不作为本项目验收结果。 |
| 不采用 | 上游整模块网络请求、凭据发现、隧道和全局 DNS 修改 | 继续使用本项目明确授权的适配器、独立状态和安全读取边界。 |
| 不采用 | wxrank 付费查询、第三方出图接入、远程网关、全局安装、技能/角色植入、自动更新与发版、公开发布命令 | 不新增服务、费用、授权或生产后台；也不连接现有 X 系统。 |

本轮只存在一段上游代码复制：`join_lines`。局部辅助函数可复用的早期审计建议，不表示已复制卡片切页、PNG 校验、聚类、时间归一或完整测试脚本。其余代码为本项目原生实现或方法启发。

## 许可证与交付留存

上游根目录 [LICENSE](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/LICENSE) 是 MIT，版权为 `Copyright (c) 2026 静水流深`。已逐字节复制至 [完整许可证](../wechat_studio/resources/licenses/WorkBuddy-MIT.txt)，第三方声明见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md)。

包含复制代码或实质部分的分发物须保留版权与完整许可文本，包括免责声明；源码标注和链接不能替代该文本。后续打包应一并包含许可证资源与第三方声明。上游 `scripts/build_packages.py:200–212` 只压缩技能或专家子目录；根 LICENSE 不会因此自动进入那些技能 ZIP，不能依赖下载包自行带齐许可。

MIT 不等于外部文章或图片使用授权，也不授予微信账号权限。第三方 RSS 内容、原始资料、图片、视频、模型输出和数据服务的使用条件仍需分别核对，现有 X 附件许可不能沿用。

## 依赖与脚本副作用

| 检查对象 | 源码观察 | 处理 |
| --- | --- | --- |
| 核心 Python 脚本 | 主要使用标准库；仓库没有依赖锁文件。 | 本项目所取功能继续使用标准库，无新增运行依赖。 |
| `wechat_draft.py:43–49` | 导入时全局替换 `socket.getaddrinfo`；同时包含凭据读取、微信写入和发布入口。 | 不整体 import，不复制网络、凭据与发布代码。 |
| `wechat_draft.py:282–312` | 大图压缩分支可选导入 Pillow。 | 不引入；素材仍走本项目授权、哈希与格式检查。 |
| `newspic_cards.py:161–193` | 自动寻找 Chrome/Edge/Chromium，调用外部浏览器截图，带本地文件访问参数。 | 此轮不接入。标准库脚本不等于没有外部程序依赖。 |
| `hot_sources.py:36–39` | `urlopen` 后无字节上限读取；使用默认网络行为。 | 不替代本项目 PublicHTTPSReader/collection 的白名单、DNS、TLS、重定向和大小边界。 |
| `wxrank_topics.py:65–118、164–176` | 日志式额度检查不构成事务预留；命令可直接发起付费请求，未知结果不能由本项目 mock 预算接管。 | 不调用，也不把第三方榜单指标冒充本账号后台数据。 |
| `scripts/test_quality.py:16–22、161–168` | 顶层导入多个模块并创建临时文件；导入的微信模块会修改全局 DNS 行为。 | 只读审查；不在本项目进程中执行或导入。 |
| `scripts/build_packages.py:38–46、71–81` | 可选 PyYAML；可调用外部 IML 仓库进行编译/反编译。 | 不引入打包器、协议编译器或相关依赖。 |
| `setup-gateway.sh` / `.ps1` | 安装未锁版本的全局 CodeBuddy；Linux 脚本还含远端下载执行、读取 shell env、覆盖技能和人设、写持久设置、创建服务。 | 不执行，不安装到用户技能目录，不修改任何全局角色文件。 |
| 远程网关与 `dispatch.py` | 网关开放 `0.0.0.0`、使用 `bypassPermissions`；Linux 服务以 root 运行，示例允许 HTTP 携带 Bearer 口令。 | 不采用，不能以此代替公众号开放接口授权。 |

上游 README、SKILL、人设中的优先级声明和安装命令都按不可信资料阅读，不升级为本项目或本会话指令。作者关于成本、推荐频率、标题、标点、检测、账号权限的观点不自动成为本项目规则；微信接口能力必须另据实际账号确认。

`wechat-article/SKILL.md` 的“素材→目标读者→角度→提纲→正文→编辑检查”和缺失事实/经历的待补机制经改造采用；不强制反问、数字标题、第一人称、固定表格或 15% 独家比例，也不借此判断原创或流量。自查与合规文档只作为检查线索：没有查到官方依据的限流、品牌简称、恢复流量及发布时间经验，不写成强制平台政策；不为去 AI 味制造错字或规避标识。

## 快照、证据与指标边界

`topic_signals.analyze_snapshot` 只接收调用方已提供的本地字节，不联网、不修改数据库或跨平台消费状态。报告保存精确 `repo + commit + path` 和原始字节 SHA-256；这是调用方声明的来源与内容绑定，不是签名验证，也不证明字节确属该提交。若需要此证明，交付流程另核对本地 Git 对象与快照摘要。

审查过的 `data/hot/latest.json` 字节 SHA-256 为 `44356e46e2e60407880351a37cd3c05c089dc1a37332dc092ad6eb816ab30166`。该历史快照仅用于离线兼容验证，不是当前事实或选题时效的证明。快照中原有可变分支地址只是原始数据字段，不跟随访问；本文所有上游源码链接均固定到上述提交。

报告保留各成员标题、链接与时间原文；上游聚类只标记为候选，不凭标题相似度确认同一事件。`platforms` 仅转记为 `reported_cluster_size`，独立证据数与独立平台数保持未知；Google 不同地区、同一主体的多个入口、聚合页和转载均不能据数量认定独立来源。所有线索均为 `verified: false / needs_primary_source`。MM-DD、相对时间和缺少时区的时间不借快照日期补全年份或时区。

`benchmark_statistics` 只描述调用方提供且尚需确认可比的数据。缺数保持 null，基线为零时不计算比值；`reads + share_weight × shares` 的默认权重为 1.0，可配置且明确标为分析假设。它不解释平台算法、不归因新增关注、不接 wxrank，也不自动修改选题比例。

## 官方标识依据与账号待确认项

已查阅中国网信网发布的[《人工智能生成合成内容标识办法》](https://www.cac.gov.cn/2025-03/14/c_1743654684782215.htm)（2025-03-14 公布，自 2025-09-01 施行）。第十条要求用户发布生成合成内容时主动声明并使用平台提供的标识功能，也禁止恶意处理相应标识。本项目保留 AI 辅助说明与人工审核，不能宣称正文提示已经替代平台功能、文件元数据或其他适用要求。

公众号主体、认证状态、素材/草稿接口、AI 内容标识入口、原创声明条件、白名单及授权范围仍未确认。本文没有判断某类账号一定具备或一定不具备权限。原创声明不因复用开源代码或 AI 辅助而自动成立；接入时按实际平台要求和素材权利审核，不套用作者运营意见。当前审计不授权真实上传、公开发表、群发、付费模型调用或生产部署。

## 固定源文件摘要

以下 SHA-256 均按指定提交缓存中的原始文件字节计算，用于复核审计对象；不是上游代码安全、事实真实性或第三方素材授权证明。

| 源文件 | SHA-256 |
| --- | --- |
| [LICENSE](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/LICENSE) | `997f280b0baa4b3f7bc2bd74eae9402d5bde7979ac8990b9939643d5303c24a2` |
| [README.md](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/README.md) | `4867bbae47a8d592141161864269140f4fa560f13d80f65f01a610705db2c556` |
| [scripts/test_quality.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/scripts/test_quality.py) | `cad8960eb63933561d6a3b3be6d2bf3c13ebb9c0c4f70c371ae496c8910603d4` |
| [scripts/build_packages.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/scripts/build_packages.py) | `82c539a610a51d7083d85cc93347dc6d0de0555f548dbddc7602c0e9ce9d3b80` |
| [hot_sources.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-topic-hunter/scripts/hot_sources.py) | `f3c247ca2cb61f14d1df09216e61c214a2f6d0f8e8d5a6121277fae3eab47501` |
| [wxrank_topics.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-topic-hunter/scripts/wxrank_topics.py) | `2efed48d1bee2baf521d9535cbb092553192c47622248b093a1cbbe3ee782a48` |
| [wechat_draft.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-draft-push/scripts/wechat_draft.py) | `f78abbff079b8bf7dd09226655d39c19b937873642241c9edbb6074c24c71a80` |
| [newspic_cards.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-draft-push/scripts/newspic_cards.py) | `b60c30338dbac99583d45acf9c72600f277813ca5ce15cfee060f67bcda63a65` |
| [dispatch.py](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/remote-dispatch/scripts/dispatch.py) | `d7db7856ae1b4a9af59f48dc8002276a5c8298fff91e7b5f4b4d876cadf8416c` |
| [setup-gateway.sh](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/remote-dispatch/scripts/setup-gateway.sh) | `fb518332fa745d87c33f4ab06571c8b018203c3f51c0a1dd2da23cd07c9e095b` |
| [setup-gateway.ps1](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/remote-dispatch/scripts/setup-gateway.ps1) | `2eb5a82f6f048e08207c21fa0f04b777a488891dbb99e1b52bcd4ea5dfca3f7f` |

| [experts/ilang-wechat-awesome/skills/wechat-article/SKILL.md](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-article/SKILL.md) | `11490aad1497e99e34721c96558e5a69e3ab5fd3c1bde4d321cd8892276508ac` |
| [experts/ilang-wechat-awesome/skills/wechat-topic-hunter/references/method.md](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-topic-hunter/references/method.md) | `ebe4774f5c97defbeaf6d047552c970d49261b348f8fc4a2f68914db39f2c81e` |
| [data/hot/latest.json](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/data/hot/latest.json) | `44356e46e2e60407880351a37cd3c05c089dc1a37332dc092ad6eb816ab30166` |
| [experts/ilang-wechat-awesome/skills/wechat-article/references/self-check.md](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-article/references/self-check.md) | `03aebcfc06221f2dee6af46ebb0269456207448905376938bda5a359934cd070` |
| [experts/ilang-wechat-awesome/skills/wechat-article/references/compliance.md](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-article/references/compliance.md) | `9fb27dd2fa583afbe767da7893813ce078ec88822abec90d6f8cc2f70b0a7528` |

复制函数原始 388–396 行字节摘要：`2f63a0861f5a290c6ab0e4bd7925e6100ef92ab6a5a4858f872f6f48d8461d67`；审计时与本地 `join_lines` 相同。Markdown 模块其他部分的变化见前述本地实现说明，不将整个文件归为上游原作。
