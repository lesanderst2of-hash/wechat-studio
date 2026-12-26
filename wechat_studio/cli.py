"""Local commands, no web server or scheduling daemon."""

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from .adapter import AdapterError
from .config import settings
from .editorial import CHECKLIST
from .feedback import import_feedback, recommendations
from .paths import relocated
from .safety import WorkflowError, atomic_json, load_json, reject_symlink_path, screen_secrets
from .sources import collect_snapshot, fetch_original, select_topic
from .workflow import Workflow

EXIT_BLOCKED = 3


def parser():
    p = argparse.ArgumentParser(description="微信公众号离线草稿工作台（默认模拟）")
    p.add_argument("--config", help="公众号独立配置文件")
    p.add_argument("--state", default=relocated("state/wechat.sqlite3"),
                   help="公众号独立状态库；未设置 WECHAT_STUDIO_DATA 时仍为 state/wechat.sqlite3")
    sub = p.add_subparsers(dest="command", required=True)
    demo = sub.add_parser("demo", help="从可核实官方资料示例生成离线预览")
    demo.add_argument("--output", default=relocated("reports/demo"))
    prep = sub.add_parser("prepare", help="导入结构化草稿，模拟成稿并独立审核")
    prep.add_argument("--input", required=True)
    prep.add_argument("--output", default=relocated("reports/previews"))
    md = sub.add_parser("prepare-markdown", help="将Markdown正文接入现有审核和本地预览，不上传")
    md.add_argument("--input", required=True, help="文章元数据、证据及微信素材授权JSON")
    md.add_argument("--markdown", required=True, help="UTF-8正文，只允许清单中的asset:图片引用")
    md.add_argument("--output", default=relocated("reports/previews"))
    collect = sub.add_parser("collect", help="导入中立素材快照，不修改来源平台的状态")
    collect.add_argument("--input", required=True)
    discovery = sub.add_parser("collect-justone", help="把三平台发现的真实搜索结果导入选题素材池；仅未核实线索，仍需读原文核实")
    discovery.add_argument("--input", required=True, help="justone_sources 真实搜索输出的 JSON")
    chain = sub.add_parser("chain", help="一键串联：导入已有搜索报告→读原文→模拟起稿出候选稿；不再调用外部搜索")
    chain.add_argument("--keyword", help="已停用。保留该参数是为了明确拒绝现场搜索")
    chain.add_argument("--from-report", help="已有的搜索报告 JSON，跳过搜索")
    chain.add_argument("--sources", nargs="+", choices=("wechat", "zhihu", "xiaohongshu"), default=["zhihu"], help="搜索平台，默认仅知乎")
    chain.add_argument("--category", default="ai_tools", help="导入到的选题分类，默认ai_tools")
    chain.add_argument("--output", default=relocated("reports/chain"), help="链路报告与候选稿输出目录")
    chain.add_argument("--responses", help="起稿用的Chat Completions模拟响应列表JSON；不请求真实模型")
    chain.add_argument("--connection", help="起稿用的模型协议配置JSON；无responses时不会启用模型")
    chain.add_argument("--enrich-responses", help="读原文用的URL到模拟响应映射JSON（与enrich-topic同格式）")
    chain.add_argument("--allow-network", action="store_true", help="读原文走真实网络；需配置开启source_network_enabled且域名在白名单内")
    chain.add_argument("--max-attempts", type=int, default=3, help="最多尝试读原文的候选数，默认3")
    chain.add_argument("--cover", help="封面图路径（PNG）；不给则在输出目录生成占位封面，批准前由人工替换")
    flow = sub.add_parser("flow", help="已有热点报告→离线成稿→草稿；发表需显式确认，不群发")
    flow.add_argument("--keyword", help="已停用。保留该参数是为了明确拒绝现场搜索")
    flow.add_argument("--from-report", help="已有的搜索报告 JSON，跳过搜索")
    flow.add_argument("--sources", nargs="+", choices=("wechat", "zhihu", "xiaohongshu"),
                      default=["wechat", "zhihu"], help="搜索平台，默认公众号和知乎")
    flow.add_argument("--sort", choices=("hot", "latest", "relevance"), default="hot")
    flow.add_argument("--period", choices=("day", "week", "half_year", "all"), default="day")
    flow.add_argument("--cite-lead", action="store_true",
                      help="把排名第一的热点摘要当作引用来源；不是独立核实，批准须--ack-manual-flags")
    flow.add_argument("--category", default="ai_tools")
    flow.add_argument("--output", default=relocated("reports/flow"))
    flow.add_argument("--responses", help="Chat Completions 模拟响应；不请求外部模型")
    flow.add_argument("--offline-writer", action="store_true",
                      help="用本地模板按配置字数整理热点摘要；不调用外部模型，也不能代替事实核对")
    flow.add_argument("--connection", help="不含凭据的模型协议配置 JSON；只和 --responses 一起使用")
    flow.add_argument("--cover", help="封面PNG；缺省时按标题绘制封面")
    flow.add_argument("--reviewer", help="人工审核者，须与作者不同")
    flow.add_argument("--confirm-content", action="store_true", help="确认已核对事实、归属、标题和AI标识")
    flow.add_argument("--ack-manual-flags", action="store_true", help="确认已知热点摘要未经独立取原文")
    flow.add_argument("--confirm-upload", action="store_true", help="把已批准稿件上传为草稿")
    flow.add_argument("--release", action="store_true", help="草稿上传成功后发表这一篇；不群发")
    flow.add_argument("--confirm-release", action="store_true", help="确认本次调用发表接口")
    flow.add_argument("--allow-live", action="store_true", help="允许本次真实微信草稿上传和发表")
    flow.add_argument("--wechat-connection", help="微信连接声明JSON，不含密钥")
    flow.add_argument("--credentials-file", help="权限0600的本机微信凭据JSON")
    flow.add_argument("--prompt-wechat", action="store_true", help="隐藏输入读取微信凭据")
    flow.add_argument("--journal", help="真实微信操作日志SQLite")
    daily = sub.add_parser("daily-drafts", help="一次生成多篇并只上传草稿箱；不发表、不群发")
    daily.add_argument("--count", type=int, default=None,
                       help="篇数，缺省用配置里的 daily_candidate_limit")
    daily.add_argument("--keyword", help="已停用。保留该参数是为了明确拒绝现场搜索")
    daily.add_argument("--from-report", help="已有的搜索报告 JSON，跳过搜索")
    daily.add_argument("--sources", nargs="+", choices=("wechat", "zhihu", "xiaohongshu"),
                       default=["wechat", "zhihu"])
    daily.add_argument("--sort", choices=("hot", "latest", "relevance"), default="hot")
    daily.add_argument("--period", choices=("day", "week", "half_year", "all"), default="day")
    daily.add_argument("--category", default="ai_tools")
    daily.add_argument("--output", default=relocated("reports/daily"))
    daily.add_argument("--responses", help="Chat Completions 模拟响应；多篇请用 --offline-writer")
    daily.add_argument("--offline-writer", action="store_true",
                       help="用本地模板整理热点摘要；不调用外部模型")
    daily.add_argument("--connection", help="不含凭据的模型协议配置 JSON；只和 --responses 一起使用")
    daily.add_argument("--upload-live", action="store_true",
                       help="把本批稿件上传到真实草稿箱；必须同时给出--allow-live，不会发表")
    daily.add_argument("--allow-live", action="store_true", help="同意本次真实草稿上传；不打开发表")
    daily.add_argument("--wechat-connection", help="微信连接声明JSON，不含密钥")
    daily.add_argument("--credentials-file", help="权限0600的本机微信凭据JSON")
    daily.add_argument("--prompt-wechat", action="store_true", help="隐藏输入读取微信凭据")
    daily.add_argument("--journal", help="真实微信草稿操作日志SQLite")
    discovery.add_argument("--category", default="ai_tools", help="导入到的选题分类，默认ai_tools")
    feeds = sub.add_parser("collect-feeds", help="采集RSS/Atom/JSON；默认模拟，公开HTTPS需双重开关")
    feeds.add_argument("--sources", help="来源配置JSON，默认使用打包的演练来源")
    feeds.add_argument("--responses", help="URL到模拟响应body/content_type的JSON映射")
    feeds.add_argument("--allow-network", action="store_true", help="显式同意本次公共来源读取，仍需配置开关与域名白名单")
    compose = sub.add_parser("compose", help="按选题和已核实证据模拟撰稿及独立模型审核")
    compose.add_argument("--input", required=True, help="含topic/evidence/assets的JSON")
    compose.add_argument("--output", default=relocated("reports/composed"))
    compose.add_argument("--retry", action="store_true", help="仅重试模拟失败，保留预留与次数")
    compose.add_argument("--responses", help="任意选题的Chat Completions模拟响应列表JSON；不请求真实模型")
    compose.add_argument("--connection", help="不含凭据的模型协议配置JSON；无responses时不会启用模型")
    compose.add_argument("--plan", help="已补齐证据与待补事项的编辑提纲JSON")
    revise = sub.add_parser("revise", help="按审核问题或人工意见修订本系统自有候选稿；使用模拟响应，输出修订稿、变更报告与独立复审")
    revise.add_argument("--input", required=True, help="含article/topic/evidence/instructions的JSON")
    revise.add_argument("--output", default=relocated("reports/revised"))
    revise.add_argument("--responses", help="任意选题的Chat Completions模拟响应列表JSON；不请求真实模型")
    revise.add_argument("--connection", help="不含凭据的模型协议配置JSON；无 responses 时不会启用模型")
    editorial = sub.add_parser("editorial-plan", help="生成读者、角度、证据提纲与待补清单；零调用")
    editorial.add_argument("--input", required=True, help="含topic/evidence/assets的JSON")
    editorial.add_argument("--plan", help="可选的读者、角度和提纲覆盖JSON")
    editorial.add_argument("--output")
    signals = sub.add_parser("hot-signals", help="离线审查热点快照，只输出未核实线索，不自动选题")
    signals.add_argument("--input", required=True)
    signals.add_argument("--commit", default="cba04015d50bf25051db771f967cfd3b20650de6")
    signals.add_argument("--group", action="append", dest="groups")
    signals.add_argument("--output")
    plan = sub.add_parser("model-plan", help="检查通用模型请求与接入阻塞；不联网、不读取凭据")
    plan.add_argument("--input", required=True, help="含topic/evidence/assets的JSON")
    plan.add_argument("--connection", help="不含凭据的模型协议配置JSON")
    plan.add_argument("--output", help="可选保存请求摘要，不含完整提示词")
    wechat = sub.add_parser("wechat-plan", help="检查非敏感微信接入声明及阻塞项；不联网、不读凭据")
    wechat.add_argument("--connection", help="微信连接声明JSON，不允许包含真实密钥或令牌")
    wechat.add_argument("--output")
    connect = sub.add_parser("wechat-connect", help="连接本机凭据提供器并核对账号摘要；不联网、不启用真实上传")
    connect.add_argument("--connection", help="微信连接声明JSON，不允许包含真实密钥或令牌")
    connect.add_argument("--credentials-file", help="仓库与状态目录之外的本机凭据JSON，权限须为0600")
    connect.add_argument("--prompt", action="store_true", help="通过隐藏输入读取凭据，不落盘")
    connect.add_argument("--output", help="可选保存核对摘要，不含凭据值")
    live = sub.add_parser("wechat-live", help="经全部门禁后调用真实微信草稿接口；默认拒绝，无显式开关不构造网络对象")
    live.add_argument("action", choices=("list-drafts", "get-draft", "upload-media",
                                         "create-draft", "update-draft"))
    live.add_argument("--allow-live", action="store_true",
                      help="显式同意本次真实接口调用；缺省时在构造任何网络对象前拒绝")
    live.add_argument("--connection", required=True, help="微信连接声明JSON，不允许包含真实密钥或令牌")
    live.add_argument("--credentials-file", help="仓库与状态目录之外的本机凭据JSON，权限须为0600")
    live.add_argument("--prompt", action="store_true", help="通过隐藏输入读取凭据，不落盘")
    live.add_argument("--journal", help="真实接口独立操作日志SQLite，默认与状态库同目录")
    live.add_argument("--media-id", help="get-draft/update-draft的目标草稿media_id")
    live.add_argument("--input", help="upload-media的素材JSON，或create-draft/update-draft的文章JSON")
    live.add_argument("--operation-id", help="写操作的幂等操作ID")
    live.add_argument("--offset", type=int, default=0)
    live.add_argument("--count", type=int, default=20)
    journal = sub.add_parser("wechat-journal", help="只读核查接口操作日志；不查询远端、不修改上传状态")
    journal.add_argument("--journal", required=True, help="已停写的独立接口journal SQLite文件")
    journal.add_argument("--account-fingerprint", help="可选的预期账号摘要，不接收AppID或密钥")
    journal.add_argument("--output", help="可选保存不含正文/远端ID的诊断摘要")
    original = sub.add_parser("enrich-topic", help="按来源配置补充选题原文；默认模拟，读到不等于核实")
    original.add_argument("--input", required=True, help="select输出的选题JSON")
    original.add_argument("--sources", required=True)
    original.add_argument("--responses", help="URL到本地模拟响应的JSON映射")
    original.add_argument("--allow-network", action="store_true")
    original.add_argument("--output", required=True)
    pipe = sub.add_parser("pipeline-demo", help="运行采集到待人工确认的全离线演练，不上传")
    pipe.add_argument("--output", default=relocated("reports/pipeline-demo"))
    select = sub.add_parser("select", help="按配置比例提出选题，不消费共享素材")
    select.add_argument("--output", help="可选保存选题，供enrich-topic输入")
    enrich = sub.add_parser("enrich", help="显式读取白名单原始资料；读到不等于核实")
    enrich.add_argument("--url", required=True)
    enrich.add_argument("--output", required=True)
    enrich.add_argument("--allow-network", action="store_true")
    sub.add_parser("status")
    doctor = sub.add_parser("doctor", help="只读检查本地运行及真实上线阻塞项")
    doctor.add_argument("--target", choices=("local", "wechat-draft", "automated"),
                        default="local")
    retry = sub.add_parser("retry", help="人工确认后重试允许恢复的离线准备失败")
    retry.add_argument("id")
    retry.add_argument("--output", default=relocated("reports/previews"))
    retry.add_argument("--confirm-retry", action="store_true")
    reconcile = sub.add_parser("reconcile", help="仅核对已有模拟上传回执，不上传或重试写入")
    reconcile.add_argument("id")
    recheck = sub.add_parser("recheck", help="用当前规则复查尚无上传历史的本地稿，并撤销旧人工批准")
    recheck.add_argument("id")
    approve = sub.add_parser("approve", help="审核全部清单并记录人工确认")
    approve.add_argument("id")
    approve.add_argument("--reviewer", required=True)
    approve.add_argument("--confirm-content", action="store_true",
                         help="确认已逐项核查事实、时效、归属、标题、原创组织、图片、AI标识和声明")
    approve.add_argument("--ack-manual-flags", action="store_true")
    upload = sub.add_parser("upload", help="上传草稿：默认仅模拟演练；--live 经全部门禁后走真实接口；需开关及确认")
    upload.add_argument("id")
    upload.add_argument("--confirm-upload", action="store_true")
    upload.add_argument("--dry-run", action="store_true", help="仅检查本地待提交内容，不创建适配器或上传")
    upload.add_argument("--live", action="store_true",
                        help="经全部门禁后调用真实微信草稿接口；缺省仍为模拟上传，--dry-run 时忽略")
    upload.add_argument("--allow-live", action="store_true",
                        help="显式同意本次真实接口调用；缺省时在构造任何网络对象前拒绝")
    upload.add_argument("--connection", help="微信连接声明JSON，不允许包含真实密钥或令牌")
    upload.add_argument("--credentials-file", help="仓库与状态目录之外的本机凭据JSON，权限须为0600")
    upload.add_argument("--prompt", action="store_true", help="通过隐藏输入读取凭据，不落盘")
    upload.add_argument("--journal", help="真实接口独立操作日志SQLite，默认与状态库同目录")
    feedback = sub.add_parser("feedback")
    feedback.add_argument("action", choices=("import", "recommend"))
    feedback.add_argument("--input", help="import 时必填的反馈 JSON；recommend 不接受")
    articles = sub.add_parser("sync-articles", help="扫描 articles/ 并只上传到草稿箱；不发表、不群发、不删除、不推送")
    articles.add_argument("--articles", default="articles", help="文章根目录，每篇一个子目录，内含 index.md")
    articles.add_argument("--update", action="store_true", help="内容哈希变化时调用 draft_update；默认跳过并记 content_changed")
    articles.add_argument("--preview-only", action="store_true", help="只写本地预览 HTML，不上传")
    articles.add_argument("--preview-dir", default=relocated("output/previews"))
    articles.add_argument("--record", help="上传记录 JSON，默认在数据目录 uploaded-articles.json")
    articles.add_argument("--live", action="store_true", help="上传到真实草稿箱；必须同时给出 --allow-live")
    articles.add_argument("--allow-live", action="store_true", help="同意本次真实草稿上传；不打开发表")
    articles.add_argument("--wechat-connection", help="微信连接声明 JSON，不含密钥")
    articles.add_argument("--credentials-file", help="权限 0600 的本机微信凭据 JSON")
    articles.add_argument("--prompt-wechat", action="store_true", help="隐藏输入读取微信凭据")
    articles.add_argument("--journal", help="真实微信草稿操作日志 SQLite")
    one = sub.add_parser("upload-article", help="上传一篇文章目录或其中的 index.md，规则与 sync-articles 相同")
    one.add_argument("--input", required=True, help="文章目录，或该目录下的 index.md")
    one.add_argument("--update", action="store_true")
    one.add_argument("--preview-only", action="store_true")
    one.add_argument("--preview-dir", default=relocated("output/previews"))
    one.add_argument("--record")
    one.add_argument("--live", action="store_true")
    one.add_argument("--allow-live", action="store_true")
    one.add_argument("--wechat-connection")
    one.add_argument("--credentials-file")
    one.add_argument("--prompt-wechat", action="store_true")
    one.add_argument("--journal")
    listed = sub.add_parser("list-uploaded-articles", help="输出数据目录里的上传记录")
    listed.add_argument("--record", help="上传记录 JSON，默认在数据目录 uploaded-articles.json")
    listed.add_argument("--json", action="store_true", help="以 JSON 打印记录")
    return p


