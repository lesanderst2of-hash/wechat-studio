# Ubuntu 24.04 部署

把素材控制台留在本机回环上长期运行，并用系统 cron 每 10 分钟只读拉取仓库，再把 `articles/` 同步到公众号草稿箱。不发表、不群发、不把控制台绑到公网。程序内的 `schedule_enabled`、`upload_enabled`、`paid_model_enabled` 保持关闭；系统 cron 不是这三个开关。同步任务只在自己的命令行上打开草稿上传，不打开发表，也不推送仓库。

本机 macOS 或直接在仓库目录里运行时，不要设置 `WECHAT_STUDIO_DATA`。未设置时，状态库仍是当前目录下的 `state/wechat.sqlite3`，报告仍在 `reports/`。

## 装到服务器

需要 Python 3.11 或以上，不安装第三方运行依赖。在将要部署的提交上执行：

```sh
sudo deploy/install.sh
```

脚本会：

1. 建立系统用户 `wechat-studio`（登录壳为 `nologin`）。
2. 建立数据目录 `/var/lib/wechat-studio/state` 和 `reports`，属主是该用户。
3. 把代码复制到 `/opt/wechat-studio`（不含 `.git`、本地 `state/`、`reports/` 和任何 `credentials.json`）。
4. 仅当 `/etc/wechat-studio/wechat.json` 还不存在时，放入仓库里的 `config/wechat.json`。该文件必须保持 `mode=mock`，并且定时、上传、付费模型都是 `false`，否则脚本中止。
5. 安装 systemd 单元和每 10 分钟同步草稿的 cron。
6. 若 `/etc/wechat-studio/credentials.json`、`github.token` 或 `github-deploy-key` 已经存在且不是符号链接，把它们收成权限 `600`。脚本不创建这些文件，也不写入 AppSecret 或 Git 凭据。

单元文件是 `deploy/wechat-studio-control.service`。`Restart=always`，工作目录 `/opt/wechat-studio`，环境变量 `WECHAT_STUDIO_DATA=/var/lib/wechat-studio`。启动命令只有：

```sh
/usr/bin/python3 -m wechat_studio.control --port 8787
```

监听地址写死在 `ControlServer` 里，是 `127.0.0.1`。单元里没有监听地址参数，也没有 `--allow-live`、`--live`、凭据路径或 journal。

本机查看：

```sh
ssh -L 8787:127.0.0.1:8787 <user>@<server>
```

然后打开 `http://127.0.0.1:8787`。不要把该端口反代或改成 `0.0.0.0`。控制台的其余限制见 `CONTROL_PANEL.md`。进程重启会清空控制台内存里的检索次数；默认单元没有打开真实检索，重启本身不会去打供应商。

草稿同步是 `/etc/cron.d/wechat-studio-select`：每 10 分钟先执行 `deploy/pull-articles.sh`，再执行 `sync-articles --live --allow-live`。标准输出追加到 `/var/lib/wechat-studio/reports/sync-articles.log`。这一行没有 `--release`、`--confirm-release`，也不会调用 freepublish 或群发。配置文件里的 `upload_enabled` 仍然是 `false`。服务器不删除 `articles/` 里的文件，也不向 GitHub 推送。

`draft_only_auto_approve` 仍只作用于旧的 `daily-drafts` / `flow` 离线成稿命令。仓库文章走 `sync-articles`，不经过那条自动批准。

### 只读拉取

在服务器上单独克隆一份内容仓库，不要放进安装脚本覆盖的代码目录：

```sh
sudo -u wechat-studio git clone git@github.com:lesanderst2of-hash/wechat-content-studio.git /var/lib/wechat-studio/repo
```

HTTPS 克隆也可以。两种只读凭据二选一，都放在 `/etc/wechat-studio`，权限 `600`，属主是 `wechat-studio`。安装脚本不会创建它们；文件如果已经存在，会被收成 `600`。

1. Deploy key：把只读私钥写到 `/etc/wechat-studio/github-deploy-key`。GitHub 上这条 deploy key 不要勾选写入。远程用 `git@github.com:...`。
2. Fine-grained token：只给本仓库 Contents 的只读权限，写到 `/etc/wechat-studio/github.token`，文件内容只有 token 本身。远程用 `https://github.com/...`。不要给 Pull requests、Administration 或其他仓库的权限。

`pull-articles.sh` 只执行 `git pull --ff-only`。它没有提交、删除或推送。凭据不写进 cron、单元或仓库。

