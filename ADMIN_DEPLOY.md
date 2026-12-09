# 登录与账号管理：单管理员远程版

**首次部署推荐先阅读 [Cloudflare Access 免费登录快速步骤](CLOUDFLARE_FIRST_LOGIN.md)**：先创建仅允许你本人邮箱的 Access 应用，再把 Tunnel 指向本机 8788，最后验收真实邮箱登录。未完成之前不要公开路由。


本轮在 PR #6 控制台基础上增加可选 `wechat_studio.admin`。原本机命令、Just One
适配器、微信草稿和 X 系统保持不变。远程版使用 Starlette + Uvicorn，不用原
`http.server` 监听公网。代码和本机验证不等于已经配置你的云账号、域名或邮箱登录。

## 当前完成 / 未完成

- 每个页面、静态资源和 API 均验证 Cloudflare Access JWT 的 RS256 签名、固定发行方、
  应用 AUD、有效时间、subject 和唯一管理员邮箱。只传邮箱头不能登录，没有匿名模式。
- 页面提供素材检索、请求预览、平台筛选、JSON 下载、登录身份和退出入口。
- Just One Token 可保存、更新、移除；服务端 Fernet 加密，页面不回显、不放浏览器持久存储。
  保存只表示存储成功，不表示供应商已经认可 Token。
- SQLite 持久保存请求预留、幂等记录和加密结果；重启不清空。全批预留后再请求供应商。
  单机跨进程文件锁防止并行派发；每个 UTC 自然日默认最多 3 次，不是金额预算。
- 未决请求阻止新调用。管理员核对供应商后可确认：不退回次数、不重试、不伪造成功。
- 公众号仅登记备注及 AppID，并明确标为未连接；不收集 AppSecret、微信密码或 Cookie。
  没有微信授权、上传、发布、自动写作、队列导入或定时运行。

**未完成的真实验收**：你的 Cloudflare 应用/OTP 邮件、DNS、Tunnel、服务器常驻、
三平台真实 Token/响应/账单、微信权限和手机浏览器。未创建云资源，未部署公网，
未合并 main；本轮没有重跑原仓库全部回归，也没有浏览器端交互验收。

## 需要你自己账户中的配置

| 配置 | 在哪里取得 | 是否可作为普通配置提供 |
| --- | --- | --- |
| 管理域名，如 `https://studio.your-domain.example` | 你控制的 DNS 域名 | 是 |
| 唯一管理员邮箱 | 你自己接收验证码的邮箱 | 是；不应放公开仓库 |
| Cloudflare Team 名称 | Zero Trust 团队设置 | 是；只要名称，不是完整 URL |
| Access 应用 AUD | Access 应用的 Additional settings | 是；不是 API Token |
| Linux 运行服务器 | 自己的常驻主机/云服务器 | 可说明环境；不要在聊天里发 SSH 私钥/密码 |

Just One Token 在登录后的页面输入。Cloudflare 登录、Tunnel 凭据只在自己的设备/服务器操作。
**不需要在校园网使用 VPN，也不要为了测试而改变已有网络限制。**

## 1. 本地准备（Linux、Python 3.11+）

在本分支仓库根目录执行；以下不会调用真实素材接口：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-admin.txt
.venv/bin/python -m wechat_studio.admin init-state --directory "$(pwd)/state/admin"
cp deploy/admin.env.example .env.admin
```

编辑 `.env.admin` 的五个必填配置，把 `STUDIO_STATE_DIR` 改成刚建立目录的绝对路径。
保持 `STUDIO_ALLOW_LIVE=0`。`.env.*` 和 `state/` 已由原 `.gitignore` 排除。

```sh
set -a
. ./.env.admin
set +a
.venv/bin/python -m wechat_studio.admin check
.venv/bin/python -m wechat_studio.admin serve --port 8788
```

`check` 不访问外网、不调用供应商；首次检查会把新状态库绑定到此管理员和 Access 应用。
它**不验证**邮箱是否收到验证码、域名是否解析、Cloudflare 策略或 API 权限。
`serve` 只监听 `127.0.0.1:8788`。直接打开本机地址会被 Host/登录检查拒绝，这是预期保护，
不是让你绕过认证。不要复制测试文件里的合成 JWT 当真实登录凭据，也不要关闭签名校验。

## 2. Cloudflare Access 与 Tunnel

先在 Cloudflare Zero Trust 创建 **Self-hosted application**，覆盖整个管理域名，
不能只保护首页或某个路径。启用 One-time PIN 邮箱验证，Allow 策略仅包含指定邮箱；
不要用 Everyone、Bypass 或整域名放行。建议短会话，并保护邮箱自身登录。

把应用的 Team 名和 AUD 填入服务配置。Access 在边缘处理邮箱验证码，
应用收到 JWT 后仍独立验证；不会自行伪造/发送验证码，也不只信任代理邮箱头。

在自己的服务器按 Cloudflare 官方流程建立 Tunnel。提供的
`deploy/cloudflared.admin.example.yml` 是**本地管理 Tunnel** 模板：

- ingress 主机名和 `httpHostHeader` 要等于配置的管理域名。
- 来源服务必须是新服务 `http://127.0.0.1:8788`，不能转发旧本机控制台 `8787`。
- 在该 ingress 规则下启用 `access.required: true`，使用同一个 Team/AUD。
- 最后有 `http_status:404` 兜底；Tunnel 凭据文件只在服务器保留，不能提交。
- 若使用控制台管理的 Tunnel，在其对应 Published application route 配置同等的
  Protect with Access 设置，不要混用两种管理方式。