def _article_adapter(args):
    from .wechat_api import MockWechatHTTP, WechatAPIAdapter

    state_dir = Path(args.state).resolve().parent
    state_dir.mkdir(parents=True, exist_ok=True)
    if args.live:
        if not args.allow_live:
            raise WorkflowError("draft_upload_live_not_authorized")
        from .credentials import FileCredentialProvider, PromptCredentialProvider
        from .wechat_live import build_live_adapter
        if bool(args.credentials_file) == bool(args.prompt_wechat):
            raise WorkflowError("credential_provider_selection_required")
        if not args.wechat_connection:
            raise WorkflowError("wechat_connection_required")
        journal = Path(args.journal).resolve() if args.journal else (state_dir / "article-sync-api.sqlite3")
        provider = (PromptCredentialProvider() if args.prompt_wechat
                    else FileCredentialProvider(args.credentials_file, forbidden_roots=(state_dir,)))
        capabilities = ["stable_token", "cover_upload", "inline_upload", "draft_create",
                        "draft_read", "draft_list"]
        if args.update:
            capabilities.append("draft_update")
        return build_live_adapter(journal, load_json(args.wechat_connection), provider,
                                  allow_live=True, capabilities=tuple(capabilities))
    return WechatAPIAdapter(state_dir / "article-sync-api.sqlite3",
                            transport=MockWechatHTTP(state_dir / "article-sync-mock.sqlite3"))


