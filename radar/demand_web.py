from collections import Counter

from flask import abort, jsonify, redirect, render_template, request, url_for

from .core import parse_time
from .demand_brief import related_directions
from .demands import LEVELS, SIGNAL_TIERS, TOPICS


def _card_direction(card, selected):
    syn = card.get('synthesis') or {}
    synth_row = {
        'title': syn.get('direction_title', ''),
        'excerpt': f"{syn.get('core_tension', '')} {syn.get('paper_cut', '')}",
        'evidence': syn.get('grassroots_pulse', ''),
    }
    hits = Counter()
    for candidate in (synth_row, card['lead'], *card.get('members', [])):
        for direction in related_directions(candidate, selected):
            hits[direction] += 1
    if not hits:
        return '其他系统研究线索'
    return max(selected, key=lambda d: (hits[d], -selected.index(d))) if any(hits[d] for d in selected) else '其他系统研究线索'


def register_demand_routes(app, radar, common):
    @app.get('/demands')
    def demand_discovery():
        if radar.demands is None:
            abort(404)
        layout = request.args.get('view', 'brief')
        if layout not in ('brief', 'all'):
            abort(400, '需求页面无效')
        view = radar.demands.view(include_items=layout == 'all')
        following = request.args.get('following') == '1'
        include_seen = request.args.get('seen') == '1'
        brief = radar.demands.brief.view(following=following, include_seen=include_seen) if layout == 'brief' else None
        if brief:
            selected = radar.personalizer.load()['profile']['topics']
            grouped = {name: [] for name in [*selected, '其他系统研究线索']}
            for card in brief['cards']:
                grouped[_card_direction(card, selected)].append(card)
            brief['groups'] = {name: cards for name, cards in grouped.items() if cards}
        level, topic = request.args.get('level', 'core'), request.args.get('topic', '')
        tier = request.args.get('tier', '')
        source, state = request.args.get('source', ''), request.args.get('state', '')
        query, order = request.args.get('q', '').strip()[:200], request.args.get('order', 'priority')
        if (
            level not in ('', *LEVELS)
            or tier not in ('', *SIGNAL_TIERS)
            or topic not in ('', *TOPICS)
            or source not in ('', *[s['id'] for s in view['channels']])
            or state not in ('', 'open', 'closed', 'answered', 'case', 'feedback')
            or order not in ('priority', 'updated')
        ):
            abort(400, '需求筛选条件无效')
        rows = [
            r for r in view['items']
            if (not level or r['level'] == level)
            and (not tier or r.get('signal_tier') == tier)
            and (not source or r['source_id'] == source)
            and (not state or r['state'] == state)
            and (not query or query.casefold() in (r['title'] + r['excerpt']).casefold())
        ]
        topic_counts = Counter(t for r in rows for t in r['topics'])
        rows = [r for r in rows if not topic or topic in r['topics']]
        rows.sort(
            key=lambda r: (r['priority'], parse_time(r['updated'])) if order == 'priority' else (parse_time(r['updated']), r['priority']),
            reverse=True,
        )

        def topic_url(name):
            args = {**request.args.to_dict(), 'topic': name, 'view': 'all'}
            args.pop('page', None)
            return url_for('demand_discovery', **args)

        page = max(1, request.args.get('page', 1, type=int))
        page = min(page, max(1, (len(rows) + 19) // 20))

        def page_url(number):
            return url_for('demand_discovery', **{**request.args.to_dict(), 'page': number})

        return render_template(
            'demands.html',
            **common(),
            mode='demands',
            demand_view=view,
            rows=rows[(page - 1) * 20:page * 20],
            count=len(rows),
            page=page,
            page_url=page_url,
            layout=layout,
            brief=brief,
            following=following,
            include_seen=include_seen,
            level=level,
            tier=tier,
            topic=topic,
            source=source,
            state=state,
            query=query,
            order=order,
            levels=LEVELS,
            signal_tiers=SIGNAL_TIERS,
            demand_topics=TOPICS,
            topic_counts=topic_counts,
            topic_url=topic_url,
        )

    @app.post('/demands/collect')
    def collect_demands():
        if radar.demands is None:
            abort(404)
        started = radar.demands.start()
        return redirect(url_for('demand_discovery', view='all', busy=None if started else '1'), code=303)

    @app.post('/demands/brief')
    def update_demand_brief():
        if radar.demands is None:
            abort(404)
        started = radar.demands.brief.start()
        return redirect(url_for('demand_discovery', **({} if started else {'busy': '1'})), code=303)

    @app.post('/demands/feedback')
    def demand_feedback():
        if radar.demands is None:
            abort(404)
        try:
            theme = request.form.get('theme', '')
            action = request.form.get('action', '')
            radar.demands.brief.feedback(theme, action)
        except ValueError as error:
            abort(400, str(error))
        if request.headers.get('X-Requested-With') == 'fetch':
            return jsonify(ok=True, theme=theme, action=action)
        return redirect(url_for('demand_discovery', **({'seen': '1'} if action == 'restore' else {})), code=303)
