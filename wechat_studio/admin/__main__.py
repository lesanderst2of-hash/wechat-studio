"""Explicit offline provisioning/checks and loopback ASGI serving; never auto-deploy."""
import argparse
from pathlib import Path
import sys


def main(argv=None):
    parser = argparse.ArgumentParser(description='单管理员 Access 后台；真实云登录需部署配置。')
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init-state', help='新建私有数据库和主密钥；拒绝覆盖')
    init.add_argument('--directory', required=True, type=Path)
    sub.add_parser('check', help='只检查本地配置、密钥和状态，不访问 Cloudflare 或供应商')
    serve = sub.add_parser('serve', help='生产 ASGI 服务，仅绑定本机 127.0.0.1')
    serve.add_argument('--port', type=int, default=8788)
    args = parser.parse_args(argv)
    try:
        if args.command == 'init-state':
            from .store import initialize
            initialize(args.directory)
            print('已创建新状态和主密钥。请分别安全备份；不要提交到 GitHub。')
            return 0
        from .server import create_app
        application = create_app()
        if args.command == 'check':
            print('本地配置检查通过。尚未验证域名、Cloudflare 登录或真实素材接口。')
            return 0
        if not 1024 <= args.port <= 65535:
            raise ValueError('invalid port')
        import uvicorn
        uvicorn.run(application, host='127.0.0.1', port=args.port,
                    proxy_headers=False, access_log=False, server_header=False,
                    http='h11', ws='none', log_level='warning',
                    limit_concurrency=16, timeout_keep_alive=5)
        return 0
    except Exception:
        print('启动未通过：检查必填环境、私有状态路径、文件权限和主密钥；不要重建旧数据库。', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
