"""Unified Daily Brief (/brief) and Cross-Module Global Search (/search)."""

from datetime import timedelta

from flask import render_template, request

from .core import parse_time, utcnow
from .entry_cache import database_stamp
from .paper_library import PAPER_PERIODS, balanced_papers, deduplicate_ranked_papers
from .personalization import DIRECTIONS, terms


def _collect_papers(radar, year):
    """Collect deduplicated ranked papers across conferences, journals, and arXiv (cached)."""
    lib = radar.paper_library
    if not radar.config.get('paper_library') or lib is None:
        return []
    cache_key = (year, database_stamp(lib.database), database_stamp(radar.personalizer.database), lib.profile_key())
    cached = getattr(lib, '_hub_papers_cache', None)
    if cached is not None and cached[0] == cache_key:
        return cached[1]
    candidates = []
    for kind, period in [('conferences', 'year'), *(('papers', p) for p in PAPER_PERIODS)]:
        batch = lib.published_board(kind, period, year)
        if batch:
            for item in lib.board_ranking(batch, period):
                candidates.append({**item, '_kind': kind, '_period': period})
        else:
            view = lib.view(kind, period, year)
            for item in view.get('ready_preview', []):
                candidates.append({**item, '_kind': kind, '_period': period, '_preview': True})
    candidates.sort(key=lambda p: (-p.get('ai', {}).get('score', 0), p['title'].casefold()))
    unique = deduplicate_ranked_papers(candidates)
    lib._hub_papers_cache = (cache_key, unique)
    return unique


def _tokens(query):
    return [t for t in query.casefold().split() if t]


def _matches_all(text, tokens):
    hay = text.casefold()
    return all(tok in hay for tok in tokens)


def _is_read_before_today(read_at, today_date, zone):
    dt = parse_time(read_at)
    if dt is None:
        return True
    return dt.astimezone(zone).date() < today_date


def _paper_freshness(paper, now):
    dt = parse_time(paper.get('date'))
    period = paper.get('_period', '')
    age_days = (now - dt).total_seconds() / 86400 if dt else None
    if (age_days is not None and age_days <= 14) or period == 'arxiv-week':
        bonus = 4
    elif (age_days is not None and age_days <= 30) or period in ('arxiv-month', 'journals'):
        bonus = 2
    else:
        bonus = 0
    ts = dt.timestamp() if dt else 0.0
    return bonus, ts


def _select_daily_papers(radar, now, year, states, stars):
    candidates = []
    for paper in _collect_papers(radar, year):
        ai = paper.get('ai')
        if not (ai and ai['score'] >= 75 and ai['decision'] in ('read', 'skim') and ai['confidence'] != 'low'):
            continue
        key = radar.paper_library.paper_state_key(paper)
        if key in stars or states.get(key) == 'read':
            continue
        bonus, ts = _paper_freshness(paper, now)
        candidates.append({**paper, 'state_key': key, '_fresh_bonus': bonus, '_paper_ts': ts})
    candidates.sort(key=lambda p: (
        -(p['ai']['score'] + p['_fresh_bonus']), -p['_paper_ts'], -p['ai']['score'], p['title'].casefold(),
    ))
    return balanced_papers(candidates)


def _select_daily_news(candidates, recent_cutoff, limit=6, max_per_source=2):
    """Rank 7-day news with soft freshness boost and per-source diversity cap."""
    ranked = sorted(
        candidates,
        key=lambda e: (
            e['ai']['score'] + (8 if e['date'] >= recent_cutoff else 0),
            e['ai']['score'],
            e['date'],
        ),
        reverse=True,
    )
    selected = []
    overflow = []
    counts = {}
    for item in ranked:
        src = item.get('source_id') or item.get('source') or ''
        if counts.get(src, 0) < max_per_source:
            selected.append(item)
            counts[src] = counts.get(src, 0) + 1
            if len(selected) >= limit:
                return selected
        else:
            overflow.append(item)
    return (selected + overflow)[:limit]


