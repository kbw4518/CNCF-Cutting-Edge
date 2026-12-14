from datetime import date, timedelta
import secrets
from urllib.parse import urlsplit

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session, url_for
from reader import EntryNotFoundError

from .core import Radar, parse_time, utcnow
from .topics import TOPICS
from .ranking import BOARDS, PAPER_SCOPES, ranking_candidates, ranking_time
from .model_news import BOARD as MODEL_BOARD, model_board, model_event
from .personalization import DIRECTIONS, MODEL_BATCH_SIZE, PROFILE, SETTINGS, deprioritized, matches_direction, order_score

CONTENT_TYPES = {"article": "技术文章与资讯", "model": "模型动态", "paper": "系统论文", "proposal": "提案讨论", "release": "版本发布", "community": "社区与代码记录"}


def content_type(item):
    if model_event(item):
        return "model"
    if item["category"] == "版本":
        return "release"
    if item["category"] == "论文":
        return "paper"
    if item["stage"].startswith("提案"):
        return "proposal"
    if item["stage"] in ("社区文档变更", "代码变更"):
        return "community"
    return "article"


def is_focus(item, paper_scope='first'):
    return item["score"] + max(0, item.get("profile_boost", 0)) >= 12 and ranking_time(item, paper_scope)[0] is not None and item["content_type"] not in ("release", "community") and not deprioritized(item)


def direction_matches(item, direction):
    return (item['category'] != '论文' and not item.get('model_only') and not item['undated'] and
            matches_direction((item['title'] + ' ' + item['summary']).casefold(), direction))