def _article_command(args):
    from .article_sync import list_record, record_path_for, sync_articles, upload_article
    from .store import Store

    record = record_path_for(args.state, args.record)
    if args.command == "list-uploaded-articles":
        print(json.dumps(list_record(record), ensure_ascii=False, indent=2))
        return 0
    if args.preview_only and (args.live or args.allow_live):
        raise WorkflowError("preview_only_conflicts_with_live_upload")
    if args.allow_live and not args.live:
        raise WorkflowError("draft_upload_live_not_authorized")
    store = Store(args.state)
    try:
        adapter = None if args.preview_only else _article_adapter(args)
        if args.command == "upload-article":
            result = upload_article(Path(args.input), store=store, adapter=adapter,
                                    record_file=record, preview_dir=args.preview_dir,
                                    update=args.update, preview_only=args.preview_only)
        else:
            result = sync_articles(args.articles, store=store, adapter=adapter,
                                   record_file=record, preview_dir=args.preview_dir,
                                   update=args.update, preview_only=args.preview_only)
    finally:
        store.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if any(item.get("status") == "error" for item in result["articles"]):
        return 2
    return 0


def main(argv=None, clock=None):
    def current_time():
        return clock() if clock is not None else datetime.now(timezone.utc)

    args = parser().parse_args(argv)
    work = None
    try:
        if args.command == "doctor":
            from .readiness import inspect_readiness
            result = inspect_readiness(args.config, args.state, target=args.target)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result["ready"] else EXIT_BLOCKED
        cfg = settings(args.config)
        if args.command == "feedback":
            # --input belongs to import only; recommend used to ignore it
            # silently (even a nonexistent file exited 0), so refuse both
            # mismatches before the state store is created.
            if args.action == "import" and not args.input:
                raise WorkflowError("feedback_input_required")
            if args.action == "recommend" and args.input:
                raise WorkflowError("feedback_input_only_for_import")
        if args.command in {"sync-articles", "upload-article", "list-uploaded-articles"}:
            return _article_command(args)
        if args.command == "wechat-journal":
            from .wechat_journal import inspect_journal
            if args.output:
                source = reject_symlink_path(args.journal).resolve()
                target = reject_symlink_path(args.output).resolve()
                if target in {source, *(Path(str(source) + suffix) for suffix in (
                        ".api.lock", "-wal", "-shm", "-journal"))} or target.exists():
                    raise WorkflowError("journal_output_must_be_new")
            result = inspect_journal(args.journal, expected_account=args.account_fingerprint)
            if args.output:
                atomic_json(args.output, result, overwrite=False)
        elif args.command == "wechat-plan":
            from .wechat_connection import connection_plan
            result = connection_plan(load_json(args.connection) if args.connection else None)
            if args.output:
                atomic_json(args.output, result)
        elif args.command == "wechat-connect":
            from .credentials import (FileCredentialProvider, PromptCredentialProvider,
                                      connect_account)
            if bool(args.credentials_file) == bool(args.prompt):
                raise WorkflowError("credential_provider_selection_required")
            if args.prompt:
                provider, provider_kind = PromptCredentialProvider(), "prompt"
            else:
                state_dir = Path(args.state).resolve().parent
                provider = FileCredentialProvider(args.credentials_file,
                                                  forbidden_roots=(state_dir,))
                provider_kind = "file"
            result = connect_account(load_json(args.connection) if args.connection else None,
                                     provider, provider_kind=provider_kind)
            if args.output:
                atomic_json(args.output, result)
        elif args.command == "wechat-live":
            from .credentials import FileCredentialProvider, PromptCredentialProvider
            from .wechat_live import action_capabilities, build_live_adapter, run_live_action
            if bool(args.credentials_file) == bool(args.prompt):
                raise WorkflowError("credential_provider_selection_required")
            state_dir = Path(args.state).resolve().parent
            journal = Path(args.journal).resolve() if args.journal else (
                state_dir / "wechat-live.sqlite3")
            if args.prompt:
                provider = PromptCredentialProvider()
            else:
                provider = FileCredentialProvider(args.credentials_file,
                                                  forbidden_roots=(state_dir,))
            asset = payload = None
            if args.action == "upload-media":
                asset = load_json(args.input) if args.input else None
            elif args.action in ("create-draft", "update-draft"):
                payload = load_json(args.input) if args.input else None
            adapter = build_live_adapter(
                journal, load_json(args.connection), provider,
                allow_live=args.allow_live,
                capabilities=action_capabilities(args.action, asset))
            result = run_live_action(args.action, adapter, media_id=args.media_id,
                                     asset=asset, payload=payload,
                                     operation_id=args.operation_id,
                                     offset=args.offset, count=args.count)
        elif args.command == "editorial-plan":
            from .planning import build_editorial_plan
            packet = load_json(args.input)
            if not isinstance(packet, dict) or set(packet) != {"topic", "evidence", "assets"}:
                raise WorkflowError("invalid_generation_input")
            result = build_editorial_plan(packet["topic"], packet["evidence"],
                supplied=load_json(args.plan) if args.plan else None, cfg=cfg,
                now=current_time())
            if args.output:
                atomic_json(args.output, result)
        elif args.command == "revise":
            from .composition import FixtureCompositionClient, independent_review
            from .revision import revise_draft
            packet = load_json(args.input)
            if not isinstance(packet, dict) or set(packet) != {"article", "topic", "evidence", "instructions"}:
                raise WorkflowError("invalid_revision_input")
            client = None
            if args.responses:
                from .models import ChatCompletionsClient, DEFAULT_MOCK_CONNECTION, MockChatTransport
                profile = load_json(args.connection) if args.connection else DEFAULT_MOCK_CONNECTION
                client = ChatCompletionsClient(profile, MockChatTransport(load_json(args.responses)))
            elif args.connection:
                raise WorkflowError("mock_model_responses_required")
            client = client or FixtureCompositionClient()
            now = current_time()
            revised = revise_draft(packet["article"], packet["topic"], packet["evidence"],
                                   packet["instructions"], client, cfg=cfg, now=now)
            review = independent_review(revised["article"], packet["topic"], packet["evidence"],
                                        client, cfg=cfg, now=now)
            out = Path(args.output)
            out.mkdir(parents=True, exist_ok=True)
            atomic_json(out / "revised-article.json", revised["article"])
            atomic_json(out / "change-report.json", revised["change_report"])
            atomic_json(out / "review.json", review)
            result = {"id": revised["article"]["id"], "simulation": client.simulation,
                      "base_article_hash": revised["change_report"]["base_article_hash"],
                      "revised_article_hash": revised["change_report"]["revised_article_hash"],
                      "title_candidates": revised["change_report"]["title"]["candidates"],
                      "claims_added": revised["change_report"]["claims"]["added"],
                      "claims_dropped": revised["change_report"]["claims"]["dropped"],
                      "independent_review_passed": review["passed"],
                      "human_review_required": True,
                      "saved": str(out.resolve())}
        elif args.command == "hot-signals":
            from .topic_signals import analyze_snapshot
            raw = read_local_bytes(args.input, 1_000_000)
            result = analyze_snapshot(raw, source_ref={"repo": "https://github.com/adsorgcn/WorkBuddy",
                "commit": args.commit, "path": "data/hot/latest.json"},
                now=current_time(), groups=args.groups)
            if args.output:
                atomic_json(args.output, result)
        elif args.command == "model-plan":
            from .integration import model_plan
            result = model_plan(load_json(args.input), cfg, connection=load_json(args.connection)
                                if args.connection else None, now=current_time())
            if args.output:
                atomic_json(args.output, result)
        elif args.command == "enrich":
            if not args.allow_network:
                raise WorkflowError("explicit_source_read_required")
            if not cfg["source_network_enabled"]:
                raise WorkflowError("source_network_disabled")
            result = fetch_original(args.url, cfg["source_allowed_domains"])
            atomic_json(args.output, result)
            result = {"saved": str(Path(args.output).resolve()), "verified": False,
                      "simulation": False, "network_calls": 1}
        else:
            work = Workflow(args.state, cfg, clock=clock)
            if args.command in ("demo", "prepare", "prepare-markdown"):
                if args.command == "demo":
                    from .demo import demo_resources
                    state_path = Path(args.state).resolve()
                    destination = state_path.parent / (state_path.name + "-demo-resources")
                    with demo_resources(destination) as source:
                        article = load_json(source)
                        result = work.prepare(article, source.parent, args.output)
                else:
                    source = Path(args.input)
                    article = load_json(source)
                    if args.command == "prepare-markdown":
                        try:
                            text = read_local_bytes(args.markdown, 150_000).decode("utf-8")
                        except UnicodeError:
                            raise WorkflowError("markdown_utf8_required") from None
                        screen_secrets(text)
                        if not isinstance(article, dict):
                            raise WorkflowError("invalid_article")
                        article["body_format"] = "markdown"
                        article["sections"] = [{"heading": "", "paragraphs": [text]}]
                    result = work.prepare(article, source.parent, args.output)
                result = {k: result[k] for k in ("id", "state", "reason", "review", "preview")}
                result["simulation"] = True
                result["composition"] = "offline_fixture_import_no_paid_model"
            elif args.command == "retry":
                result = work.retry_prepare(args.id, args.output, confirmed=args.confirm_retry)
                result = {k: result[k] for k in ("id", "state", "reason", "review", "preview")}
            elif args.command == "collect":
                result = collect_snapshot(work.store, load_json(args.input), cfg)
            elif args.command == "collect-justone":
                from .discovery import import_discovery_results
                result = import_discovery_results(work.store, load_json(args.input), cfg,
                                                  category=args.category)
            elif args.command == "chain":
                from .chain import run_chain
                from .collection import MockSourceTransport, fixture_transport
                if args.from_report:
                    report = load_json(args.from_report)
                elif args.keyword:
                    raise WorkflowError("chain_live_search_not_enabled")
                else:
                    raise WorkflowError("chain_keyword_or_report_required")
                if args.allow_network:
                    if not cfg["source_network_enabled"]:
                        raise WorkflowError("source_network_disabled")
                    if args.enrich_responses:
                        raise WorkflowError("explicit_live_source_configuration_required")
                    from .http_reader import PublicHTTPSReader
                    transport = PublicHTTPSReader(cfg["source_allowed_domains"],
                                                  allow_network=True)
                elif args.enrich_responses:
                    supplied = load_json(args.enrich_responses)
                    if not isinstance(supplied, dict):
                        raise WorkflowError("invalid_mock_responses")
                    responses = {}
                    for url, row in supplied.items():
                        if (not isinstance(row, dict) or set(row) != {"body", "content_type"}
                                or not isinstance(row["body"], str)
                                or not isinstance(row["content_type"], str)):
                            raise WorkflowError("invalid_mock_responses")
                        responses[url] = {"body": row["body"].encode(),
                                          "content_type": row["content_type"]}
                    transport = MockSourceTransport(responses)
                else:
                    transport = fixture_transport()
                client = None
                if args.responses:
                    from .models import (ChatCompletionsClient, DEFAULT_MOCK_CONNECTION,
                                         MockChatTransport)
                    profile = load_json(args.connection) if args.connection \
                        else DEFAULT_MOCK_CONNECTION
                    client = ChatCompletionsClient(
                        profile, MockChatTransport(load_json(args.responses)))
                elif args.connection:
                    raise WorkflowError("mock_model_responses_required")
                out_dir = Path(args.output)
                out_dir.mkdir(parents=True, exist_ok=True)
                atomic_json(out_dir / "search-report.json", report)
                result = run_chain(
                    work, report, transport=transport, allow_network=args.allow_network,
                    client=client, output_dir=str(out_dir), cover_path=args.cover,
                    category=args.category, max_enrich_attempts=args.max_attempts)
                atomic_json(out_dir / "chain-result.json", result)
            elif args.command == "flow":
                from .studio_flow import run_studio_flow
                if cfg.get("draft_only_auto_approve") is True and (args.release or args.confirm_release):
                    raise WorkflowError("release_disabled_by_draft_only_policy")
                if args.offline_writer and args.responses:
                    raise WorkflowError("flow_writer_conflict")
                if args.connection and not args.responses:
                    raise WorkflowError("mock_model_responses_required")
                if args.release and not args.confirm_release:
                    raise WorkflowError("release_confirmation_required")
                if args.from_report:
                    report = load_json(args.from_report)
                elif args.keyword:
                    raise WorkflowError("chain_live_search_not_enabled")
                else:
                    raise WorkflowError("chain_keyword_or_report_required")
                client = None
                model_cfg = None
                if args.responses:
                    from .models import ChatCompletionsClient, DEFAULT_MOCK_CONNECTION, MockChatTransport
                    profile = load_json(args.connection) if args.connection else DEFAULT_MOCK_CONNECTION
                    client = ChatCompletionsClient(profile, MockChatTransport(load_json(args.responses)))
                elif args.cite_lead and not args.offline_writer:
                    raise WorkflowError("flow_model_required")
                live_adapter = None
                if args.confirm_upload and args.allow_live:
                    from .credentials import FileCredentialProvider, PromptCredentialProvider
                    from .wechat_live import build_live_adapter
                    if bool(args.credentials_file) == bool(args.prompt_wechat):
                        raise WorkflowError("credential_provider_selection_required")
                    if not args.wechat_connection:
                        raise WorkflowError("wechat_connection_required")
                    state_dir = Path(args.state).resolve().parent
                    journal = Path(args.journal).resolve() if args.journal else (
                        state_dir / "wechat-live.sqlite3")
                    provider = (PromptCredentialProvider() if args.prompt_wechat
                                else FileCredentialProvider(args.credentials_file,
                                                            forbidden_roots=(state_dir,)))
                    live_adapter = build_live_adapter(
                        journal, load_json(args.wechat_connection), provider,
                        allow_live=True,
                        capabilities=("stable_token", "cover_upload", "draft_create",
                                      "draft_read", "draft_list"))
                release_factory = None
                if args.confirm_release and args.allow_live:
                    from .credentials import FileCredentialProvider, PromptCredentialProvider
                    from .draft_release import build_release_client

                    def release_factory():
                        if bool(args.credentials_file) == bool(args.prompt_wechat):
                            raise WorkflowError("credential_provider_selection_required")
                        if not args.wechat_connection:
                            raise WorkflowError("wechat_connection_required")
                        state_dir = Path(args.state).resolve().parent
                        provider = (PromptCredentialProvider() if args.prompt_wechat
                                    else FileCredentialProvider(
                                        args.credentials_file, forbidden_roots=(state_dir,)))
                        return build_release_client(
                            load_json(args.wechat_connection), provider,
                            allow_live=True, confirm=True)
                out_dir = Path(args.output)
                out_dir.mkdir(parents=True, exist_ok=True)
                atomic_json(out_dir / "search-report.json", report)
                result = run_studio_flow(
                    work, report, output_dir=str(out_dir), category=args.category,
                    cite_lead_ok=args.cite_lead, client=client, model_cfg=model_cfg,
                    cover_path=args.cover, reviewer=args.reviewer,
                    confirm_content=args.confirm_content,
                    ack_manual_flags=args.ack_manual_flags,
                    confirm_upload=args.confirm_upload, confirm_release=args.confirm_release,
                    live_adapter=live_adapter, release_factory=release_factory,
                    offline_writer=args.offline_writer)
                atomic_json(out_dir / "flow-result.json", result)
            elif args.command == "daily-drafts":
                from .daily_drafts import run_daily_drafts
                if args.offline_writer and args.responses:
                    raise WorkflowError("flow_writer_conflict")
                if args.connection and not args.responses:
                    raise WorkflowError("mock_model_responses_required")
                if args.upload_live != args.allow_live:
                    raise WorkflowError("draft_upload_live_not_authorized")
                if cfg.get("draft_only_auto_approve") is not True:
                    result = run_daily_drafts(
                        work, None, output_dir=args.output, count=args.count,
                        offline_writer=args.offline_writer)
                else:
                    if args.from_report:
                        report = load_json(args.from_report)
                    elif args.keyword:
                        raise WorkflowError("chain_live_search_not_enabled")
                    else:
                        raise WorkflowError("chain_keyword_or_report_required")
                    client = None
                    model_cfg = None
                    if args.responses:
                        from .models import (ChatCompletionsClient, DEFAULT_MOCK_CONNECTION,
                                             MockChatTransport)
                        profile = load_json(args.connection) if args.connection \
                            else DEFAULT_MOCK_CONNECTION
                        client = ChatCompletionsClient(
                            profile, MockChatTransport(load_json(args.responses)))
                    elif not args.offline_writer:
                        raise WorkflowError("flow_model_required")
                    live_adapter = None
                    if args.upload_live:
                        from .credentials import FileCredentialProvider, PromptCredentialProvider
                        from .wechat_live import build_live_adapter
                        if bool(args.credentials_file) == bool(args.prompt_wechat):
                            raise WorkflowError("credential_provider_selection_required")
                        if not args.wechat_connection:
                            raise WorkflowError("wechat_connection_required")
                        state_dir = Path(args.state).resolve().parent
                        journal = Path(args.journal).resolve() if args.journal else (
                            state_dir / "wechat-live.sqlite3")
                        provider = (PromptCredentialProvider() if args.prompt_wechat
                                    else FileCredentialProvider(
                                        args.credentials_file, forbidden_roots=(state_dir,)))
                        live_adapter = build_live_adapter(
                            journal, load_json(args.wechat_connection), provider,
                            allow_live=True,
                            capabilities=("stable_token", "cover_upload", "draft_create",
                                          "draft_read", "draft_list"))
                    out_dir = Path(args.output)
                    out_dir.mkdir(parents=True, exist_ok=True)
                    atomic_json(out_dir / "search-report.json", report)
                    result = run_daily_drafts(
                        work, report, output_dir=str(out_dir), count=args.count,
                        category=args.category, client=client, model_cfg=model_cfg,
                        offline_writer=args.offline_writer, live_adapter=live_adapter)
            elif args.command == "collect-feeds":
                from .collection import collect_sources, load_fixture_sources
                specs = load_json(args.sources) if args.sources else load_fixture_sources()
                transport = source_transport(cfg, args)
                result = collect_sources(work.store, specs, transport, cfg, now=work.clock(),
                                         allow_network=args.allow_network)
            elif args.command == "enrich-topic":
                from .collection import enrich_topic
                topic, specs = load_json(args.input), load_json(args.sources)
                if not isinstance(topic, dict) or not isinstance(specs, list):
                    raise WorkflowError("invalid_enrichment_request")
                matches = [s for s in specs if isinstance(s, dict) and s.get("id") == topic.get("source_id")]
                if len(matches) != 1:
                    raise WorkflowError("topic_source_mismatch")
                result = enrich_topic(topic, matches[0], source_transport(cfg, args),
                                      now=work.clock(), allow_network=args.allow_network)
                atomic_json(args.output, result)
                result = {"saved": str(Path(args.output).resolve()), "verified": False,
                          "simulation": result["simulation"], "document_sha256": result["document_sha256"],
                          "network_calls": result["network_calls"], "dns_lookups": result["dns_lookups"]}
            elif args.command == "compose":
                from .pipeline import generate_topic
                packet = load_json(args.input)
                if not isinstance(packet, dict) or set(packet) != {"topic", "evidence", "assets"}:
                    raise WorkflowError("invalid_generation_input")
                client = None
                if args.responses:
                    from .models import ChatCompletionsClient, DEFAULT_MOCK_CONNECTION, MockChatTransport
                    profile = load_json(args.connection) if args.connection else DEFAULT_MOCK_CONNECTION
                    client = ChatCompletionsClient(profile, MockChatTransport(load_json(args.responses)))
                elif args.connection:
                    raise WorkflowError("mock_model_responses_required")
                result = generate_topic(work, packet["topic"], packet["evidence"], packet["assets"],
                    Path(args.input).parent, args.output, retry=args.retry, client=client,
                    editorial_plan=load_json(args.plan) if args.plan else None)
            elif args.command == "pipeline-demo":
                result = pipeline_demo(work, args.output)
            elif args.command == "select":
                result = {"proposal": select_topic(work.store, cfg), "automatic_adjustment": False}
                if args.output:
                    atomic_json(args.output, result["proposal"])
            elif args.command == "status":
                result = work.status()
            elif args.command == "reconcile":
                result = work.reconcile(args.id)
            elif args.command == "recheck":
                row = work.recheck(args.id)
                result = {k: row[k] for k in ("id", "state", "review", "approval")}
            elif args.command == "approve":
                result = work.approve(args.id, args.reviewer,
                    {k: args.confirm_content for k in CHECKLIST}, manual_ack=args.ack_manual_flags)
                result = {"id": result["id"], "state": result["state"], "approval": result["approval"]}
            elif args.command == "upload":
                if args.allow_live and not args.live and not args.dry_run:
                    raise WorkflowError("draft_upload_live_not_authorized")
                if args.dry_run:
                    result = work.draft_plan(args.id)
                elif args.live:
                    from .credentials import FileCredentialProvider, PromptCredentialProvider
                    from .wechat_live import build_live_adapter
                    if bool(args.credentials_file) == bool(args.prompt):
                        raise WorkflowError("credential_provider_selection_required")
                    if not args.connection:
                        raise WorkflowError("wechat_connection_required")
                    state_dir = Path(args.state).resolve().parent
                    journal = Path(args.journal).resolve() if args.journal else (
                        state_dir / "wechat-live.sqlite3")
                    if args.prompt:
                        provider = PromptCredentialProvider()
                    else:
                        provider = FileCredentialProvider(args.credentials_file,
                                                          forbidden_roots=(state_dir,))
                    live_adapter = build_live_adapter(
                        journal, load_json(args.connection), provider,
                        allow_live=args.allow_live,
                        capabilities=("stable_token", "cover_upload", "inline_upload",
                                      "draft_create", "draft_read"))
                    result = work.upload_live(args.id, live_adapter,
                                              confirmed=args.confirm_upload)
                    result = {k: result[k] for k in ("id", "state", "receipt", "reason")}
                else:
                    result = work.upload(args.id, confirmed=args.confirm_upload)
                    result = {k: result[k] for k in ("id", "state", "receipt", "reason")}
            elif args.command == "feedback":
                if args.action == "import":
                    result = import_feedback(work.store, load_json(args.input))
                else:
                    result = recommendations(work.store, cfg)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "wechat-journal":
            return 0 if result["history_valid"] and result["pending_operation_count"] == 0 else EXIT_BLOCKED
        if args.command == "wechat-plan":
            return EXIT_BLOCKED
        if args.command == "wechat-connect":
            return 0 if result["fingerprint_match"] else EXIT_BLOCKED
        if args.command == "collect-feeds" and any(s["status"] == "failed" for s in result["sources"]) \
                and not any(s["status"] == "collected" for s in result["sources"]):
            return EXIT_BLOCKED
        if args.command == "editorial-plan" and not result["ready_for_draft"]:
            return EXIT_BLOCKED
        if args.command == "revise" and not result["independent_review_passed"]:
            return EXIT_BLOCKED
        if args.command in ("demo", "prepare", "prepare-markdown", "retry") and result["state"] not in (
            "awaiting_approval", "approved", "draft_uploaded"
        ):
            return EXIT_BLOCKED
        if args.command in ("compose", "pipeline-demo") and result["state"] not in (
            "awaiting_approval", "approved", "draft_uploaded"
        ):
            return EXIT_BLOCKED
        if args.command == "flow" and result["state"] not in (
            "leads_ready", "awaiting_approval", "approved", "draft_uploaded", "released"
        ):
            return EXIT_BLOCKED
        if args.command == "daily-drafts" and result.get("failed"):
            return 2
        if args.command == "upload" and not args.dry_run and result["state"] != "draft_uploaded":
            return EXIT_BLOCKED
        if args.command == "reconcile" and not result["confirmed"]:
            return EXIT_BLOCKED
        return 0
    except WorkflowError as ex:
        print(json.dumps({"error": ex.code}, ensure_ascii=False))
        return 2
    except AdapterError as ex:
        print(json.dumps({"error": ex.code}, ensure_ascii=False))
        return 2
    except Exception:
        print(json.dumps({"error": "local_operation_failed"}, ensure_ascii=False))
        return 2
    finally:
        if work:
            work.close()