def register_hub_routes(app, radar, common):
    @app.get('/brief')
    def daily_brief():
        context = common()
        now = utcnow()
        today = context['today']
        year = today.year

        # 1. Top tech & model updates (last 7 days; auto-hide items read before today;
        # prioritize latest 2 days, then backfill with unread items within 7 days)
        today_date = today.date()
        entries = radar.entries(stale_ok=radar.is_collecting())
        cutoff_7d = (today - timedelta(days=6)).replace(hour=0, minute=0, second=0, microsecond=0)
        recent_cutoff = (today - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        news_candidates = [
            e for e in entries
            if e['category'] != '论文' and e['date'] <= now and e['date'] >= cutoff_7d
            and e.get('ai') and e['ai']['score'] >= 50
            and e['ai']['decision'] in ('read', 'skim')
            and e['ai']['confidence'] != 'low'
            and not (e['read'] and _is_read_before_today(e.get('read_modified'), today_date, radar.zone))
        ]
        top_news = _select_daily_news(news_candidates, recent_cutoff, limit=6, max_per_source=2)
        unread_news_count = sum(not e['read'] for e in news_candidates)

        # 2. Keep the paper lineup fixed after the first visit of the day.
        top_papers = []
        lib = radar.paper_library
        if radar.config.get('paper_library') and lib is not None:
            states, stars = lib.paper_states(), lib.starred_papers()
            selection = lib.daily_paper_selection(today_date, lambda: _select_daily_papers(radar, now, year, states, stars))
            top_papers = [{**p, 'reading_state': states.get(p['state_key'], ''), 'starred': p['state_key'] in stars}
                          for p in selection]

        # 3. Fresh demand themes
        demand_cards = []
        fresh_demands = 0
        if radar.demands is not None:
            brief_view = radar.demands.brief.view(following=False, include_seen=False)
            demand_cards = brief_view.get('cards', [])[:4]
            fresh_demands = brief_view.get('fresh', len(demand_cards))

        # 4. Upcoming Beijing events
        upcoming_events = []
        if radar.events is not None:
            ev_view = radar.events.view()
            upcoming_events = [e for e in ev_view.get('events', []) if not e.get('past')][:4]

        # 5. Upcoming / ongoing cloud conferences
        upcoming_confs = []
        if radar.cloud_conferences is not None:
            confs = radar.cloud_conferences.read()
            upcoming_confs = sorted(
                (c for c in confs if c.get('state') in ('ongoing', 'upcoming')),
                key=lambda c: c.get('start', ''),
            )[:4]

        profile = radar.personalizer.load()['profile']
        quick_topics = [t for t in profile.get('topics', []) if t in DIRECTIONS]
        quick_keywords = terms(profile.get('keywords', ''))[:8]

        return render_template(
            'brief.html',
            **context,
            mode='brief',
            top_news=top_news,
            unread_news_count=unread_news_count,
            top_papers=top_papers,
            demand_cards=demand_cards,
            fresh_demands=fresh_demands,
            upcoming_events=upcoming_events,
            upcoming_confs=upcoming_confs,
            quick_topics=quick_topics,
            quick_keywords=quick_keywords,
        )

    @app.get('/saved')
    def saved_items():
        context = common()
        year = context['today'].year

        entries = radar.entries(stale_ok=radar.is_collecting())
        saved_news = [e for e in entries if e.get('important')]
        saved_news.sort(
            key=lambda e: ((e.get('ai') or {}).get('score', 0), e['date']),
            reverse=True,
        )

        saved_papers = []
        lib = radar.paper_library
        if radar.config.get('paper_library') and lib is not None:
            states = lib.paper_states()
            starred_keys = lib.starred_papers()
            if starred_keys:
                all_papers = _collect_papers(radar, year)
                for p in all_papers:
                    sk = lib.paper_state_key(p)
                    if sk in starred_keys:
                        saved_papers.append({**p, 'state_key': sk, 'reading_state': states.get(sk, ''), 'starred': True})

        return render_template(
            'saved.html',
            **context,
            mode='saved',
            saved_news=saved_news,
            saved_papers=saved_papers,
        )

    @app.get('/search')
    def global_search():
        context = common()
        query = request.args.get('q', '').strip()[:200]
        scope = request.args.get('scope', 'all')
        if scope not in ('all', 'news', 'papers', 'demands', 'conferences', 'events'):
            scope = 'all'

        profile = radar.personalizer.load()['profile']
        quick_topics = [t for t in profile.get('topics', []) if t in DIRECTIONS]
        quick_keywords = terms(profile.get('keywords', ''))[:10]

        results = {'news': [], 'papers': [], 'demands': [], 'conferences': [], 'events': []}
        counts = {k: 0 for k in results}
        toks = _tokens(query)

        if toks:
            # If user clicked a Direction name, expand matching to its terms as OR
            direction_terms = DIRECTIONS.get(query, {}).get('terms', ())

            def hit(text):
                if direction_terms:
                    low = text.casefold()
                    return query.casefold() in low or any(t in low for t in direction_terms)
                return _matches_all(text, toks)

            if scope in ('all', 'news'):
                entries = radar.entries(stale_ok=radar.is_collecting())
                matched = [
                    e for e in entries
                    if e['category'] != '论文' and hit(
                        f"{e['title']} {e['summary']} {(e.get('ai') or {}).get('title', '')} "
                        f"{(e.get('ai') or {}).get('summary', '')} {' '.join(e['sources'])}"
                    )
                ]
                matched.sort(
                    key=lambda e: ((e.get('ai') or {}).get('score', 0), e['score'], e['date']),
                    reverse=True,
                )
                counts['news'] = len(matched)
                results['news'] = matched[:(30 if scope == 'news' else 8)]

            if scope in ('all', 'papers'):
                papers = _collect_papers(radar, context['today'].year)
                matched = [
                    p for p in papers
                    if hit(
                        f"{p['title']} {p.get('summary', '')} {(p.get('ai') or {}).get('reason', '')} "
                        f"{' '.join(p.get('sources', []))}"
                    )
                ]
                counts['papers'] = len(matched)
                results['papers'] = matched[:(30 if scope == 'papers' else 8)]

            if scope in ('all', 'demands') and radar.demands is not None:
                d_view = radar.demands.view(include_items=True)
                matched = [
                    r for r in d_view['items']
                    if hit(f"{r['title']} {r.get('excerpt', '')} {r.get('source_name', '')} {' '.join(r.get('topics', []))}")
                ]
                matched.sort(key=lambda r: (r['priority'], parse_time(r['updated'])), reverse=True)
                counts['demands'] = len(matched)
                results['demands'] = matched[:(30 if scope == 'demands' else 8)]

            if scope in ('all', 'conferences') and radar.cloud_conferences is not None:
                matched = []
                for conf in radar.cloud_conferences.read():
                    for row in conf.get('rows', []):
                        if not row.get('technical'):
                            continue
                        if hit(f"{row['title']} {row.get('summary', '')} {' '.join(row.get('people', []))} {' '.join(row.get('tracks', []))}"):
                            matched.append({**row, 'event_id': conf['id'], 'event_name': conf['name']})
                counts['conferences'] = len(matched)
                results['conferences'] = matched[:(30 if scope == 'conferences' else 8)]

            if scope in ('all', 'events') and radar.events is not None:
                ev_view = radar.events.view()
                matched = [
                    e for e in ev_view.get('events', [])
                    if hit(f"{e['title']} {e.get('venue', '')} {e.get('organizer', '')} {e.get('description', '')}")
                ]
                counts['events'] = len(matched)
                results['events'] = matched[:(20 if scope == 'events' else 6)]

        total_hits = sum(counts.values())
        return render_template(
            'search.html',
            **context,
            mode='search',
            query=query,
            scope=scope,
            results=results,
            counts=counts,
            total_hits=total_hits,
            quick_topics=quick_topics,
            quick_keywords=quick_keywords,
        )
