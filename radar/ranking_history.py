"""Calendar editions and persistent rankings; published editions never change."""

from calendar import monthrange
from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
import sqlite3
import threading

from .entry_cache import DATES, packed
from .model_news import EXISTING_FAMILIES, model_event, model_markdown
from .ranking import BOARDS, ranking_candidates, ranking_time, research_ranking

LABELS = {1: '日榜', 7: '周榜', 30: '月榜'}


def editions(days, now, zone, settings):
    today = now.astimezone(zone).date()
    if days == 1:
        earliest = date.fromisoformat(settings['daily_since'])
        starts = [today - timedelta(days=i) for i in range(max(1, (today - earliest).days + 1))]
    elif days == 7:
        monday = today - timedelta(days=today.weekday())
        earliest = min(monday, max(date.fromisoformat(settings['week_since']), monday - timedelta(days=7)))
        starts = [monday - timedelta(days=7 * i) for i in range((monday - earliest).days // 7 + 1)]
    elif days == 30:
        first = today.replace(day=1)
        earliest = date.fromisoformat(settings['month_since']).replace(day=1)
        starts = []
        while first >= earliest:
            starts.append(first)
            first = (first - timedelta(days=1)).replace(day=1)
    else:
        raise ValueError('无效的榜单类型')
    result = []
    for start in starts:
        end = start + timedelta(days=1 if days == 1 else 7 if days == 7 else monthrange(start.year, start.month)[1])
        start_at = datetime.combine(start, time.min, zone)
        end_at = datetime.combine(end, time.min, zone)
        due = end_at - timedelta(minutes=1)
        label = (f'{start:%Y年%m月} · 月榜' if days == 30 else
                 f'{start:%Y-%m-%d} 日榜' if days == 1 else
                 f'{start:%Y年%m月}周榜 · {start:%m/%d}—{end - timedelta(days=1):%m/%d}')
        result.append({'key': start.isoformat(), 'days': days, 'start': start_at, 'end': end_at,
                       'due': due, 'label': label, 'closed': now >= due})
    return result


def period_entries(entries, edition, now, paper_scope='first'):
    return [e for e in entries if (stamp := ranking_time(e, paper_scope)[0]) is not None
            and edition['start'] <= stamp < edition['end'] and stamp <= now and e['date'] <= now]


class RankingHistory:
    def __init__(self, radar):
        self.radar = radar
        self.database = radar.data_dir / 'ranking-history.sqlite3'
        self.running = threading.Event()
        self.progress = ''
        with closing(sqlite3.connect(self.database, timeout=15)) as db, db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('''CREATE TABLE IF NOT EXISTS editions (
                days INTEGER NOT NULL, start TEXT NOT NULL, ecosystem TEXT NOT NULL,
                paper_scope TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(days,start,ecosystem,paper_scope))''')

    def options(self, days, now):
        return editions(days, now, self.radar.zone, self.radar.config['ranking_schedule'])

    def status(self):
        return {'running': self.running.is_set(), 'progress': self.progress,
                'revision': str(self.database.stat().st_mtime_ns)}

    def resolve(self, days, key, now):
        options = self.options(days, now)
        edition = next((p for p in options if p['key'] == key), None) if key else options[0] if options else None
        if edition is None:
            raise ValueError('该期榜单不在允许回看的范围内')
        return edition, options

    def load(self, edition, ecosystem='', paper_scope='first'):
        with closing(sqlite3.connect(self.database)) as db:
            row = db.execute('SELECT payload FROM editions WHERE days=? AND start=? AND ecosystem=? AND paper_scope=?',
                             (edition['days'], edition['key'], ecosystem, paper_scope)).fetchone()
        if not row:
            return None
        result = json.loads(row[0])
        for item in result['entries']:
            for field in DATES:
                if item.get(field):
                    item[field] = datetime.fromisoformat(item[field])
        return result

    def view(self, edition, entries, now, ecosystem='', paper_scope='first', persist=False):
        saved = self.load(edition, ecosystem, paper_scope)
        if saved and saved['state'] == 'published':
            return saved
        items = period_entries(entries, edition, now, paper_scope)
        if self.radar.config.get('paper_library'):
            items = [e for e in items if e['category'] != '论文']
        if ecosystem:
            items = [e for e in items if ecosystem in e['ecosystems']]
        anchor = min(now, edition['end'] - timedelta(microseconds=1))
        candidates = ranking_candidates(items, anchor, paper_scope)
        evaluated = sum(bool(e.get('ai')) for e in candidates)
        state = 'published' if edition['closed'] and evaluated == len(candidates) else 'waiting' if edition['closed'] else 'preview'
        result = {'state': state, 'entries': items, 'created': now.isoformat(),
                  'rebuilt': edition['end'] <= now,
                  'profile': self.radar.personalizer.context(self.radar.personalizer.load()),
                  'coverage': {'eligible': len(candidates), 'evaluated': evaluated,
                               'pending': len(candidates) - evaluated}}
        if edition['closed'] and persist:
            self.save(edition, ecosystem, paper_scope, result)
        return result

    def save(self, edition, ecosystem, scope, result):
        key = (edition['days'], edition['key'], ecosystem, scope)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            existing = db.execute('SELECT payload FROM editions WHERE days=? AND start=? AND ecosystem=? AND paper_scope=?', key).fetchone()
            if not existing or json.loads(existing[0])['state'] != 'published':
                db.execute('INSERT OR REPLACE INTO editions VALUES(?,?,?,?,?)', (*key, packed(result)))

    def model_view(self, edition, entries, now, ecosystem='', health=(), persist=False):
        saved = self.load(edition, ecosystem, 'models')
        if saved:
            return saved
        items = [e for e in period_entries(entries, edition, now) if model_event(e)
                 and (not ecosystem or ecosystem in e['ecosystems'])]
        sources = [s for s in health if s.get('enabled', True) and
                   (s.get('model_family') or s['id'] in EXISTING_FAMILIES) and
                   (not ecosystem or s.get('ecosystem') == ecosystem)]
        from .core import parse_time
        checked = bool(sources) and all(
            not s.get('error') and s.get('succeeded') and parse_time(s['succeeded']) >= edition['due']
            for s in sources)
        state = ('published' if checked else 'waiting') if edition['closed'] else 'preview'
        result = {'state': state, 'entries': items, 'created': now.isoformat(), 'rebuilt': edition['end'] <= now}
        if state == 'published' and persist:
            self.save(edition, ecosystem, 'models', result)
        return result

    def boards(self, data, edition, now, ecosystem='', paper_scope='first'):
        # Frozen entries carry their original assessments, independent of future profile edits.
        anchor = min(datetime.fromisoformat(data['created']), edition['end'] - timedelta(microseconds=1))
        entries = data['entries']
        result = []
        for board in BOARDS:
            if self.radar.config.get('paper_library') and board['paper']:
                continue
            items = [e for e in entries if (e['category'] == '论文') == board['paper']]
            candidates = ranking_candidates(items, anchor, paper_scope)
            result.append({**board, 'ranking': research_ranking(items, anchor, paper_scope=paper_scope),
                           'count': len(items), 'awaiting': sum(e['category'] == '论文' and not e['summary'] for e in items),
                           'pending': sum(not e.get('ai') for e in candidates)})
        return result

    def refresh(self, now=None):
        from .core import utcnow
        now = now or utcnow()
        entries = self.radar.entries()
        health = self.radar.source_health()
        for days in LABELS:
            for edition in self.options(days, now):
                if edition['closed']:
                    for ecosystem in ('', '国内生态'):
                        self.view(edition, entries, now, ecosystem, persist=True)
                        self.model_view(edition, entries, now, ecosystem, health, persist=True)

    def evaluate_due(self, now):
        """Run synchronously under the daily collection lock."""
        self.running.set()
        self.progress = '正在检查到期榜单'
        processed = 0
        try:
            self.refresh(now)
            entries = self.radar.entries()
            for days in LABELS:
                for edition in self.options(days, now):
                    if not edition['closed'] or not self.view(edition, entries, now)['coverage']['pending']:
                        continue
                    self.progress = f"正在更新 {edition['label']}"
                    result = self.radar.personalizer.run(automatic=True, days=days, ranking_period=edition,
                                                        retry_failed=True, refresh_rankings=False)
                    processed += result['processed']
                    entries = self.radar.entries()
                    pending = self.view(edition, entries, now, persist=True)['coverage']['pending']
                    self.view(edition, entries, now, '国内生态', persist=True)
                    if result['status'] != 'ok':
                        return {**result, 'processed': processed}
                    if pending:
                        return {'status': 'waiting', 'processed': processed}
            return {'status': 'ok', 'processed': processed}
        finally:
            self.progress = ''
            self.running.clear()

    def export(self, edition, data, ecosystem='', paper_scope='first', model_data=None):
        import re
        escape = lambda text: re.sub(r'([\\`*{}\[\]<>#])', r'\\\1', text)
        lines = [f"# 研究热榜 · {edition['label']}", '',
                 f"统计日期：{edition['start']:%Y-%m-%d} 至 {edition['end'] - timedelta(days=1):%Y-%m-%d}；时区：{self.radar.zone.key}。", '',
                 f"状态：{ {'published': '已归档', 'waiting': '待评估', 'preview': '本期预览'}[data['state']] }；生成时间：{data['created']}。", '',
                 f"生态：{ecosystem or '全部生态'}；已评估 {data['coverage']['evaluated']} 条；待评估 {data['coverage']['pending']} 条。", '']
        if data['rebuilt']:
            lines += ['此榜由现有资料与已保存的 AI 评估重建，不代表当时已经发布。', '']
        for board in self.boards(data, edition, None, ecosystem, paper_scope):
            lines += [f"## {board['title']}", '']
            for item in board['ranking']:
                ai = item['ai']
                lines += [f"### {item['rank']}. [{escape(item['title'])}](<{item['url']}>)", '',
                          f"来源：{item['source']}；相关度：{ai['score']}/100。", '',
                          ai['summary'], '', f"与你相关：{ai['reason']}", '', f"建议核验：{ai['next_step']}", '']
        models = model_data or data
        lines += model_markdown(models['entries'], self.radar.zone)
        if model_data:
            lines += [f"模型榜状态：{ {'published':'已归档', 'waiting':'待来源检查', 'preview':'本期预览'}[models['state']] }", '']
        return '\n'.join(lines)
