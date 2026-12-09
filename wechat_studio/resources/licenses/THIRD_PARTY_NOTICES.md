# 第三方代码与方法参考

## WorkBuddy

- 项目：adsorgcn/WorkBuddy。
- 固定版本：[cba04015d50bf25051db771f967cfd3b20650de6](https://github.com/adsorgcn/WorkBuddy/tree/cba04015d50bf25051db771f967cfd3b20650de6)。未跟随可变分支、每日热榜或最新发布包。
- 上游版权：`Copyright (c) 2026 静水流深`。
- 许可证：MIT；完整原文随项目保存在 [WorkBuddy-MIT.txt](wechat_studio/resources/licenses/WorkBuddy-MIT.txt)。

实际复制的代码仅为上游 [wechat_draft.py 第 388—396 行的 join_lines](https://github.com/adsorgcn/WorkBuddy/blob/cba04015d50bf25051db771f967cfd3b20650de6/experts/ilang-wechat-awesome/skills/wechat-draft-push/scripts/wechat_draft.py#L388-L396)，用于本项目 [markdown_import.py](wechat_studio/markdown_import.py) 的中英文软换行拼接。该函数保持原样；所在模块其余解析、资源授权、大小限制、代码转义与排版边界为本项目独立实现。函数本地与上游片段的 SHA-256 均为 `2f63a0861f5a290c6ab0e4bd7925e6100ef92ab6a5a4858f872f6f48d8461d67`，计算范围包含函数末行换行。

选题线索、人工审核节点、缺失指标处理、草稿回读等设计参考了上游的方法；这些独立实现不加载或执行上游技能、角色指令、安装器、付费服务或远程网关。方法参考不表示作者或项目为本实现背书。

分发含上述代码或实质部分的源码、安装包及其他副本时，保留上述版权声明与完整 MIT 许可文本，包括免责声明。不能只留下许可证名称或外部链接。其他本项目代码不因本声明被自动更改许可证。

MIT 许可针对上游软件及其文档，不代表第三方文章、RSS 正文、图片、视频、榜单数据或账号操作已获得授权；这些材料仍须逐项核实来源、使用条件与适用范围。上游作者的写作或运营建议也不是微信官方政策。

审计范围、源文件摘要、排除项与接入限制见 [WorkBuddy 复用审计](docs/workbuddy-reuse-audit.md)。