核对成功的文章记在 `/var/lib/wechat-studio/uploaded-articles.json`。查看：

```sh
python3 -m wechat_studio list-uploaded-articles --json
```

从仓库删掉已上传文章是仓库侧的事，不由这台服务器执行。已经出现在这份记录里的路径，即使目录还在，也不会再次上传。

封面按标题用系统 FreeType 绘制。服务器需要可显示中文的字体，例如安装 `fonts-droid-fallback` 或 `fonts-wqy-microhei`，也可以用环境变量 `WECHAT_STUDIO_FONT` 指向一个非符号链接的字体文件。

真实草稿如果以后要人工单篇执行，仍是三道分开的门，不能写进控制台单元：

1. `upload` 命令上的 `--live`（缺省仍是模拟上传）。
2. 同一次命令上的 `--allow-live`。
3. `--connection` 指向仓库外的非密钥声明，再加上 `--credentials-file` 或 `--prompt`，以及独立 journal。

`wechat-live` 同样要求 `--allow-live`、连接声明和凭据来源，缺一就在构造网络对象前拒绝。控制台的真实检索是另一道门：进程要另加 `--allow-live`，页面上还要逐次确认。不要用同一个 drop-in 把这些开关并在一起。

凭据文件放在 `/etc/wechat-studio/credentials.json`，不要放进 `/opt/wechat-studio`，也不要放进状态库所在的 `/var/lib/wechat-studio/state`。内容只有 `app_id` 和 `app_secret` 两个字段。写入后执行 `chmod 600`，属主用运行用户。不要把内容发进聊天、仓库、日志或 cron 输出。

## 公众号 IP 白名单怎么换

白名单在微信公众平台里由账号持有人修改，本程序不会替你改。文档里的入口是「设置与开发 → 基本配置」，或开发接口管理里的 IP 白名单；本次没有登录任何公众号，当前后台的菜单文字以持有人看到的为准。

1. 在**将要调用微信接口的那台机器**上查看出口 IPv4。云厂商控制台里的弹性 IP / NAT 出口为准。也可以在那台机器上执行 `curl -4 --max-time 10 https://api.ipify.org`，再和云控制台核对。这里的开发环境没有替目标服务器查过出口地址。
2. 持有人先把新地址加进白名单，旧地址先留着。
3. 用单独的人工命令，在三道门都打开的前提下做一次草稿读取或受控写入，确认新地址可用。
4. 确认之后再删掉旧地址。
5. 换回去时，先把旧地址加回，等旧机器恢复调用，再删除新地址。
6. 机器如果已经不可信，白名单切换不够：在公众平台重置 AppSecret，只在服务器上改 `credentials.json`，再 `chmod 600`。不要把新密钥写进单元、cron 或仓库。

## 回滚

这一版追加 `wc_article_files`，用来记住文章路径和内容哈希，schema 版本仍是 `1`。上传成功且 `draft/get` 核对通过的记录在数据目录的 `uploaded-articles.json`，不复制文章文件。旧代码按 `wc_` 前缀放行，打开带这张表的库不会被拒。回滚代码时保留数据目录，不要清空状态库来“重来”。

1. `sudo systemctl stop wechat-studio-control.service`
2. 把 `/etc/cron.d/wechat-studio-select` 移走或注释掉那一行，避免回滚过程中又跑 `sync-articles`。
3. 整份复制 `/var/lib/wechat-studio`（含 `state/`、`*.sqlite3`、`-wal`、`-shm`、锁文件、`reports/`、`installed-commit`、`previous-commit`）。未知上传回执留在副本里，不要删。
4. `/var/lib/wechat-studio/previous-commit` 是上一次安装记录的提交。在那次提交的检出目录执行 `sudo deploy/install.sh`。脚本会换掉 `/opt/wechat-studio` 的代码，不会删除数据目录里已有文件。已有的 `/etc/wechat-studio/wechat.json` 和凭据文件会留下。
5. `sudo systemctl start wechat-studio-control.service`，确认 `ss -ltnp | grep 8787` 只出现 `127.0.0.1:8787`。
6. 确认无误后再把 cron 文件放回去。
7. 不要动其他项目的数据库。若以后的版本改了表结构，必须同时恢复那次升级前的数据目录备份和对应旧代码，不能只退代码、继续用新库。

停用而不删数据：`sudo systemctl disable --now wechat-studio-control.service`，并移走 cron 文件。
