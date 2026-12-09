"""CLI: dry-run by default; live access requires two explicit flags."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import TextIO

from .justone import JustOneClient, SOURCES, search_plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Just One API 三平台首屏搜索；默认不联网。")
    parser.add_argument("keyword", help="搜索关键词")
    parser.add_argument("--sources", nargs="+", choices=SOURCES, default=list(SOURCES))
    parser.add_argument("--sort", choices=("relevance", "latest", "hot"), default="relevance")
    parser.add_argument("--period", choices=("all", "day", "week", "half_year"), default="all")
    parser.add_argument("--live", action="store_true", help="开启真实 API 调用")
    parser.add_argument("--allow-billable", action="store_true", help="确认请求可能消耗额度/余额")
    parser.add_argument("--prompt-token", action="store_true", help="通过隐藏输入读取 Token，不写入文件")
    parser.add_argument("--include-raw", action="store_true", help="额外保存脱敏后的响应 data，用于本地调试")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--max-requests", type=int, default=3, help="本次运行请求次数上限，默认 3")
    parser.add_argument("--output", type=Path, help="保存 JSON 到新文件；拒绝覆盖已有文件")
    args = parser.parse_args(argv)
    output: TextIO | None = None
    try:
        plans = search_plan(args.keyword, tuple(args.sources), args.sort, args.period)
        if args.live != args.allow_billable:
            raise ValueError("真实调用必须同时指定 --live --allow-billable")
        if args.prompt_token and not args.live:
            raise ValueError("--prompt-token 仅适用于真实调用")
        if args.live:
            token = getpass.getpass("Just One API Token（隐藏输入）: ") if args.prompt_token else os.environ.get("JUSTONEAPI_TOKEN", "")
            client = JustOneClient(token, allow_billable=True, timeout=args.timeout,
                                   max_requests=args.max_requests)
            if not token.strip():
                raise ValueError("请设置 JUSTONEAPI_TOKEN，或添加 --prompt-token；不要将密钥提交到 GitHub")
            if len(plans) > args.max_requests:
                raise ValueError("请求次数上限小于选择的平台数；未发送任何请求")
        if args.output:
            # Fail on unwritable/existing files BEFORE making potentially billable calls.
            args.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            output = os.fdopen(fd, "w", encoding="utf-8")
        if args.live:
            result = client.search(args.keyword, sources=tuple(args.sources), sort=args.sort,
                                   period=args.period, include_raw=args.include_raw)
        else:
            result = {"mode": "dry_run", "requests_sent": 0, "planned_requests": len(plans),
                      "notice": "仅展示请求计划。真实调用需 Token 和 --live --allow-billable。",
                      "requests": plans}
        text = json.dumps(result, ensure_ascii=False, indent=2)
        if output:
            output.write(text + "\n")
            print("JSON 已写入指定的新文件。", file=sys.stderr)
        else:
            print(text)
        return 0 if result.get("ok", True) else 3
    except (ValueError, EOFError) as error:
        # Our validation messages never include input values or tokens.
        print(f"配置错误: {error}", file=sys.stderr)
        return 2
    except OSError:
        print("无法读写输出文件；请检查目录权限，且输出文件必须尚不存在。", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("操作已中断；已发出的请求可能仍消耗额度，请先核对控制台再重试。", file=sys.stderr)
        return 130
    finally:
        if output:
            output.close()


if __name__ == "__main__":
    raise SystemExit(main())