验证 Access 策略已创建后才绑定 DNS/开放访问。不要开放应用端口的公网防火墙入站，
不要使用 Quick Tunnel、临时公开域名或把本程序替换成无鉴权的反向代理。
退出按钮使用 Cloudflare 的 `/cdn-cgi/access/logout`；这不撤销 Just One Token。
Cloudflare 撤销/会话策略仍需真实验收；仅离线验签不能承诺即时撤销被盗 JWT。

## 3. 常驻服务模板

`deploy/studio-admin.service` 提供 systemd 模板。它假设：
项目在 `/opt/wechat-content-studio`，虚拟环境在其中，服务用户为 `wechat-studio`，
环境文件在 `/etc/wechat-studio/admin.env`，私有状态在 `/var/lib/wechat-studio`。
这些是部署约定，不是已经在你的服务器创建了这些目录/用户。

先创建专用无特权系统用户；由该用户初始化状态（目录 0700，文件 0600），
不要拿 root 创建的密钥直接让其他用户读。正确填好环境文件并单独备份状态后，
才安装服务模板并启用。cloudflared 应使用自己的常驻服务及私有凭据文件。

所有操作都应在你的服务器由你授权的管理员执行。此交付没有远程 SSH、云资源创建
或 DNS 写入权限；不会把“提供 service 文件”表述为部署成功。

## 4. 上线验收顺序

1. 保持素材真实调用关闭。无痕打开管理域名，必须先看到 Access 登录；非管理员邮箱不放行。
2. 管理员完成邮箱验证后进入后台，检查显示的身份、今日次数和账号状态。
3. 在服务器入口/完整域名上测试：无 JWT、伪造邮箱头、过期 JWT、错误 AUD、跨站写入
   均拒绝；首页、资源和 `/api/*` 不能被未认证读取。
4. 保存自己的 Just One Token；确认页面只显示已配置，刷新/重启后仍在。
5. 核对供应商的价格、账号权限和 Token 消费上限后，设置 `STUDIO_ALLOW_LIVE=1` 并重启。
   先只选一个平台，确认费用后调用一次；核对返回字段、来源 URL 和供应商账单。
6. 确认历史中保留记录，重启后次数和结果不丢失，再分别测试另外两家。没有成功就保留
   错误记录，不用删库、换请求编号循环调用或把返回摘要当作完整正文。

供应商可能在页面等待结束前仍处理请求。页面断开不触发自动重试；重新登录后点击
刷新记录。若进程异常退出留下 running/unknown，先核对账单，再使用“已核对账单”。
该确认不产生供应商请求，也不代表外部调用成功。

## 数据与边界

- 数据库和主密钥分开文件；Token、公众号登记内容和结果都在库中加密。密钥仍在同一主机，
  这不是 KMS 或独立安全审计；掌握主机/密钥的人仍能解密。生产需保护磁盘、备份和系统用户。
- 禁止丢弃旧数据库来“恢复”。缺库、错密钥、错 owner 或文件权限不符将停止，不自动新建。
  旧本机控制台的内存记录不会自动迁入；其以前的调用仍须从供应商控制台核对。
- 只适用于单管理员、单机本地文件系统，不支持 NFS/共享盘或多服务器配额。
  UTC 日期切换允许新配额；重启、更换 Token 不重置当天预留。
- 没有自动清理历史或密钥轮换 UI。请制定加密备份/保留策略；删除凭据不会销毁旧备份，
  怀疑泄漏时必须在供应商后台撤销密钥。
- 不记录明文凭据、请求 URL 或 HTTP 访问日志；浏览器代码不写 localStorage/sessionStorage。
  无法承诺进程内秘密字节已擦除，也不能控制浏览器扩展或操作系统调试器。
- 默认依赖版本是本轮测试版本，不保证未来无漏洞。首次正式部署前应审查安全公告，
  升级后重跑测试；不要把版本锁定当作安全审计。

## 可复现验证

```sh
.venv/bin/python -m pip install -r requirements-admin-test.txt
.venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -p 'test_admin.py' -v
PYTHONPATH=. .venv/bin/python -W error::ResourceWarning tools/check_admin_http.py
```

本轮 Python 3.13.5：37 项单元/ASGI/状态测试通过；12 项真实回环 HTTP 检查通过。
RSA 验签是真实密码学运算，但私钥/JWKS 和供应商响应均为本机合成样本，
没有真实 Cloudflare OTP、Just One 请求或账单。现有适配器等 4 个测试用基准文件
与 GitHub blob SHA 一致，未修改它们。另通过 Python 3.11 语法解析与 `node --check`。
本环境无可用浏览器二进制，所以未声称新后台已经通过浏览器、手机真机或公网验收。
测试运行使用 `python -S` 和显式站点包路径，避开沙盒启动环境；并非完整安装矩阵测试。

## 官方技术依据（2026-10-22 核对）

- Access JWT 验证：https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/
- Tunnel Access 参数：https://developers.cloudflare.com/api/resources/zero_trust/subresources/tunnels/subresources/cloudflared/subresources/configurations/
- 会话管理：https://developers.cloudflare.com/cloudflare-one/access-controls/access-settings/session-management/
- PyJWT 验证：https://pyjwt.readthedocs.io/en/stable/usage.html
- Fernet：https://cryptography.io/en/latest/fernet/
- Starlette 请求流：https://starlette.dev/requests/
- Uvicorn 设置：https://uvicorn.dev/settings/

只新增可选模块及部署资料，不改变已有微信、模型、X 和人工审核的开关。
