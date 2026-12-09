# 依赖与许可证

运行时仅使用 Python 3.11 及以上标准库，第三方运行依赖为空。SQLite、HTMLParser、TLS、JSON 和草稿链路测试均使用标准库；没有新增运营框架、抓取订阅或收费服务。封面绘制通过 `ctypes` 调用系统里的 `libfreetype`，不安装 Python 字体包。

`wechat_studio/admin` 是单独的后台，草稿命令不会导入它。跑 `tests/test_admin.py` 时才需要 `requirements-admin.txt` 里的 starlette、httpx、PyJWT、cryptography 和 uvicorn。

微信 HTTPS、令牌与回读增强同样仅使用标准库，没有新增安装项或订阅；本轮没有复制新的上游代码/提示词。既有 WorkBuddy 版权与完整 MIT 声明继续随源码及 wheel 保留。

本轮从 WorkBuddy 指定提交选择性复制了九行 `join_lines` 代码，MIT 版权及完整许可随源码和安装包保留；其余为流程参考或独立实现。未安装其 Pillow、PyYAML、浏览器、网关或其他依赖。详见 [复用审计](workbuddy-reuse-audit.md)与[第三方声明](../THIRD_PARTY_NOTICES.md)。

Python 标准库随 Python 分发，适用 PSF License；SQLite 公共领域说明以 SQLite 官方为准。新项目没有复制 X 项目代码，采集快照通过普通 JSON 输入，两个项目之间没有包或数据库依赖。

可选构建工具固定为 `setuptools==80.9.0`（MIT 许可证）。直接在源码目录执行 `python3 -m wechat_studio` 无需安装构建工具。首版开发没有安装新依赖；后续上线检查在一次性临时虚拟环境中，从官方 PyPI 安装了这个固定构建版本，实际构建、安装并验证 wheel，未改宿主环境、未增加第三方运行依赖。不要把现有系统中的所有依赖一起安装到本项目。

参考：[Python 许可](https://docs.python.org/3/license.html)、[SQLite 版权](https://sqlite.org/copyright.html)、[setuptools 80.9.0](https://pypi.org/project/setuptools/80.9.0/)。
