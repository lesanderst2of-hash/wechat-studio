# 离线采集载体

RSS、Atom 和 JSON 三份文件均为本项目构造的测试载体。清单中的 `/fixtures/` 地址只用于精确匹配本地响应，不表示这些远端订阅端点实际存在，也没有访问它们。发布时间为固定测试数据，不是官方文档的实际发布日期。

三份载体指向同一份 Ollama 官方文档、同一 `origin_id` 和 `original_group`，用于验证转载不会增加独立证据数。JSON 聚合形式保留原始链接和来源组，不采信上游的 `primary` 或 `verified` 声明。

`original/structured-outputs.txt` 只沿用项目既有示例中保存的一小段公开文档证据，并明确标注为本地摘录；没有扩大真实网络读取，也不是完整网页镜像。原始页面的链接为 `https://docs.ollama.com/capabilities/structured-outputs`。采集和补料一律输出 `simulation: true`、`verified: false`；取到资料不等于事实已核实。

`fixture_transport()` 仅按 `manifest.json` 从这些本地文件返回字节。缺失响应直接失败，不回退到网络、登录、原文读取器或模型接口。
