# Cloudflare Access：第一次登录公众号管理后台

适用于本仓库 `feat/access-account-admin`（PR #7）。这是一份**单人、低成本、手动部署的步骤表**，不是自动创建 Cloudflare 资源的脚本。你会在自己的 Cloudflare 面板、自己拥有的域名和自己的运行设备上操作。不要将 Cloudflare Tunnel 凭据、Just One Token、Fernet 主密钥或微信 AppSecret 提交到 GitHub 或粘贴到聊天。

**成本边界**：Cloudflare Access 小型使用的 Free 方案和 Tunnel 可免费使用；域名注册与常驻电脑/服务器可能另外收费。公网自托管应用必须有已经加入 Cloudflare 的有效域名；`trycloudflare.com` 临时 Tunnel 不是这里的登录方案。

## 准备检查

- [ ] 一个 [Cloudflare 账号](https://dash.cloudflare.com/) 和 [Zero Trust](https://one.dash.cloudflare.com/) 团队。
- [ ] 一个在 Cloudflare 中处于 Active 状态的域名（例如 `example.com`），准备使用 `studio.example.com` 子域名。
- [ ] 一台你控制的 Linux 设备，能持续运行 Python 3.11+、`cloudflared`，具备正常互联网访问。不需要开放 8788 入站端口。
- [ ] 一个能接收验证码的**唯一管理员邮箱**，仅在 Cloudflare 策略和本机私有环境文件中填写。

若还没有域名或设备，先完成账号准备，**不要提前发布任何未保护的路由**。

## A. 先在 Cloudflare 创建登录保护

1. 打开 [Cloudflare Zero Trust](https://one.dash.cloudflare.com/)，在 **Access controls > Applications** 点击 **Create new application**，选择 **Self-hosted and private**，添加 **Public hostname**：`studio.example.com`。不要用路径限制；保护整个站点及所有 `/api/*`。
2. 在 Access policy 新建 `Allow`，**Include → Emails → 你的完整邮箱地址**。不要选择 `Everyone`、整个邮箱域名、`Bypass` 或仅仅 `Login Methods: One-time PIN` 作为宽泛的 Include。
3. 登录方法选择 **One-time PIN（邮箱验证码）**。若界面已经默认提供邮件验证码，可以保持；不要允许没有被策略匹配的邮箱访问。建议缩短应用会话有效期。
4. 保存应用。从应用 **Additional settings** 记录 **Application Audience (AUD) Tag**；再到团队设置记录 **Team name**（仅短名称，不是 `.cloudflareaccess.com` 完整域名）。
5. **暂不要建立公开路由**。先启动后端，并检查所有应用配置。

官方参考：
[创建自托管 Access 应用](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/)、
[邮箱一次性验证码](https://developers.cloudflare.com/cloudflare-one/integrations/identity-providers/one-time-pin/)、
[取得 AUD 与 JWT 验证](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)。

## B. 在你自己的 Linux 设备启动受保护后台

在 `feat/access-account-admin` 分支仓库根目录运行（**不**运行旧的 8787 本机公开控制台）：

```sh
git fetch origin
git switch feat/access-account-admin
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-admin.txt
.venv/bin/python -m wechat_studio.admin init-state --directory "$(pwd)/state/admin"
cp deploy/admin.env.example .env.admin
```

用本机编辑器打开 `.env.admin`。依次填写以下字段，不要把值放进 GitHub：
- `STUDIO_PUBLIC_ORIGIN=https://studio.example.com`：换成你真实的管理域名，不加尾部斜杠。
- `STUDIO_CF_TEAM=`：Cloudflare Zero Trust Team name。
- `STUDIO_CF_AUD=`：该 Access 应用的 Audience Tag。
- `STUDIO_ADMIN_EMAIL=`：唯一管理员完整邮箱。
- `STUDIO_STATE_DIR=`：改成 **`$(pwd)/state/admin` 对应的绝对路径**，不要把字符串 `$(pwd)` 原样写进环境文件。
- 保持 `STUDIO_ALLOW_LIVE=0`、`STUDIO_DAILY_REQUEST_LIMIT=3`。

```sh
chmod 600 .env.admin
set -a
. ./.env.admin
set +a
.venv/bin/python -m wechat_studio.admin check
.venv/bin/python -m wechat_studio.admin serve --port 8788
```

`check` 只检查本地配置/数据库，不表示 Cloudflare 登录或真实接口已通过。首次初始化会生成私有 SQLite 与加密主密钥，**必须将它们分别安全备份**。重启后不能通过删库/换密钥来“清零调用历史”。`serve` 只在 `127.0.0.1:8788` 监听；不提供公开端口。SSH、网络防火墙和其他服务保持现有安全策略。

需要 24 小时在线时，改由仓库提供的 `deploy/studio-admin.service` 运行（需要对应的 Linux 用户、目录和安全权限），不要依赖终端一直开着。

## C. 建立 Tunnel，严格绑定已保护应用

1. 在 [Cloudflare Dashboard](https://dash.cloudflare.com/) 进入 **Networking > Tunnels**，**Create Tunnel**。
2. 按面板为你操作系统生成的官方安装步骤，在**同一台运行后台的设备**安装并运行 `cloudflared`。Tunnel token 和本机凭据仅留在该设备。
3. 在 Tunnel 的 **Routes > Add route > Published application**，选择你已由 Access 保护的完整主机名 `studio.example.com`；**Service URL** 必须是 `http://127.0.0.1:8788`。
4. 在该 Published application route 的设置中打开 **Protect with Access**（或等效功能），绑定刚创建的 Access 应用 Team/AUD。需要时将 **HTTP Host Header** 设置为 `studio.example.com`，因为后端验证固定 Host。
5. 检查 Access policy 与 Tunnel 保护已经生效，**然后才正式允许公网解析和使用**。不要把 8788 放开入站，不要改后端为 `0.0.0.0`，不要把旧的 8787 服务接到 Tunnel。

此处使用的是 Cloudflare 面板管理的 Tunnel；**不要同时套用**仓库的本地管理模板 `deploy/cloudflared.admin.example.yml`。如果以后改成本地管理 Tunnel，必须保持该模板中 `originRequest.access.required: true`、Team/AUD、Host 和 `404` 兜底一致。

官方参考：
[Cloudflare Tunnel 官方启动步骤](https://developers.cloudflare.com/tunnel/get-started/)、
[Protect with Access](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#access)。

## D. 不花 API 费用的首次验收

保持 `STUDIO_ALLOW_LIVE=0`。

- [ ] 用浏览器无痕窗口打开 `https://studio.example.com`。首先看到 **Cloudflare Access 邮箱登录**，不是后台内容。
- [ ] 用不在 Allow 策略中的邮箱尝试，应**无法得到后台权限**；验证码页面可能给出通用“已发送”提示，不等于真的发送。
- [ ] 用唯一管理员邮箱收取验证码并进入后台，页面显示你的管理员身份；页面、静态资源和 API 都需要有效会话。
- [ ] 检查后台显示尚未开启真实调用、微信未连接；保存 Just One Token 后，页面不会回显完整 Token。
- [ ] 重启后台，验证账号设置和调用历史仍在。**切勿重建状态库或加密主密钥。**
- [ ] 测试退出登录后无法直接返回后台，另测错误域名、无会话及过期会话被拒绝。
- [ ] 最后再根据供应商账号权限、价格和额度，决定是否启用真实检索；首次只测试一个平台一次，不自动重试。

**注意**：目前 PR #7 只完成模拟 JWT、合成上游响应与本地 HTTP 测试，尚未进行你自己的 Cloudflare 邮箱验证码、真机浏览器及公开域名验收。系统自带权限验证不能代替 Access 边缘规则，也不能保证软件经过独立安全审计。

## E. 遇到阻塞怎么办

| 现象 | 优先核查 |
| --- | --- |
| Access 应用创建不了公网域名 | 域名是否已加入 Cloudflare 并 Active |
| 登录后出现 403 | Allow 策略的邮箱、Team、AUD、`STUDIO_ADMIN_EMAIL` 是否完全一致 |
| Access 显示通过但后台不可用 | Tunnel 是否在线；Route 是否转发到 **8788**；Host Header 是否正确 |
| 本地 `check` 失败 | 环境文件的绝对路径、权限、主密钥、状态库和管理员绑定 |
| 登录正常但“真实检索”不可用 | `STUDIO_ALLOW_LIVE` 默认关闭，这是预期；先不要打开付费调用 |

相关完整部署说明：[ADMIN_DEPLOY.md](ADMIN_DEPLOY.md)；云平台、DNS 与数据备份责任由你自己控制。本指导不要求 VPN，也不建议在校园网搭配 VPN。
