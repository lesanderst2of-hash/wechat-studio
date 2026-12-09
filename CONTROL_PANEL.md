# 公众号素材控制台

本次新增可运行的桌面/手机自适应控制界面，复用现有 `JustOneClient`，不是静态效果图。
它只控制三平台素材发现，不接管 X，不调用写作模型，也不上传或发布微信公众号文章。

## 启动

需要 Python 3.11+；运行时无新增第三方依赖。在本分支仓库根目录执行：

```sh
# 默认仅允许请求预览、演示、状态读取及导出；不请求供应商
python3 -m wechat_studio.control
```

浏览器打开 `http://127.0.0.1:8787`。停止按 Ctrl+C；端口占用可加 `--port 8788`。
不能双击源码当 HTML 打开。已有 main 尚不含完整开发分支，请先切到本控制台分支。

真实检索需要另行开启服务端权限：

```sh
python3 -m wechat_studio.control --allow-live --max-requests 3
```

在“接口与安全”区域输入自己的 Just One API Token，或通过运行环境注入
`JUSTONEAPI_TOKEN`。不自动读取 `.env`，不要把密钥写入 GitHub、命令参数或截图。
先仅勾选知乎，点击“真实检索”并确认可能消耗额度，验证一次；再按剩余次数测试另外两家。
“预览请求”和“查看界面演示”不需要 Token；界面演示会明确标注合成数据。

## 已接通的操作

- 关键词、三平台勾选、排序和时间范围；请求预览调用本机 `/api/plan`。
- 真实检索调用本机 `/api/search`，再由既有适配器并发访问供应商；前端不直接访问第三方。
- 平台状态、部分失败保留、素材卡片、按平台筛选、原文链接（仅允许 HTTPS 平台域名）。
- 浏览器导出 JSON；恢复本进程最近一次检索结果，刷新不重复请求供应商。
- 本进程剩余次数、Token 是否由环境配置、是否开放真实检索。没有装饰性的发布/写作按钮。

## 安全和费用边界

服务固定绑定 `127.0.0.1`，不提供公网监听参数。它是受信任、单用户本机工具，
不是多用户登录系统；有本机访问权限的程序仍在信任边界内。**不要通过反向代理或
Cloudflare Tunnel 直接公开**，也不要擅改成 `0.0.0.0`。手机布局已适配，但手机不能
直接连接电脑上的回环地址；远程访问/独立登录/HTTPS 部署不在本轮交付范围。

HTTP Host 白名单、同源 Origin 与 Fetch Metadata 校验、随机页面会话头、JSON 请求体
及大小限制、禁用 CORS、CSP、禁止 iframe、no-store 和无访问日志共同保护本机入口。
来源内容只以 `textContent` 渲染，不执行返回的 HTML；原文链接使用 noopener/noreferrer。
Token 不写入应用文件、浏览器 localStorage/sessionStorage/cookie，也不进入报告；
输入框提交后清空。内存中处理请求并不等于可证明的秘密字节擦除，请使用受信任设备。

所有付费请求均需 `--allow-live` 和每次确认。默认整个**服务进程**最多预留 3 次，
每平台仅第一页，无自动重试或翻页。整批先检查次数；并发批次拒绝，同一请求编号重复提交
返回缓存或运行中状态，不重复请求供应商。刷新页面、更换 Token 不重置次数。
异常/超时后的预留不退回，因为请求可能已经计费。用户手动重启服务会重置内存状态；
这不是每日额度或金额预算，先在供应商后台设置消费限额。进程重启或中断后不能靠本工具
判断此前请求是否收费，不要循环重跑。最近结果和幂等记录都不跨进程持久化。

真实响应映射仍沿用已有 best_effort。未使用真实 Token 验证成功率、正文、时效或账单。
所有素材保持未核实/授权待确认；JSON 导出并不自动导入现有选题或写作队列。

## 验证与限制

```sh
python3 -W error::ResourceWarning -m unittest discover -s tests -p 'test_control.py' -v
```

本轮新增 27 项单元/本机 HTTP 测试全部通过。测试用合成供应商响应，仅允许回环网络。
涵盖既有接口适配器集成、默认零供应商请求、额度、并发、幂等、异常、密钥保护、
Host/Origin/会话头、请求类型/大小/重复 JSON 键、静态资源头和文件路径拒绝。

可选浏览器验证（仅开发测试依赖，不是运行依赖）：

```sh
python3 -m pip install playwright
python3 -m playwright install chromium
PYTHONPATH=. python3 tools/check_control_browser.py
```

可用 `CHROMIUM_PATH` 指定已安装浏览器。截图保存在已忽略的 `reports/control-browser/`。
本轮 10 项 Chromium 交互检查通过：预览、演示、筛选、JSON 下载、390px 手机无横向溢出、
取消付费确认、合成检索部分失败、Token 脱敏、恶意 HTML/链接不执行、刷新恢复、零 JS 错误。

**当前沙盒的管理策略阻止浏览器直接导航到回环端口**，所以浏览器检查使用离线 DOM
和 Python 桥接真实本机 HTTP，第三方响应仍为合成数据。已分别验证 HTTP 路由和浏览器交互，
但没有将此宣称为真实用户浏览器的完整端到端联网验收，也未实测 Safari/手机真机。
没有重跑原项目全部回归测试、真实供应商调用、微信上传、生产部署或 main 合并。
确切验证环境与文件哈希见 `docs/control-validation.json`。

## 技术依据

- Python 官方明确不建议将 `http.server` 直接用于生产：https://docs.python.org/3/library/http.server.html
- 同源、自定义防伪请求头与请求类型限制参照 OWASP：https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html

以上文档于 2026-10-22 核对。它们不是对本实现的独立安全审计或无漏洞保证。
