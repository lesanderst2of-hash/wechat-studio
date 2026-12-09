#!/bin/bash
# Pull the content checkout with a read-only deploy key or fine-grained token.
# This script never commits, deletes article files, or pushes.
set -euo pipefail

REPO="${WECHAT_STUDIO_REPO:-/var/lib/wechat-studio/repo}"
KEY="/etc/wechat-studio/github-deploy-key"
TOKEN="/etc/wechat-studio/github.token"

if [[ ! -d "$REPO/.git" ]]; then
  echo "内容仓库不存在：$REPO 。请先用只读方式克隆一次。" >&2
  exit 1
fi

mode_of() {
  stat -c '%a' "$1"
}

export GIT_TERMINAL_PROMPT=0

if [[ -e "$KEY" ]]; then
  if [[ -L "$KEY" ]]; then
    echo "deploy key 不能是符号链接" >&2
    exit 1
  fi
  if [[ "$(mode_of "$KEY")" != "600" ]]; then
    echo "deploy key 权限必须是 600" >&2
    exit 1
  fi
  GIT_SSH_COMMAND="ssh -i ${KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new" \
    git -C "$REPO" pull --ff-only
elif [[ -e "$TOKEN" ]]; then
  if [[ -L "$TOKEN" ]]; then
    echo "token 文件不能是符号链接" >&2
    exit 1
  fi
  if [[ "$(mode_of "$TOKEN")" != "600" ]]; then
    echo "token 文件权限必须是 600" >&2
    exit 1
  fi
  git -C "$REPO" -c http.extraheader="AUTHORIZATION: bearer $(tr -d '\n' < "$TOKEN")" pull --ff-only
else
  echo "缺少只读 deploy key（$KEY）或 fine-grained token（$TOKEN）" >&2
  exit 1
fi