def read_local_bytes(path, limit):
    """Bound local imports before allocation, refusing linked paths."""
    target = reject_symlink_path(path)
    try:
        with target.open("rb") as handle:
            value = handle.read(limit + 1)
    except OSError:
        raise WorkflowError("local_input_unreadable") from None
    if len(value) > limit:
        raise WorkflowError("local_input_limit")
    return value


def source_transport(cfg, args):
    from .collection import MockSourceTransport, fixture_transport

    if args.allow_network:
        if not cfg["source_network_enabled"]:
            raise WorkflowError("source_network_disabled")
        if not args.sources or args.responses:
            raise WorkflowError("explicit_live_source_configuration_required")
        from .http_reader import PublicHTTPSReader
        return PublicHTTPSReader(cfg["source_allowed_domains"], allow_network=True)
    if not args.responses:
        return fixture_transport()
    supplied = load_json(args.responses)
    if not isinstance(supplied, dict):
        raise WorkflowError("invalid_mock_responses")
    responses = {}
    for url, row in supplied.items():
        if (not isinstance(row, dict) or set(row) != {"body", "content_type"}
                or not isinstance(row["body"], str) or not isinstance(row["content_type"], str)):
            raise WorkflowError("invalid_mock_responses")
        responses[url] = {"body": row["body"].encode(), "content_type": row["content_type"]}
    return MockSourceTransport(responses)


