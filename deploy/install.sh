#!/bin/bash
# Install the loopback control panel and the draft-box sync cron on Ubuntu 24.04.
# Does not enable in-app scheduling, paid models, or live draft upload.
# The cron pulls a read-only content checkout and uploads drafts. It does not push.
# AppSecret is never written by this script.
set -euo pipefail

SOURCE="$(cd "$(dirname "$0")/.." && pwd)"
PREFIX="${WECHAT_STUDIO_INSTALL_PREFIX:-}"

if [[ -n "$PREFIX" ]]; then
  if [[ "$PREFIX" != /* || "$PREFIX" == "/" ]]; then
    echo "WECHAT_STUDIO_INSTALL_PREFIX 必须是绝对路径，且不能是 /" >&2
    exit 1
  fi
  RUN_HOST=0
else
  if [[ "$(id -u)" -ne 0 ]]; then
    echo "生产安装请用 root 执行：sudo deploy/install.sh" >&2
    exit 1
  fi
  RUN_HOST=1
fi

path_for() {
  printf '%s%s\n' "$PREFIX" "$1"
}

OPT="$(path_for /opt/wechat-studio)"
DATA="$(path_for /var/lib/wechat-studio)"
CONF="$(path_for /etc/wechat-studio)"
UNIT_DIR="$(path_for /etc/systemd/system)"
CRON_DIR="$(path_for /etc/cron.d)"

case "$OPT" in
  */opt/wechat-studio) ;;
  *)
    echo "拒绝使用意外的代码目录：$OPT" >&2
    exit 1
    ;;
esac

python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'

assert_closed_config() {
  python3 - "$1" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as handle:
    cfg = json.load(handle)
if (cfg.get("mode") != "mock" or cfg.get("schedule_enabled") is not False
        or cfg.get("upload_enabled") is not False or cfg.get("paid_model_enabled") is not False):
    raise SystemExit("配置打开了 mock 以外的模式、定时、上传或付费模型，安装中止")
PY
}

assert_closed_config "$SOURCE/config/wechat.json"
if [[ -f "$CONF/wechat.json" ]]; then
  assert_closed_config "$CONF/wechat.json"
fi

if [[ "$RUN_HOST" -eq 1 ]] && ! id wechat-studio >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /var/lib/wechat-studio \
    --shell /usr/sbin/nologin wechat-studio
fi

install -d -m 0755 "$(dirname "$OPT")" "$(dirname "$DATA")" "$(dirname "$CONF")" "$UNIT_DIR" "$CRON_DIR"
install -d -m 0750 "$DATA" "$DATA/state" "$DATA/reports" "$CONF"

rm -rf "$OPT"
mkdir -p "$OPT"
tar -C "$SOURCE" \
  --exclude .git \
  --exclude state \
  --exclude reports \
  --exclude __pycache__ \
  --exclude '*/__pycache__' \
  --exclude credentials.json \
  --exclude '*.sqlite3' \
  -cf - . | tar -C "$OPT" -xf -

if [[ ! -f "$CONF/wechat.json" ]]; then
  install -m 0644 "$SOURCE/config/wechat.json" "$CONF/wechat.json"
fi
assert_closed_config "$CONF/wechat.json"

install -m 0644 "$SOURCE/deploy/wechat-studio-control.service" \
  "$UNIT_DIR/wechat-studio-control.service"
install -m 0644 "$SOURCE/deploy/wechat-studio-select.cron" \
  "$CRON_DIR/wechat-studio-select"

CRED="$CONF/credentials.json"
ENVFILE="$CONF/daily.env"
if [[ -L "$CRED" ]]; then
  echo "凭据文件不能是符号链接：$CRED" >&2
  exit 1
fi
if [[ -e "$CRED" ]]; then
  chmod 600 "$CRED"
  mode="$(stat -c '%a' "$CRED")"
  if [[ "$mode" != "600" ]]; then
    echo "无法把凭据收紧到 600：$CRED 现在是 $mode" >&2
    exit 1
  fi
else
  echo "未创建凭据文件。真实草稿需要账号持有人自行写入 $CRED（权限 600）。本脚本不生成 AppSecret。"
fi
if [[ -L "$ENVFILE" ]]; then
  echo "环境文件不能是符号链接：$ENVFILE" >&2
  exit 1
fi
if [[ -e "$ENVFILE" ]]; then
  chmod 600 "$ENVFILE"
fi
for secret in "$CONF/github.token" "$CONF/github-deploy-key"; do
  if [[ -L "$secret" ]]; then
    echo "Git 凭据不能是符号链接：$secret" >&2
    exit 1
  fi
  if [[ -e "$secret" ]]; then
    chmod 600 "$secret"
    mode="$(stat -c '%a' "$secret")"
    if [[ "$mode" != "600" ]]; then
      echo "无法把 Git 凭据收紧到 600：$secret 现在是 $mode" >&2
      exit 1
    fi
  fi
done

if [[ -d "$SOURCE/.git" ]]; then
  if [[ -f "$DATA/installed-commit" ]]; then
    cp -p "$DATA/installed-commit" "$DATA/previous-commit"
  fi
  git -C "$SOURCE" rev-parse HEAD > "$DATA/installed-commit"
fi

if [[ "$RUN_HOST" -eq 1 ]]; then
  chown -R wechat-studio:wechat-studio "$DATA"
  chown root:wechat-studio "$CONF"
  chmod 0750 "$CONF"
  chown root:wechat-studio "$CONF/wechat.json"
  chmod 0640 "$CONF/wechat.json"
  if [[ -e "$CRED" ]]; then
    chown wechat-studio:wechat-studio "$CRED"
    chmod 600 "$CRED"
  fi
  if [[ -e "$ENVFILE" ]]; then
    chown wechat-studio:wechat-studio "$ENVFILE"
    chmod 600 "$ENVFILE"
  fi
  for secret in "$CONF/github.token" "$CONF/github-deploy-key"; do
    if [[ -e "$secret" && ! -L "$secret" ]]; then
      chown wechat-studio:wechat-studio "$secret"
      chmod 600 "$secret"
    fi
  done
  if command -v systemctl >/dev/null 2>&1; then
    systemctl daemon-reload
    systemctl enable wechat-studio-control.service
    systemctl restart wechat-studio-control.service
  else
    echo "未找到 systemctl。单元文件已放到 $UNIT_DIR，尚未启用。"
  fi
fi
