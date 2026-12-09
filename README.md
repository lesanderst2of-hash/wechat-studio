# wechat-studio

An open-source content studio for WeChat Official Accounts: from topic signals to
reviewed, draft-box-ready articles — with human approval gates at every step.

**Pipeline:** topic discovery → source collection → AI-assisted drafting (with
per-article and daily budget caps) → editorial review → cover art → delivery to the
WeChat draft box through the official WeChat API. Draft-box only, by design:
nothing is ever auto-published.

**Safety-first engineering**

- Credentials are entered interactively (`getpass`) or via environment variables —
  never stored in code or config files; log/report redaction and secret scanning
  are built in (`wechat_studio/safety.py`).
- Mock-first: the whole pipeline runs offline in mock mode, so contributors can
  develop and test without a real WeChat account.
- Receipt gates and read-back verification: every delivery is verified against
  the platform's response before it counts as done.
- 40+ test modules covering the API adapter, token lifecycle, credential
  handling, pipeline, admin panel and deployment scripts; GitHub Actions CI.

**Components**

- `wechat_studio/` — core package: WeChat API client and token management,
  collection/composition pipeline, editorial workflow, control & admin panels.
- `config/` — example connection profiles (no real credentials).
- `deploy/` — systemd units, Cloudflare Tunnel + Access admin deployment.
- `docs/` — integration contracts, validation reports, launch reviews.

## Quick start

```bash
git clone https://github.com/lesanderst2of-hash/wechat-studio.git
cd wechat-studio
python -m venv .venv && source .venv/bin/activate
pip install -e .
cp config/wechat.connection.example.json config/wechat.connection.json
python -m wechat_studio --help   # runs in mock mode by default
```

## 中文说明

微信公众号内容工作台：从选题信号、素材采集、AI 辅助写作（带单篇与每日预算上限）、
人工审核到封面生成，最终通过微信官方 API 把成稿送进公众号草稿箱。全程只进草稿箱、
绝不自动发布；凭据只走交互输入或环境变量，代码与配置里不落任何密钥；
默认 mock 模式，无需真实公众号账号即可离线跑通全流程。

License: MIT.