def pipeline_demo(work, output_dir):
    from .collection import collect_sources, enrich_topic, fixture_transport, load_fixture_sources
    from .composition import FixtureCompositionClient
    from .demo import demo_resources
    from .pipeline import generate_topic
    from .safety import fingerprint

    specs, transport = load_fixture_sources(), fixture_transport()
    collected = collect_sources(work.store, specs, transport, work.cfg, now=work.clock())
    selected = select_topic(work.store, work.cfg)
    client = FixtureCompositionClient()
    brief = client.fixture["topic"].copy()
    if selected is None:
        # Revalidate this demonstration's own input and binding on every run.
        # An arbitrary latest job is not proof that this invocation completed.
        tid = fingerprint(brief["url"])
        previous = work.store.db.execute("SELECT payload FROM wc_topics WHERE id=?", (tid,)).fetchone()
        if previous:
            selected = {"topic_id": tid, **json.loads(previous[0])}
    if selected is None:
        return {"state": "skipped", "reason": "no_eligible_topic", "simulation": True,
                "collection": collected, "actual_wechat_uploads": 0}
    if selected["url"] != brief["url"] or selected["category"] != brief["category"]:
        return {"state": "skipped", "reason": "fixture_topic_unsupported", "simulation": True,
                "collection": collected, "actual_wechat_uploads": 0}
    brief["topic_id"] = selected["topic_id"]
    spec = next(s for s in specs if s["id"] == selected.get("source_id"))
    retrieved = enrich_topic(selected, spec, transport, now=work.clock())
    destination = work.store.path.parent / (work.store.path.name + "-demo-resources")
    with demo_resources(destination) as source:
        recorded = load_json(source)
        result = generate_topic(work, brief, recorded["sources"], recorded["assets"],
                                source.parent, output_dir, client=client)
    result.update(collection=collected, retrieved_document={k: retrieved.get(k) for k in (
        "url", "verified", "document_sha256", "retrieved_at", "origin_id")},
        evidence_basis="previously_recorded_official_document_review_fixture_not_auto_verified_retrieval")
    return result