def create_app(radar=None):
    radar = radar or Radar()
    app = Flask(__name__)
    _key_path = radar.data_dir / '.session_key'
    if _key_path.exists():
        app.secret_key = _key_path.read_bytes()
    else:
        _new_key = secrets.token_bytes(32)
        _key_path.parent.mkdir(parents=True, exist_ok=True)
        _key_path.write_bytes(_new_key)
        try:
            _key_path.chmod(0o600)
        except NotImplementedError:
            pass  # Windows does not support chmod; file ACLs protect it
        app.secret_key = _new_key
    app.config.update(MAX_CONTENT_LENGTH=32_768, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict")
    app.extensions["radar"] = radar

    @app.before_request
    def csrf():
        if request.method == "POST":
            if not secrets.compare_digest(session.get("csrf", ""), request.form.get("csrf", "")) or not session.get("csrf"):
                abort(403, "页面已过期，请刷新后重试")

    @app.after_request
    def headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        return response

    @app.template_filter("localtime")
    def localtime(value):
        if not value:
            return "尚未采集"
        from .core import parse_time
        return parse_time(value).astimezone(radar.zone).strftime("%m-%d %H:%M")

    @app.template_filter("localday")
    def localday(value):
        return value.astimezone(radar.zone).date().isoformat()

    def activity(run, ai):
        running = radar.is_collecting()
        phase = run.get('phase', 'collect') if run.get('started') and not run.get('finished') else 'starting'
        label = {'starting': '正在启动采集…', 'rankings': '正在处理到期榜单…', 'collect': '正在采集…',
                 'evaluate': '正在评估…', 'export': '正在整理榜单…'}.get(phase, '正在处理…') if running else '立即采集'
        parts = []
        if running:
            if phase == 'starting':
                parts.append('正在启动采集…')
            elif phase == 'rankings':
                parts.append('正在评估与归档到期榜单')
            elif phase == 'collect':
                parts.append(f"正在采集：已完成 {run.get('ok', 0) + run.get('failed', 0)}/{run.get('total_sources', '?')} 个来源 · {run.get('current_source', '')}")
            elif phase == 'evaluate':
                parts.append('来源采集已完成，正在评估资讯')
            else:
                parts.append('正在整理与导出榜单')
            if phase != 'starting' and run.get('started'):
                parts.append(f"本轮已用 {max(0, int((utcnow() - parse_time(run['started'])).total_seconds()))} 秒")
        if ai['running']:
            progress = ai.get('progress', {})
            parts.append(f"AI 已评估 {progress.get('processed', 0)}/{progress.get('total', 0)} 条")
            if progress.get('phase') == 'retry':
                parts.append(f"第 {progress['attempt'] - 1}/5 次重试前，等待 {progress['retry_seconds']} 秒")
            elif progress.get('phase') == 'request':
                parts.append(f"本批 {progress['batch_items']} 条，第 {progress['attempt']}/6 次尝试，已等待 {progress.get('request_started_seconds', 0)} 秒")
            else:
                parts.append('正在准备候选')
        if radar.ranking_history and radar.ranking_history.running.is_set():
            parts.append(radar.ranking_history.progress or '正在检查到期榜单')
        if not parts and run.get('finished'):
            timings = run.get('timings', {})
            if timings:
                parts.append(f"上次任务：采集 {timings.get('collect', 0):.1f} 秒 · AI 评估 {timings.get('evaluate', 0):.1f} 秒 · 导出 {timings.get('export', 0):.1f} 秒 · 共 {timings['total']:.1f} 秒")
            else:
                parts.append(f"上次任务已结束，用时 {int((parse_time(run['finished']) - parse_time(run['started'])).total_seconds())} 秒")
        return {'message': ' · '.join(parts) or '等待采集，已有内容可继续阅读。', 'collect_label': label}

    def common():
        session.setdefault("csrf", secrets.token_urlsafe(32))
        health = radar.source_health()
        today = utcnow().astimezone(radar.zone)
        automatic = [s for s in health if s["kind"] != "watch" and s.get("enabled", True)
                     and not s.get('archived') and (s['kind'] != 'conference' or s['year'] == today.year)]
        run, ai = radar.last_run(), radar.personalizer.status()
        failed_count = sum(bool(s.get("error")) for s in automatic)
        nav_alerts = {}
        scopes = ai.get("last_by_scope", {})
        if not ai.get("running") and scopes.get("overview", {}).get("status") == "error":
            nav_alerts["overview"] = scopes["overview"].get("message") or "研究热榜 AI 评估出错"
        if ai.get("key_error"):
            nav_alerts["personalization"] = ai["key_error"]
        if failed_count:
            nav_alerts["sources"] = f"{failed_count} 个信息源采集失败"
        conf_errors = sum(bool(s.get("error")) for s in automatic if s["kind"] == "conference")
        paper_errors = sum(bool(s.get("error")) for s in automatic if s["kind"] in ("arxiv", "journal"))
        for batch in run.get("paper_batches") or ():
            if batch.get("status") == "error":
                if batch.get("kind") == "conferences":
                    conf_errors += 1
                else:
                    paper_errors += 1
        if conf_errors:
            nav_alerts["conferences"] = f"年度会议论文有 {conf_errors} 项采集或评估异常"
        if paper_errors:
            nav_alerts["papers"] = f"全部论文有 {paper_errors} 项采集或评估异常"
        if radar.cloud_conferences is not None and not radar.cloud_conferences.running.is_set():
            from .cloud_conferences import read_json as _read_cc_json
            cc_report = _read_cc_json(radar.cloud_conferences.report, {})
            cc_call = scopes.get("cloud_conferences", {})
            if cc_report.get("status") == "error" or (
                cc_call.get("status") == "error" and cc_report.get("status") != "ok"
            ):
                nav_alerts["cloud_conferences"] = cc_call.get("message") or "云原生会议研究排序出错"
        if radar.demands is not None and not radar.demands.running.is_set():
            demand_run = run.get("demands") or {}
            demand_call = scopes.get("demands", {})
            if demand_run.get("failed", 0) > 0 or (demand_run.get("brief") or {}).get("status") == "error" or demand_call.get("status") == "error":
                nav_alerts["demands"] = demand_call.get("message") or "需求发现采集或评估出错"
        if radar.events is not None and (run.get("events") or {}).get("needs_attention", 0) > 0:
            nav_alerts["events"] = f"{run['events']['needs_attention']} 个活动渠道有异常"
        return {"csrf": session["csrf"], "health": health, "automatic": automatic,
                "healthy_count": sum(bool(s.get("succeeded")) and not s.get("error") for s in automatic),
                "failed_count": failed_count, "nav_alerts": nav_alerts,
                "last_run": run, "running": radar.is_collecting(), "activity": activity(run, ai),
                "next_run": radar.next_run(), "today": today,
                "interval": radar.config.get("interval_minutes", 240), "zone": radar.zone.key,
                "daily_at": radar.config.get('daily_at', ''),
                'cloud_conferences_enabled': radar.cloud_conferences is not None,
                'events_enabled': radar.events is not None,
                'demands_enabled': radar.demands is not None,
                'ranking_status': radar.ranking_history.status() if radar.ranking_history else {},
                "ai_status": ai, 'paper_library_enabled': radar.config.get('paper_library', False)}

    from .paper_web import register_paper_routes
    register_paper_routes(app, radar, common)
    from .event_web import register_event_routes
    register_event_routes(app, radar, common)
    from .cloud_conference_web import register_cloud_conference_routes
    register_cloud_conference_routes(app, radar, common)
    from .demand_web import register_demand_routes
    register_demand_routes(app, radar, common)
    from .hub_web import register_hub_routes
    register_hub_routes(app, radar, common)

    @app.get("/digest", endpoint="digest_page")
    def legacy_digest():
        days = request.args.get("days", 7, type=int)
        return redirect(url_for("index", days=days if days in ((1, 7, 30) if radar.ranking_history else (7, 30)) else 7,
                                ecosystem="国内生态" if request.args.get("ecosystem") == "国内生态" else "",
                                paper_scope=request.args.get('paper_scope', 'first') if request.args.get('paper_scope', 'first') in PAPER_SCOPES else 'first'))

    @app.get("/")
    def index():
        mode = "feed" if request.args.get("view") == "all" or any(
            request.args.get(key) for key in ("q", "topic", "direction", "source", "saved", "unread", "type", "page", "paper_state")
        ) else "overview"
        days = request.args.get("days", 7, type=int)
        if days not in (0, 1, 7, 30) or (mode == "overview" and days not in ((1, 7, 30) if radar.ranking_history else (7, 30))):
            days = 7
        query = request.args.get("q", "")[:200].strip()
        topic = request.args.get("topic", "")
        direction = request.args.get("direction", "")
        ecosystem = "国内生态" if request.args.get("ecosystem") == "国内生态" else ""
        source_id = request.args.get("source", "")
        saved = request.args.get("saved") == "1"
        unread = request.args.get("unread") == "1"
        kind = request.args.get("type", "")
        if kind not in CONTENT_TYPES:
            kind = ""
        selected = [name for name in radar.personalizer.load()['profile']['topics'] if name in DIRECTIONS]
        if saved or direction not in selected:
            direction = ""
        default_scope = ("mine" if request.args.get("view") == "all" and not
                         (query or topic or direction or source_id or saved or unread or kind) else
                         "all" if kind or saved or direction else "focus")
        scope = request.args.get("scope", default_scope)
        if scope not in ("focus", "all", "mine"):
            scope = "focus"
        if mode == "overview" or saved:
            scope = "all"
        elif direction:
            scope = "mine"
        elif scope == "focus" and kind in ("release", "community"):
            scope = "all"
        order = request.args.get("sort", "relevance")
        paper_scope = request.args.get('paper_scope', 'first')
        if paper_scope not in PAPER_SCOPES:
            paper_scope = 'first'
        paper_state = request.args.get('paper_state', '')
        if paper_state not in ('', 'missing', 'undated', 'uncertain'):
            paper_state = ''
        entries = radar.entries(stale_ok=radar.is_collecting())
        for item in entries:
            item["content_type"] = content_type(item)
            if item['category'] == '论文':
                item['paper_pending'] = ('待补摘要，补齐后再送 AI，未判定为低相关' if not item['summary'] else
                                         '待核验公开日期，可在近期收录中补读' if ranking_time(item, paper_scope)[0] is None else
                                         '待 AI 评估' if not item.get('ai') else
                                         'AI 证据不足，待核验' if item['ai']['confidence'] == 'low' or item['ai']['decision'] == 'uncertain' else '')
        total = len(entries)
        now = utcnow()
        start = (now.astimezone(radar.zone) - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0) if days else None
        edition = edition_data = model_data = None
        edition_options = []
        if radar.ranking_history and (mode == 'overview' or request.args.get('edition')):
            try:
                edition, edition_options = radar.ranking_history.resolve(days, request.args.get('edition', ''), now)
            except ValueError as error:
                abort(400, str(error))
            if request.args.get('board') == 'models' or kind == 'model':
                model_data = radar.ranking_history.model_view(edition, entries, now, ecosystem, radar.source_health())
            edition_data = radar.ranking_history.view(edition, entries, now, ecosystem, paper_scope)
            if kind == 'model':
                edition_data = model_data
            if edition_data['state'] == 'published':
                flags = {(e['feed_url'], e['id']): (e['read'], e['important']) for e in entries}
                entries = edition_data['entries']
                for item in entries:
                    item['content_type'] = content_type(item)
                    item['read'], item['important'] = flags.get((item['feed_url'], item['id']), (item['read'], item['important']))
            start = edition['start']
        filtered = [e for e in entries if e['date'] <= now and (start is None or
                    ((stamp := ranking_time(e, paper_scope)[0] or (e['date'] if mode == 'feed' and paper_scope == 'first' else None)) is not None and start <= stamp <= now))]
        if edition:
            filtered = [e for e in filtered if (ranking_time(e, paper_scope)[0] or e['date']) < edition['end']]
        if paper_state:
            filtered = [e for e in filtered if e['category'] == '论文' and (
                (paper_state == 'missing' and not e['summary']) or
                (paper_state == 'undated' and e['undated']) or
                (paper_state == 'uncertain' and e.get('ai') and (e['ai']['confidence'] == 'low' or e['ai']['decision'] == 'uncertain')))]
        if ecosystem:
            filtered = [e for e in filtered if ecosystem in e["ecosystems"]]
        if query:
            filtered = [e for e in filtered if query.casefold() in (e["title"] + " " + e["summary"] + " " + " ".join(e["sources"])).casefold()]
        if topic:
            filtered = [e for e in filtered if topic in e["topics"]]
        if direction:
            filtered = [e for e in filtered if direction_matches(e, direction)]
        if source_id:
            source_name = next((s["name"] for s in radar.sources if s["id"] == source_id), "")
            filtered = [e for e in filtered if source_name in e["sources"]]
        if saved:
            filtered = [e for e in filtered if e["important"]]
        if unread:
            filtered = [e for e in filtered if not e["read"]]
        if kind:
            filtered = [e for e in filtered if e["content_type"] == kind]
        available = len(filtered)
        focus_count = sum(is_focus(e, paper_scope) for e in filtered)
        if scope == "mine":
            filtered = [e for e in filtered if any(direction_matches(e, name) for name in selected)]
        elif scope == "focus":
            filtered = [e for e in filtered if is_focus(e, paper_scope)]
        filtered.sort(key=(lambda e: ranking_time(e, paper_scope)[0] or e['date']) if order == "latest" else
                      (lambda e: (not deprioritized(e), order_score(e), ranking_time(e, paper_scope)[0] or e['date'])), reverse=True)
        def browse_url(**changes):
            args = request.args.to_dict()
            args.pop("page", None)
            if 'days' in changes:
                args.pop('edition', None)
            args.update(changes)
            return url_for("index", **args)
        if mode == "overview":
            if radar.config.get('paper_library'):
                filtered = [e for e in filtered if e['category'] != '论文']
            ranking_now = min(now, edition['end'] - timedelta(microseconds=1)) if edition else now
            candidates = ranking_candidates(filtered, ranking_now, paper_scope)
            incomplete = ranking_candidates(filtered, ranking_now, paper_scope, require_summary=False)
            evaluated = sum(bool(e.get("ai")) for e in candidates)
            uncertain = sum(bool(e.get("ai") and (e["ai"]["confidence"] == "low" or e["ai"]["decision"] == "uncertain")) for e in candidates)
            boards = [{**board, 'ranking': radar.select(filtered, days=days, ecosystem=ecosystem, paper=board['paper'], paper_scope=paper_scope),
                       'count': sum((e['category'] == '论文') == board['paper'] for e in filtered),
                       'awaiting': sum(e['category'] == '论文' and not e['summary'] for e in incomplete) if board['paper'] else 0,
                       'pending': sum((e['category'] == '论文') == board['paper'] and not e.get('ai') for e in candidates)}
                      for board in BOARDS if not (radar.config.get('paper_library') and board['paper'])]
            if edition:
                boards = radar.ranking_history.boards(edition_data, edition, now, ecosystem, paper_scope)
            board_tabs = [*boards, MODEL_BOARD]
            active_board = next((b['id'] for b in board_tabs if b['id'] == request.args.get('board')), 'updates')
            return render_template("hot.html", **common(), mode=mode, days=days, scope=scope,
                                   period_start=start, period_end=edition['end'] - timedelta(days=1) if edition else now.astimezone(radar.zone),
                                   edition=edition, edition_data=edition_data, edition_options=edition_options,
                                   count=len(filtered), available=available, focus_count=focus_count,
                                   boards=boards, board_tabs=board_tabs, active_board=active_board,
                                   model_board=model_board(model_data['entries'] if model_data else filtered) if active_board == 'models' else None,
                                   model_data=model_data,
                                   ecosystem=ecosystem,
                                   paper_scope=paper_scope, paper_scopes=PAPER_SCOPES,
                                   paper_backlog={'missing': sum(e['category'] == '论文' and not e['summary'] for e in entries),
                                                  'undated': sum(e['category'] == '论文' and e['undated'] for e in entries)},
                                   coverage={"eligible": len(candidates), "evaluated": evaluated,
                                             "pending": len(candidates) - evaluated, "uncertain": uncertain,
                                             'awaiting': len(incomplete) - len(candidates)},
                                   browse_url=browse_url)
        page = max(1, request.args.get("page", 1, type=int))
        count, size = len(filtered), 12
        page = min(page, max(1, (count + size - 1) // size))
        def page_url(number):
            args = request.args.to_dict()
            args["page"] = number
            return url_for("index", **args)
        return render_template("index.html", **common(), mode=mode, items=filtered[(page - 1) * size:page * size],
                               total=total, count=count, topics=TOPICS, days=days, query=query, topic=topic, direction=direction,
                               source_id=source_id, saved=saved, unread=unread, kind=kind, content_types=CONTENT_TYPES,
                               scope=scope, available=available, focus_count=focus_count, browse_url=browse_url,
                               selected_directions=selected, board=request.args.get('board') if request.args.get('board') == 'models' else '',
                               paper_scope=paper_scope, paper_scopes=PAPER_SCOPES, paper_state=paper_state,
                               ecosystem=ecosystem, order=order, page=page, size=size, page_url=page_url,
                               edition=edition)

    @app.get("/sources")
    def sources():
        context = common()
        groups = {'tech': '技术与开源', 'models': '模型', 'conference': '会议', 'papers': '预印本与期刊',
                  'events': '北京活动', 'demands': '需求'}
        from .model_news import EXISTING_FAMILIES
        sources = []
        today = context['today'].date()
        for source in context['health']:
            kind = source['kind']
            group = ('conference' if kind == 'conference' else 'papers' if kind in ('arxiv', 'journal') else
                     'models' if source.get('model_family') or source['id'] in EXISTING_FAMILIES else 'tech')
            attempted = parse_time(source.get('attempted'))
            monitor = source['monitor']
            status = ('已归档' if source.get('archived') or kind == 'conference' and source['year'] < today.year else
                      '人工查看' if kind == 'watch' else '已停用' if not source.get('enabled', True) else
                      '检查失败' if source.get('error') else '待核对' if source.get('warning') or monitor.get('status') == 'unknown' else
                      '今日检查成功' if attempted and attempted.astimezone(radar.zone).date() == today and source.get('succeeded') else
                      '今日待检查')
            sources.append(dict(source, group=group, status=status))
        if radar.events:
            state = radar.events.load()['sources']
            for s in radar.events.config['sources']:
                if s.get('retired'):
                    continue
                health = state.get(s['id'], {})
                sources.append(external_source(s, health, 'events', today))
        if radar.demands:
            for s in radar.demands.view(include_items=False)['channels']:
                sources.append(external_source(s, s['health'], 'demands', today))
        group = request.args.get('group', 'tech')
        if group not in groups:
            group = 'tech'
        visible = [s for s in sources if s['group'] == group]
        attention = [s for s in visible if s['status'] in ('检查失败', '待核对')]
        counts = {status: sum(s['status'] == status for s in visible) for status in
                  ('今日检查成功', '检查失败', '待核对', '今日待检查', '已归档', '人工查看', '已停用')}
        return render_template("sources.html", **context, mode="sources", grouped_sources=visible, group=group,
                               groups=groups, source_counts=counts, attention=attention)

    def external_source(source, health, group, today):
        checked = parse_time(health.get('checked') or health.get('attempted'))
        status = ('已停用' if group == 'demands' and not source.get('enabled', True) and source['kind'] != 'manual' else
                  '人工查看' if not source.get('enabled', True) else
                  '检查失败' if health.get('status') == 'error' else '待核对' if health.get('status') == 'partial' else
                  '今日检查成功' if health.get('status') == 'ok' and checked and checked.astimezone(radar.zone).date() == today else
                  '今日待检查')
        return {**source, 'group': group, 'status': status, 'attempted': checked,
                'succeeded': parse_time(health.get('last_success')),
                'error': health.get('error'), 'warning': health.get('warning')}

    @app.route("/personalization", methods=["GET", "POST"])
    def personalization():
        error = ""
        if request.method == "POST":
            profile = {k: request.form.get(k, "") for k in PROFILE if k != "topics"}
            profile["topics"] = request.form.getlist("topics")
            settings = {k: request.form.get(k, "") for k in SETTINGS}
            for k in ("enabled", "automatic", "json_mode"):
                settings[k] = request.form.get(k) == "1"
            try:
                settings['daily_tokens'] = int(settings['daily_tokens'])
                radar.personalizer.save(profile, settings, request.form.get("api_key", "").strip(), request.form.get("clear_key") == "1")
                return redirect(url_for("personalization", saved="1"), code=303)
            except ValueError as exc:
                error = str(exc) if not str(exc).startswith("invalid literal") else "请填写有效的 token 预算"
            config = {"profile": profile, "settings": settings}
        else:
            config = radar.personalizer.load()
        return render_template("personalization.html", **common(), mode="personalization", config=config,
                               error=error, saved=request.args.get("saved") == "1", directions=DIRECTIONS), 400 if error else 200

    @app.get('/api/personalization-preview')
    def personalization_preview():
        current = radar.personalizer.load()
        preview = radar.personalizer.candidates(radar.entries(), current)
        batch = preview['selected'][:MODEL_BATCH_SIZE]
        reservation = radar.personalizer.reserve(radar.personalizer.request_body(batch, current)) if batch else 0
        return jsonify(eligible=preview['eligible'], cached=preview['cached'], pending=preview['pending'],
                       selected=len(preview['selected']), reservation=reservation), {'Cache-Control': 'no-store'}

    @app.post("/personalization/run")
    def personalize_run():
        try:
            days = int(request.form.get("days", "7"))
        except ValueError:
            abort(400, "无效的热榜范围")
        ecosystem = request.form.get("ecosystem", "")
        paper_scope = request.form.get('paper_scope', 'first')
        board = request.form.get('board')
        board_args = {'board': board} if board in ('updates', 'papers') else {}
        if days not in (1, 7, 30) or ecosystem not in ("", "国内生态") or paper_scope not in PAPER_SCOPES:
            abort(400, "无效的热榜范围")
        arguments = dict(retry_failed=request.form.get("retry_failed") == "1", days=days, ecosystem=ecosystem, paper_scope=paper_scope)
        if radar.ranking_history:
            try:
                edition, _ = radar.ranking_history.resolve(days, request.form.get('edition', ''), utcnow())
            except ValueError as error:
                abort(400, str(error))
            saved = radar.ranking_history.load(edition, ecosystem, paper_scope)
            if saved and saved['state'] == 'published':
                return redirect(url_for('index', days=days, edition=edition['key'], ecosystem=ecosystem, paper_scope=paper_scope, **board_args), code=303)
            arguments['ranking_period'] = edition
        radar.personalizer.start(**arguments)
        if request.form.get("return_to") == "ranking":
            return redirect(url_for("index", days=days, ecosystem=ecosystem, paper_scope=paper_scope,
                                    **({'edition': edition['key']} if radar.ranking_history else {}), **board_args), code=303)
        return redirect(url_for("personalization"), code=303)

    @app.post("/collect")
    def collect():
        radar.start_collection(due_only=True) if request.form.get('due_only') == '1' else radar.start_collection()
        return redirect(url_for("index"), code=303)

    @app.post("/entry")
    def entry():
        action = request.form.get("action")
        value = request.form.get("value")
        if action not in ("read", "save") or value not in ("0", "1"):
            abort(400)
        target = (request.form.get("feed_url", ""), request.form.get("id", ""))
        if target[0] not in radar.by_url:
            abort(400)
        group = next((e for e in radar.entries() if target in e["refs"]), None)
        if group is None:
            abort(404)
        try:
            with radar.reader() as reader:
                for ref in group["refs"]:
                    if action == "read":
                        reader.set_entry_read(ref, value == "1")
                    else:
                        reader.set_entry_important(ref, value == "1")
        except EntryNotFoundError:
            abort(404)
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify(ok=True, action=action, value=value == "1")
        radar.entries()
        next_url = request.form.get("next", "/")
        parsed = urlsplit(next_url)
        if parsed.scheme or parsed.netloc or parsed.path not in ("/", "/digest") or any(c in next_url for c in "\r\n"):
            next_url = "/"
        return redirect(next_url, code=303)

    @app.get('/collection-notices.md')
    def collection_notices():
        path = radar.data_dir / 'collection-notices.md'
        text = path.read_text(encoding='utf-8') if path.exists() else '# 更新与待补清单\n\n下次采集后生成；当前缺失资料请查看会议或论文页面。\n'
        return Response(text, mimetype='text/markdown', headers={
            'Content-Disposition': 'attachment; filename="collection-notices.md"'})

    @app.get("/digest.md")
    def digest():
        try:
            day = date.fromisoformat(request.args["date"]) if "date" in request.args else None
        except ValueError:
            abort(400, "日期格式应为 YYYY-MM-DD")
        days = request.args.get("days", 7, type=int)
        if days not in (1, 7, 30):
            abort(400)
        day = day or utcnow().astimezone(radar.zone).date()
        ecosystem = request.args.get("ecosystem", "")
        paper_scope = request.args.get('paper_scope', 'first')
        if ecosystem not in ("", "国内生态") or paper_scope not in PAPER_SCOPES:
            abort(400)
        if radar.ranking_history:
            try:
                key = request.args.get('edition', '')
                if not key and 'date' in request.args:
                    requested = next((p for p in radar.ranking_history.options(days, utcnow())
                                      if p['start'].date() <= day < p['end'].date()), None)
                    if requested is None:
                        raise ValueError('该期榜单不在允许回看的范围内')
                    key = requested['key']
                edition, _ = radar.ranking_history.resolve(days, key, utcnow())
            except ValueError as error:
                abort(400, str(error))
            now, entries = utcnow(), radar.entries()
            data = radar.ranking_history.view(edition, entries, now, ecosystem, paper_scope)
            models = radar.ranking_history.model_view(edition, entries, now, ecosystem, radar.source_health())
            return Response(radar.ranking_history.export(edition, data, ecosystem, paper_scope, models), mimetype='text/markdown', headers={
                'Content-Disposition': f'attachment; filename="ranking-{edition["key"]}-{days}d.md"'})
        return Response(radar.digest(day, days, ecosystem, paper_scope), mimetype="text/markdown", headers={
            "Content-Disposition": f'attachment; filename="cncf-{day.isoformat()}-{days}d-{paper_scope}.md"'})

    @app.get("/api/status")
    def status():
        run, ai = radar.last_run(), radar.personalizer.status()
        return jsonify(running=radar.is_collecting(), last_run=run, next_run=radar.next_run().isoformat(),
                       ai=ai, activity=activity(run, ai),
                       rankings=radar.ranking_history.status() if radar.ranking_history else {},
                       library={'running': radar.paper_library.running.is_set(), 'progress': radar.paper_library.progress},
                       events=radar.events.status() if radar.events else {},
                       demands=radar.demands.status() if radar.demands else {},
                       cloud_conferences={'running': radar.cloud_conferences.running.is_set()} if radar.cloud_conferences else {})

    @app.get("/healthz")
    def healthz():
        return jsonify(status="ok")

    return app
