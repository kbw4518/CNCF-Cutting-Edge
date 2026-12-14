"""Paper workspaces share the site's CSRF protection and model settings."""

from flask import abort, jsonify, redirect, render_template, request, Response, url_for

from .core import parse_time, utcnow
from .entry_cache import database_stamp
from .paper_library import KINDS, PAPER_PERIODS, PERIOD_LABEL, PERIOD_SOURCE, balanced_papers, catalogue_warning, deduplicate_ranked_papers, same_ranked_paper
from .paper_screening import EXCLUSION_TOPICS, screen_paper
from .personalization import DIRECTIONS, matches_direction

CCF = {'TCC': 'B', 'TPDS': 'A', 'TOCS': 'A'}


def register_paper_routes(app, radar, common):
    library = radar.paper_library

    def scope(kind, values):
        if kind not in KINDS:
            abort(404)
        period = values.get('period', 'week')
        year = values.get('year', utcnow().astimezone(radar.zone).year, type=int)
        if period not in ('week', 'month', *(PAPER_PERIODS if kind == 'papers' else ())) or year is None or not 2000 <= year <= utcnow().astimezone(radar.zone).year:
            abort(400, '论文范围无效')
        if kind == 'papers':
            year = utcnow().astimezone(radar.zone).year
        return period, year

    @app.get('/conferences')
    def conference_library():
        return page('conferences')

    @app.get('/papers')
    def papers_library():
        return page('papers')

    def page(kind):
        period, year = scope(kind, request.args)
        board = request.args.get('board', 'arxiv' if 'period' in request.args else 'priority') if kind == 'papers' else ''
        if kind == 'papers':
            if board not in ('priority', 'arxiv', 'journals'):
                abort(400, '论文榜单范围无效')
            if board == 'arxiv':
                period = 'arxiv-' + period.removeprefix('arxiv-') if period != 'journals' else 'arxiv-week'
            elif board == 'journals':
                period = 'journals'
            else:
                period = 'week'
        view = library.view(kind, period, year)
        q = request.args.get('q', '').strip()[:300]
        source_id = request.args.get('source', '')
        published_ranking = view.pop('ranking')
        explicit_preview = request.args.get('preview', '')
        preview_ready = bool(view['ready_preview']) and (
            explicit_preview == 'ready'
            or (explicit_preview != 'published' and (
                board == 'journals' or (board != 'priority' and len(view['ready_preview']) > len(published_ranking))
            ))
        )
        items = view['ready_preview'] if preview_ready else published_ranking
        groups = [g for g in ((view['batch'] if preview_ready else view['previous']) or {}).get('groups', []) if
                  not g['future'] and (period not in PERIOD_SOURCE or g['kind'] == PERIOD_SOURCE[period])]
        if board == 'priority':
            items, priority_versions = priority_candidates(year)
        total = len(items)
        screening = request.args.get('screening', 'kept') if kind == 'conferences' else 'all'
        topic = request.args.get('excluded_topic', '') if screening == 'excluded' else ''
        if screening not in ('kept', 'review', 'excluded', 'all') or topic not in ('', 'other', *EXCLUSION_TOPICS):
            abort(400, '论文筛选范围无效')
        counts = {'kept': 0, 'review': 0, 'excluded': 0, 'all': total}
        exclusions = {key: {'label': label, 'count': 0} for key, (label, _) in EXCLUSION_TOPICS.items()}
        exclusions['other'] = {'label': '其他主题 / 待人工归类', 'count': 0}
        states = library.paper_states()
        stars = library.starred_papers()
        if kind == 'conferences':
            items = [{**p, 'screening': screen_paper(p)} for p in items]
            for item in items:
                state = item['screening']['state']
                counts['kept' if state == 'review' else state] += 1
                if state == 'review':
                    counts['review'] += 1
                if state == 'excluded':
                    exclusions[item['screening']['topic']]['count'] += 1
            items = [p for p in items if screening == 'all' or
                     (screening == 'kept' and p['screening']['state'] != 'excluded') or p['screening']['state'] == screening]
            if topic:
                items = [p for p in items if p['screening'].get('topic') == topic]
        items = [{**p, 'state_key': (sk := library.paper_state_key(p)),
                  'reading_state': states.get(sk, ''), 'starred': sk in stars} for p in items]
        reading = request.args.get('reading', '')
        if reading not in ('', 'star', 'read', 'all'):
            reading = ''
        reading_counts = {
            'unread': sum(p['reading_state'] not in ('read', 'skip') for p in items),
            'star': sum(p['starred'] for p in items),
            'read': sum(p['reading_state'] == 'read' for p in items),
            'all': len(items),
        }
        if reading == 'star':
            items = [p for p in items if p['starred']]
        elif reading == 'read':
            items = [p for p in items if p['reading_state'] == 'read']
        elif reading == '':
            items = [p for p in items if p['reading_state'] not in ('read', 'skip')]
        direction = request.args.get('direction', '')
        if direction and direction not in DIRECTIONS:
            abort(400, '研究方向无效')
        if direction:
            items = [p for p in items if matches_direction(
                (p['title'] + ' ' + p['summary'] + ' ' + (p.get('ai') or {}).get('reason', '')).casefold(), direction)]
        if q:
            items = [p for p in items if q.casefold() in (p['title'] + ' ' + p['summary']).casefold()]
        if source_id:
            group = next((g for g in groups if g['id'] == source_id), None)
            items = [p for p in items if group and group['name'] in p['sources']]
        if board == 'priority':
            items = balanced_papers(items)
            for rank, item in enumerate(items, 1):
                versions = {p['url']: p.get('journal') or ('会议论文' if p['_period'] == 'year' else 'arXiv 预印本')
                            for p in priority_versions if p['url'] != item['url'] and same_ranked_paper(item, p)}
                item.update(rank=rank, versions=[{'url': url, 'label': label} for url, label in versions.items()])
        tier_counts = {'all': len(items), 'top': 0, 'must': 0, 'skim': 0, 'adjacent': 0}
        tier = ''
        if kind == 'conferences' and screening in ('kept', 'all'):
            for p in items:
                s = p.get('ai', {}).get('score', 0)
                if s >= 90:
                    tier_counts['top'] += 1
                if s >= 85:
                    tier_counts['must'] += 1
                elif s >= 70:
                    tier_counts['skim'] += 1
                elif s >= 50:
                    tier_counts['adjacent'] += 1
            raw_tier = request.args.get('tier')
            if raw_tier is None:
                if (screening == 'kept' and reading == '' and not q and not source_id and not direction
                        and tier_counts['top'] >= 5 and tier_counts['all'] > 60):
                    tier = 'top'
                else:
                    tier = ''
            elif raw_tier in ('', 'all', 'top', 'must', 'skim', 'adjacent'):
                tier = '' if raw_tier == 'all' else raw_tier
            if tier == 'top':
                items = [p for p in items if p.get('ai', {}).get('score', 0) >= 90]
            elif tier == 'must':
                items = [p for p in items if p.get('ai', {}).get('score', 0) >= 85]
            elif tier == 'skim':
                items = [p for p in items if 70 <= p.get('ai', {}).get('score', 0) < 85]
            elif tier == 'adjacent':
                items = [p for p in items if 50 <= p.get('ai', {}).get('score', 0) < 70]
        number = max(1, request.args.get('page', 1, type=int))
        size, count = 50, len(items)
        number = min(number, max(1, (count + size - 1) // size))
        def page_url(value):
            args = request.args.to_dict()
            args['page'] = value
            return url_for('conference_library' if kind == 'conferences' else 'papers_library', **args)
        def screening_url(value, category='', tier_val=None, reading_val=None):
            args = request.args.to_dict()
            args.update(screening=value, excluded_topic=category, page=1)
            if tier_val is not None:
                args['tier'] = tier_val
            else:
                args.pop('tier', None)
            if reading_val is not None:
                if reading_val:
                    args['reading'] = reading_val
                else:
                    args.pop('reading', None)
            return url_for('conference_library' if kind == 'conferences' else 'papers_library', **args) + '#paper-results'
        def reading_url(reading_val):
            args = request.args.to_dict()
            args['page'] = 1
            if reading_val:
                args['reading'] = reading_val
            else:
                args.pop('reading', None)
            return url_for('conference_library' if kind == 'conferences' else 'papers_library', **args) + '#paper-results'
        context = common()
        channels = []
        source_ids = {s['id'] for s in library.scopes(kind, year, utcnow(), period)}
        for source in context['health']:
            if kind == 'conferences':
                in_scope = source['kind'] == 'conference' and source.get('year') == year
            else:
                in_scope = source['kind'] in ('arxiv', 'journal') and (
                    period not in PERIOD_SOURCE or source['kind'] == PERIOD_SOURCE[period])
            if in_scope:
                monitor = source['monitor']
                checked = monitor.get('checked') if source['kind'] == 'journal' and not source.get('error') else source.get('attempted')
                checked_today = bool(checked and parse_time(checked).astimezone(radar.zone).date() == context['today'].date())
                if not source.get('enabled', True):
                    label, message = '已停用', '不参与每日采集。'
                elif source.get('error'):
                    label, message = '检查失败', source['error']
                elif source['kind'] == 'journal':
                    label = '今日已检查' if checked_today else '今日待检查'
                    if checked_today and monitor.get('status') == 'unknown':
                        label = '今日需核对'
                    message = monitor.get('message', '尚无卷期探测记录。')
                else:
                    label = '今日已采集' if checked_today else '今日待采集'
                    message = (f"最近成功采集：新增 {source.get('new', 0)} 篇，更新 {source.get('modified', 0)} 篇。"
                               if source.get('succeeded') else '尚无成功采集记录。')
                if board == 'journals' and view['batch'] and any(
                    g['id'] == source['id'] for g in view['batch']['groups']
                ):
                    monitor = {**monitor, 'warning': catalogue_warning(monitor.get('warning'))}
                channels.append({**source, 'monitor': monitor, 'checked': checked, 'checked_today': checked_today,
                                 'check_label': label, 'check_message': message})
        context['failed_count'] = sum(bool(s.get('error')) for s in context['health'] if s['id'] in source_ids)
        collection_views = []
        if board == 'priority':
            for collection_period in ('arxiv-month', 'journals'):
                scoped = library.view(kind, collection_period, year)
                if scoped['batch']:
                    collection_views.append({
                        'batch': scoped['batch'], 'collection_totals': scoped['collection_totals'],
                        'period': collection_period, 'label': PERIOD_LABEL[collection_period],
                        'board': 'journals' if collection_period == 'journals' else 'arxiv',
                    })
            if view['batch']:
                existing_groups = {g['id'] for scope in collection_views for g in scope['batch']['groups']}
                if any(g['id'] not in existing_groups for g in view['batch']['groups']):
                    collection_views.append({
                        'batch': view['batch'], 'collection_totals': view['collection_totals'],
                        'period': period, 'label': '历史采集批次', 'board': 'priority',
                    })
        return render_template('paper_library.html', **context, **view, mode=kind, q=q, source_id=source_id,
                               paper_channels=channels, collection_views=collection_views,
                               error=request.args.get('error', '')[:500], total_ranked=total, count=count,
                               items=items[(number - 1) * size:number * size], page=number, size=size, page_url=page_url,
                               screening=screening, screening_counts=counts, exclusion_topics=exclusions,
                               excluded_topic=topic, screening_url=screening_url, reading_url=reading_url, board=board, preview_ready=preview_ready,
                               tier=tier, tier_counts=tier_counts, reading=reading, reading_counts=reading_counts,
                               board_label=PERIOD_LABEL.get(period), directions=DIRECTIONS, direction=direction,
                               ranking_groups=groups, ccf=CCF, abstract_saved=request.args.get('abstract_saved', ''))

    def priority_candidates(year):
        current = library.profile_key()
        cache_key = (year, database_stamp(library.database), current)
        cached = getattr(library, '_priority_candidates_cache', None)
        if cached is not None and cached[0] == cache_key:
            return [dict(p) for p in cached[1]], cached[2]
        candidates = []
        for kind, period in [('conferences', 'year'), *(('papers', p) for p in PAPER_PERIODS)]:
            batch = library.published_board(kind, period, year)
            if batch and batch['profile_key'] == current:
                candidates.extend({**p, '_period': period} for p in library.board_ranking(batch, period))
        # The saved reading score is comparable across sources; uncertainty is not a recommendation.
        eligible = sorted((p for p in candidates if p['ai']['score'] >= 75 and
                           p['ai']['decision'] in ('read', 'skim') and p['ai']['confidence'] != 'low'),
                          key=lambda p: (-p['ai']['score'], p['ai']['confidence'] != 'high', p['title'].casefold()))
        unique = deduplicate_ranked_papers(eligible)
        library._priority_candidates_cache = (cache_key, unique, candidates)
        return [dict(p) for p in unique], candidates

    @app.post('/paper-library/state')
    def paper_library_state():
        paper_key = request.form.get('paper_key', '').strip()
        state = request.form.get('state', '').strip()
        value = request.form.get('value', '1')
        if value not in ('0', '1'):
            abort(400, '阅读状态无效')
        try:
            result = library.set_paper_state(paper_key, state, active=value == '1')
        except ValueError as problem:
            abort(400, str(problem))
        if request.headers.get('X-Requested-With') == 'fetch':
            return jsonify(ok=True, paper_key=paper_key, **result)
        next_url = request.form.get('next', '/conferences')
        if not next_url.startswith('/') or next_url.startswith('//') or any(c in next_url for c in '\r\n'):
            next_url = '/conferences'
        return redirect(next_url, code=303)

    @app.post('/paper-library/<kind>/<action>')
    def paper_library_action(kind, action):
        period, year = scope(kind, request.form)
        board = ('journals' if period == 'journals' else 'arxiv') if period in PERIOD_SOURCE else None
        target = {'period': period, 'year': year}
        if board:
            target['board'] = board
        if action not in ('collect', 'import', 'evaluate', 'evaluate_ready', 'reevaluate', 'issue', 'abstract'):
            abort(404)
        batch_id = request.form.get('batch', type=int)
        error = ''
        try:
            if action != 'collect':
                batch = library.load(batch_id)
                if batch['kind'] != kind or batch['period'] != ('year' if kind == 'conferences' else period) or batch['year'] != year:
                    abort(400, '批次与页面范围不一致')
            if action == 'abstract':
                target['_anchor'] = 'paper-collection'
                source_id, paper_id = request.form.get('group', ''), request.form.get('paper_id', '')
                library.supplement_abstract(batch_id, source_id, paper_id, request.form.get('summary', '').strip())
                queued = library.start(action='abstract', kind=kind, period=period, year=year,
                                       batch_id=batch_id, paper=(source_id, paper_id))
                target.update(abstract_saved='queued' if queued else 'pending')
            elif action == 'issue':
                target['_anchor'] = 'paper-collection'
                if library.running.is_set() or radar.running.is_set() or radar.personalizer.running.is_set():
                    raise ValueError('正在处理，请完成后再切换卷期')
                library.choose_issue(batch_id, request.form.get('group', ''), request.form.get('volume', ''), request.form.get('issue', ''))
                library.start(action='issue', kind=kind, period=period, year=year, batch_id=batch_id)
            elif not library.start(action=action, kind=kind, period=period, year=year, batch_id=batch_id,
                                   retry=request.form.get('retry') == '1'):
                raise ValueError('已有采集或评估任务，请稍后重试')
        except ValueError as problem:
            error = str(problem)
        return redirect(url_for('conference_library' if kind == 'conferences' else 'papers_library',
                                **target, **({'error': error} if error else {})), code=303)

    @app.get('/paper-library/<int:batch_id>/<document>.md')
    def paper_library_export(batch_id, document):
        if document not in ('missing', 'ranking', 'template', 'collected'):
            abort(404)
        try:
            if document == 'template':
                batch = library.load(batch_id)
                group_id = request.args.get('source', '')
                group = next((g for g in batch['groups'] if g['id'] == group_id and not g['future']), None)
                if not group:
                    abort(404)
                titles = group['missing'] or ['请替换为论文标题']
                text = '\n\n'.join(f'# {title}\n\n## 摘要\n待补充' for title in titles) + '\n'
            else:
                period = request.args.get('period')
                if period is not None and period not in PAPER_PERIODS:
                    abort(400, '论文范围无效')
                text = library.export(batch_id, missing=document == 'missing', collected=document == 'collected', period=period)
        except ValueError as problem:
            abort(400, str(problem))
        return Response(text, mimetype='text/markdown', headers={
            'Content-Disposition': f'attachment; filename="papers-{batch_id}-{document}.md"'})
