import argparse
from datetime import date
import json
import logging
import os
import threading

from .core import Radar, load_github_token


def main():
    parser = argparse.ArgumentParser(description="CNCF & AI Infra 研究资讯采集工具")
    parser.add_argument("--data-dir", help="数据目录，默认项目下 data/")
    parser.add_argument("--config", help="来源配置，默认 sources.json")
    parser.add_argument("--proxy", help="采集代理，例如 http://127.0.0.1:7897；也支持 HTTP_PROXY / HTTPS_PROXY 环境变量")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("collect", help="采集一次并保存当日简报")
    commands.add_parser("events", help="仅更新北京线下活动，不调用模型")
    conferences = commands.add_parser("cloud-conferences", help="更新云原生会议的公开议程与材料")
    conferences.add_argument("--event", help="只处理指定届次")
    conferences.add_argument("--discover", action="store_true", help="立即扫描官方日历并补充议程")
    conferences.add_argument("--rank", action="store_true", help="使用研究画像和现有预算更新排序")
    commands.add_parser("demands", help="更新公开需求，按独立开关增量整理中文精选")
    commands.add_parser("demand-brief", help="只整理需求精选，复用模型缓存与每日预算")
    commands.add_parser("daily", help="执行当天到期的采集，已完成则跳过")
    digest = commands.add_parser("digest", help="导出 Markdown 简报")
    digest.add_argument("--date", type=date.fromisoformat)
    digest.add_argument("--days", type=int, choices=(1, 7, 30), default=7)
    digest.add_argument('--paper-scope', choices=('first', 'publication', 'discovered'), default='first')
    commands.add_parser("doctor", help="查看来源状态，不发起网络请求")
    serve = commands.add_parser("serve", help="打开本地阅读服务")
    serve.add_argument("--port", type=int, default=8765)
    scheduling = serve.add_mutually_exclusive_group()
    scheduling.add_argument("--schedule", action="store_true", help="没有外部计划任务时，启用服务内定时采集")
    scheduling.add_argument("--no-schedule", dest="schedule", action="store_false", help="由外部计划任务调度（默认）")
    serve.set_defaults(schedule=False)
    args = parser.parse_args()
    proxy = args.proxy or os.environ.get("RADAR_PROXY")
    if proxy:
        from urllib.parse import urlsplit
        parsed = urlsplit(proxy)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            parser.error("代理应为有效的 HTTP(S) URL")
        os.environ["HTTP_PROXY"] = os.environ["HTTPS_PROXY"] = proxy
        os.environ["NO_PROXY"] = ",".join(filter(None, [os.environ.get("NO_PROXY", ""), "localhost", "127.0.0.1", "::1"]))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_github_token()
    radar = Radar(args.data_dir, args.config)
    if args.command == "cloud-conferences":
        module = radar.cloud_conferences
        if module is None:
            parser.error("云原生会议未启用")
        if args.event and args.event not in module.events:
            parser.error("未知会议届次")
        if args.discover and (args.event or args.rank):
            parser.error("--discover 不能与 --event 或 --rank 一起使用")
        result = module.rank(False, args.event) if args.rank else module.refresh(args.event, discover=args.discover)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "ok" else 1
    if args.command == "demand-brief":
        if radar.demands is None:
            parser.error("需求发现未启用")
        result = radar.demands.brief.run()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "ok" else 1
    if args.command == "demands":
        if radar.demands is None:
            parser.error("需求发现未启用")
        result = radar.demands.collect()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "ok" else 1
    if args.command == "events":
        if radar.events is None:
            parser.error("活动采集未启用")
        result = radar.events.collect()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["status"] == "ok" else 1
    if args.command in ("collect", "daily"):
        result = radar.collect(due_only=args.command == 'daily')
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if result["status"] in ("error", "busy") else 0
    if args.command == "digest":
        print(radar.export_digest(args.date, args.days, args.paper_scope))
    if args.command == "doctor":
        print(json.dumps(radar.source_health(), ensure_ascii=False, indent=2))
    if args.command == "serve":
        from .web import create_app
        stop = threading.Event()
        app = create_app(radar)
        threading.Thread(target=radar.warmup, name='entry-cache-warmup', daemon=True).start()
        if args.schedule:
            threading.Thread(target=radar.schedule, args=(stop,), name="radar-scheduler", daemon=True).start()
        try:
            app.run(host="127.0.0.1", port=args.port, threaded=True, use_reloader=False)
        finally:
            stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
