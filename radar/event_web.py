from flask import abort, redirect, render_template, request, url_for

from .events import TOPICS, COMPANIES, EVENT_KINDS, CLOSED_STATES


def register_event_routes(app, radar, common):
    @app.get('/events')
    def beijing_events():
        if radar.events is None:
            abort(404)
        view = radar.events.view()
        topic = request.args.get('topic', '')
        fee = request.args.get('fee', '')
        scope = request.args.get('scope', 'upcoming')
        access = request.args.get('access', '')
        kind = request.args.get('kind', '')
        company = request.args.get('company', '')
        registration = request.args.get('registration', '')
        query = request.args.get('q', '').strip()[:200]
        if topic not in ('', *TOPICS) or fee not in ('', 'free', 'paid', 'mixed', 'unknown') or scope not in ('upcoming', 'past', 'all') or access not in ('', 'review', 'student') or kind not in ('', 'small', *EVENT_KINDS) or company not in ('', 'big', *COMPANIES) or registration not in ('', 'available'):
            abort(400, '活动筛选条件无效')
        rows = [e for e in view['events'] if (scope == 'all' or e['past'] == (scope == 'past')) and
                (not registration or e['registration_url'] and not e['past'] and
                 e['registration_status'] not in (*CLOSED_STATES, '已取消', '已结束')) and
                (not topic or topic in e['topics']) and (not fee or e['fee'] == fee) and
                (not access or (e['restricted'] if access == 'review' else e['student_friendly'])) and
                (not kind or (e['event_kind'] in ('meetup', 'workshop') if kind == 'small' else e['event_kind'] == kind)) and
                (not company or (bool(e['companies']) if company == 'big' else company in e['companies'])) and (not query or query.casefold() in
                (e['title'] + e['description'] + e['venue'] + e['organizer']).casefold())]
        return render_template('events.html', **common(), mode='events', event_view=view,
                               event_rows=rows, topic=topic, fee=fee, scope=scope, access=access, query=query, event_topics=TOPICS,
                               kind=kind, company=company, registration=registration,
                               event_kinds=EVENT_KINDS, event_companies=COMPANIES)

    @app.post('/events/collect')
    def collect_beijing_events():
        if radar.events is None:
            abort(404)
        started = radar.events.start()
        return redirect(url_for('beijing_events', **({} if started else {'busy': '1'})), code=303)
