from collections import Counter
from itertools import groupby

from flask import abort, redirect, render_template, request, url_for

from .cloud_conferences import read_json

STATES = {'upcoming': '即将举行', 'ongoing': '进行中', 'past': '已结束'}
MATERIALS = {'slides': '讲义', 'video': '回放', 'code': '代码', 'article': '文章 / 文档'}
GUIDE_PER_TOPIC = 2
NON_EVENT_TRACKS = {'registration', 'breaks', 'experiences', 'sponsor-hosted co-located events'}


def guide_groups(ranked, directions):
    groups = [{'topic': topic, 'items': [], 'count': 0} for topic in directions]
    for group in groups:
        group['count'] = sum(group['topic'] in d['topics'] for d in ranked)
    seen = set()
    for _ in range(GUIDE_PER_TOPIC):
        for group in groups:
            candidate = next((d for d in ranked if group['topic'] in d['topics'] and d['row']['id'] not in seen), None)
            if candidate:
                group['items'].append(candidate)
                seen.add(candidate['row']['id'])
    return [group for group in groups if group['count']]


def register_cloud_conference_routes(app, radar, common):
    def module():
        if radar.cloud_conferences is None:
            abort(404)
        return radar.cloud_conferences

    @app.get('/cloud-conferences')
    @app.get('/cloud-conferences/<event_id>')
    def cloud_conferences(event_id=None):
        archive = module()
        editions = archive.read()
        event = next((e for e in editions if e['id'] == event_id), None)
        if event_id and event is None:
            abort(404)
        context = common()
        years = sorted({e['start'][:4] for e in editions}, reverse=True)
        year = event['start'][:4] if event else request.args.get('year', str(context['today'].year))
        if year not in years:
            year = years[0]
        agenda_filters = ('day', 'media', 'session', 'q', 'page', 'track')
        default_view = ('agenda' if any(request.args.get(k) for k in agenda_filters) else 'guide') if event else 'timeline'
        view = request.args.get('view', default_view)
        if view not in ({'guide', 'agenda', 'ranking'} if event else {'timeline', 'ranking'}):
            abort(400)
        selected = [e for e in editions if e['start'][:4] == year]
        regions = list(dict.fromkeys(e['region'] for e in selected))
        state, region = request.args.get('state', ''), request.args.get('region', '')
        matching = [e for e in selected if (not state or e['state'] == state) and (not region or e['region'] == region)]
        matching_ids = {e['id'] for e in matching}
        calendar = sorted((e for e in matching if e.get('parent_id') not in matching_ids), key=lambda e: e['start'])
        children = {e['id']: [child for child in matching if child.get('parent_id') == e['id']] for e in calendar}
        anchor = next((e['id'] for e in calendar if e['state'] != 'past'), calendar[-1]['id'] if calendar else '')
        months = [(key, list(rows)) for key, rows in groupby(calendar, key=lambda e: e['start'][5:7])]
        days, tracks, programmes, agenda, ranked, counts = [], [], [], [], [], Counter()
        query = request.args.get('q', '').strip()[:180]
        session_id = request.args.get('session', '')
        day, track, programme, media, topic = (request.args.get(key, '') for key in
                                                ('day', 'track', 'programme', 'media', 'topic'))
        profile = archive.ai.load()
        guide, side_events = [], []
        scope = {key: value for key, value in (('programme', programme), ('track', track)) if value}
        if event:
            rows = event['rows']
            days = sorted({r['start'][:10] for r in rows})
            tracks = sorted({tag for r in rows for tag in r['tracks']}, key=str.casefold)
            programmes = [p['name'] for p in event['programmes']]
            if programme in programmes[1:]:
                categories = Counter(r['tracks'][0] for r in rows if programme in r['programmes']
                                     and r['technical'] and r['tracks'] and r['tracks'][0].casefold() not in NON_EVENT_TRACKS)
                side_events = sorted(categories.items(), key=lambda pair: (-pair[1], pair[0].casefold()))
            scoped = [r for r in rows if (not track or track in r['tracks'])
                      and (not programme or programme in r['programmes'])]
            agenda = [r for r in scoped if (not day or r['start'].startswith(day))
                      and (not media or any(a['kind'] == media and not a['related'] for a in r['materials']))
                      and (not query or query.casefold() in ' '.join([r['title'], r['summary'], *r['people'],
                                                                    *r['tracks']]).casefold())]
            if session_id:
                agenda = [r for r in agenda if r['id'] == session_id]
        tier = request.args.get('tier', '')
        if tier not in ('', 'must', 'skim', 'adjacent'):
            tier = ''
        tier_counts = {'all': 0, 'must': 0, 'skim': 0, 'adjacent': 0}
        if view in ('guide', 'ranking'):
            docs = archive.scored_documents(
                profile,
                event_ids={event['id']} if event else {e['id'] for e in selected},
                allowed_rows={r['id'] for r in scoped} if event else None,
            )
            counts = Counter(total=len(docs), screened=sum(d['screened'] for d in docs),
                             reviewed=sum(d['reviewed'] for d in docs))
            ranked = [d for d in docs if (not topic or topic in d['topics'])
                      and (d['ai'] and d['ai']['score'] >= 50 and d['ai']['decision'] != 'skip'
                           or not d['ai'] and d['rule'] > 0)]
            ranked.sort(key=lambda d: (d['ai'] is None, -(d['ai']['score'] if d['ai'] else d['rule']),
                                       not d['reviewed'], -d['rule'], d['row']['title'].casefold()))
            if view == 'ranking':
                tier_counts['all'] = len(ranked)
                for d in ranked:
                    if d['ai']:
                        s = d['ai']['score']
                        if s >= 85:
                            tier_counts['must'] += 1
                        elif s >= 70:
                            tier_counts['skim'] += 1
                        else:
                            tier_counts['adjacent'] += 1
                if tier == 'must':
                    ranked = [d for d in ranked if d['ai'] and d['ai']['score'] >= 85]
                elif tier == 'skim':
                    ranked = [d for d in ranked if d['ai'] and 70 <= d['ai']['score'] < 85]
                elif tier == 'adjacent':
                    ranked = [d for d in ranked if d['ai'] and 50 <= d['ai']['score'] < 70]
            if view == 'guide':
                guide = guide_groups(ranked, profile['profile']['topics'])
        number = request.args.get('page', 1, type=int)
        length = len(ranked) if view == 'ranking' else len(agenda) if view == 'agenda' else 0
        pages = max(1, (length + 29) // 30)
        number = max(1, min(number, pages))
        offset = (number - 1) * 30
        args = {key: request.args[key] for key in ('year', 'q', 'day', 'track', 'programme', 'media', 'topic', 'session', 'tier')
                if key in request.args}

        origin = {k: request.args[k] for k in ('from_region', 'from_state') if request.args.get(k)}
        parent_id = event.get('parent_id') if event else None
        if parent_id and parent_id not in matching_ids:
            parent_id = None
        back_url = (url_for('cloud_conferences', year=year, region=origin.get('from_region'),
                            state=origin.get('from_state'), expand=parent_id, _anchor=parent_id or event['id'])
                    if event else None)

        def page_url(target):
            return url_for('cloud_conferences', event_id=event_id, view=view, **args, page=target, **origin)
        return render_template('cloud_conferences.html', **context, mode='cloud_conferences', event=event,
                               years=years, year=year, regions=regions, region=region, state=state, states=STATES,
                               months=months, count=len(matching), anchor=anchor, view=view, days=days, day=day,
                               tracks=tracks, track=track, programmes=programmes, programme=programme, media=media,
                               material_types=MATERIALS, query=query, topic=topic, topics=profile['profile']['topics'],
                               agenda=agenda[offset:offset+30], ranked=ranked[offset:offset+30], counts=counts,
                               tier=tier, tier_counts=tier_counts,
                               session_id=session_id, guide=guide, scope=scope, scoped_link={**scope, **origin},
                               side_events=side_events,
                               number=number, pages=pages, offset=offset, length=length, page_url=page_url,
                               children=children, origin=origin, back_url=back_url,
                               discovery=read_json(archive.discovery_file, {}).get('last_scan', {}),
                               busy=archive.running.is_set(), ranking_report=read_json(archive.report, {}))

    @app.post('/cloud-conferences/update')
    def update_cloud_conferences():
        archive = module()
        event_id = request.form.get('event_id') or None
        if event_id and event_id not in archive.events:
            abort(404)
        ranking = request.form.get('action') == 'rank'
        started = archive.start(event_id, ranking_only=ranking)
        view = request.form.get('view')
        args = {'event_id': event_id, 'view': 'ranking' if ranking else
                view if event_id and view in ('guide', 'agenda') else 'guide' if event_id else 'timeline'}
        if not event_id and request.form.get('year', '').isdigit():
            args['year'] = request.form['year']
        args.update({k: request.form[k] for k in ('from_region', 'from_state', 'programme', 'track') if request.form.get(k)})
        if not started:
            args['busy'] = '1'
        return redirect(url_for('cloud_conferences', **args), code=303)
