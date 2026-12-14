"""Paper catalogues, abstract supplements and rankings for scored papers."""

from contextlib import contextmanager
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading

from .core import atomic_text, collection_lock, parse_time, utcnow
from .entry_cache import database_stamp
from .personalization import fingerprint, packed
from .topics import canonical_url, plain, safe_url, title_key
from .materials import GENERATED_MARKDOWN, checked_folder, folder_parts
from .papers import journal_issue_order

KINDS = {'conferences': '年度会议论文', 'papers': '全部论文（预印本与期刊）'}
PAPER_PERIODS = ('journals', 'arxiv-month', 'arxiv-week')
PERIOD_SOURCE = {period: ('journal' if period == 'journals' else 'arxiv') for period in PAPER_PERIODS}
PERIOD_LABEL = {'journals': '期刊总榜', 'arxiv-month': 'arXiv 月榜', 'arxiv-week': 'arXiv 周榜'}
STATUS = {'waiting': '等待补齐', 'ready': '已收齐，等待评估', 'evaluating': '正在评估',
          'published': '排名完成', 'budget': '等待明日预算', 'error': '评估失败',
          'disabled': '请配置并启用模型', 'missing_key': '请检查模型密钥',
          'busy': '模型正在处理其他任务', 'day_changed': '已跨零点，等待继续'}
JOURNAL_CATALOGUE_BASIS = '采用 Crossref 最新已登记卷期。Early Access 单独处理。'


def catalogue_warning(warning):
    # The batch already reports its current missing-abstract count after supplements.
    return re.sub(r'\d+ 篇(?:仅提供标题与作者，未取得摘要；不会补写内容|尚无公开摘要，保留待补查；不会按低相关直接略过)。',
                  '', warning or '').strip()


def same_ranked_paper(a, b):
    a_doi, b_doi = a.get('paper', {}).get('doi'), b.get('paper', {}).get('doi')
    if a_doi and b_doi:
        return a_doi == b_doi
    url = canonical_url(a['url'])
    return bool((url and url == canonical_url(b['url'])) or
                (title_key(a['title']) == title_key(b['title']) and set(a['authors']) & set(b['authors'])))


def deduplicate_ranked_papers(candidates):
    """Deduplicate pre-sorted ranked papers in O(N) with same_ranked_paper semantics."""
    seen_dois = set()
    seen_urls = {}
    seen_titles = {}
    unique = []
    for item in candidates:
        doi = (item.get('paper') or {}).get('doi') or ''
        url = canonical_url(item['url'])
        tkey = title_key(item['title'])
        authors = set(item.get('authors') or ())
        if doi and doi in seen_dois:
            continue
        if url and any(not (doi and prev_doi) for prev_doi in seen_urls.get(url, ())):
            continue
        if authors and any(
            not (doi and prev_doi) and (authors & prev_authors)
            for prev_doi, prev_authors in seen_titles.get(tkey, ())
        ):
            continue
        if doi:
            seen_dois.add(doi)
        if url:
            seen_urls.setdefault(url, []).append(doi)
        if authors:
            seen_titles.setdefault(tkey, []).append((doi, authors))
        unique.append(item)
    return unique


def balanced_papers(ranked):
    """Select up to five papers while preserving the caller's ranking order."""
    counts = {}
    selected = set()
    for cap in (1, 2, 5):
        for index, paper in enumerate(ranked):
            if index in selected:
                continue
            period = paper['_period']
            source = 'arxiv' if period.startswith('arxiv-') else period
            if counts.get(source, 0) >= cap:
                continue
            selected.add(index)
            counts[source] = counts.get(source, 0) + 1
            if len(selected) == 5:
                return [ranked[i] for i in sorted(selected)]
    return [ranked[i] for i in sorted(selected)]


def read_markdown(path):
    """Each level-one heading is a title; a level-two 摘要/Abstract holds its abstract."""
    if path.is_symlink() or path.stat().st_size > 5_000_000:
        raise ValueError('不读取符号链接或超过 5 MB 的 Markdown')
    text = path.read_text(encoding='utf-8-sig')
    papers, errors = [], []
    blocks = re.split(r'^#\s+(.+?)\s*$', text, flags=re.M)
    if len(blocks) == 1 and text.strip():
        raise ValueError('未找到一级标题；请使用模板中的 # 论文标题 和 ## 摘要')
    for index in range(1, len(blocks), 2):
        title, body = blocks[index].strip(), blocks[index + 1]
        abstract = re.search(r'^##\s+(?:摘要|Abstract)\s*\n(.*?)(?=^##\s|\Z)', body, re.M | re.S | re.I)
        summary = abstract[1].strip() if abstract else ''
        summary = plain(summary)
        if not summary or summary in ('待补充', '完整摘要……', 'TODO'):
            errors.append(f'{path.name}：{title} 缺少摘要')
            continue
        if not title or len(title) > 2000 or len(summary) > 100000:
            errors.append(f'{path.name}：标题或摘要长度无效')
            continue
        doi = re.search(r'^DOI[：:]\s*(\S+)', body, re.M | re.I)
        link = re.search(r'^(?:URL|链接)[：:]\s*(\S+)', body, re.M | re.I)
        value = {'title': title, 'summary': summary, 'doi': doi[1].removeprefix('https://doi.org/').lower() if doi else '',
                 'url': safe_url(link[1]) if link else '', 'file': path.name}
        original = re.search(r'^(?:原目录标题|Original-Title)[：:][ \t]*([^\r\n]*)', body, re.M | re.I)
        if original:
            if not original[1].strip() or len(original[1]) > 2000:
                errors.append(f'{path.name}：{title} 的原目录标题无效')
                continue
            value['original_title'] = original[1].strip()
        if value['doi'] and not re.fullmatch(r'10\.\d{4,9}/\S+', value['doi']):
            errors.append(f'{path.name}：{title} 的 DOI 格式无效')
            continue
        if link and not value['url']:
            errors.append(f'{path.name}：{title} 的链接格式无效')
            continue
        papers.append(value)
    return papers, errors


class PaperLibrary:
    def __init__(self, radar):
        self.radar = radar
        self.database = radar.data_dir / 'paper-library.sqlite3'
        self.materials_root = radar.materials_root
        self.running = threading.Event()
        self._start_lock = threading.Lock()
        self.progress = ''
        with self.db() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.executescript('''CREATE TABLE IF NOT EXISTS batches (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, period TEXT NOT NULL, year INTEGER NOT NULL,
                cutoff TEXT NOT NULL, start TEXT NOT NULL, status TEXT NOT NULL,
                groups_json TEXT NOT NULL, papers_json TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
                ranking_json TEXT, profile_key TEXT, published_at TEXT);
                CREATE INDEX IF NOT EXISTS batch_scope ON batches(kind,period,year,id);
                CREATE TABLE IF NOT EXISTS paper_states (
                    paper_key TEXT PRIMARY KEY, state TEXT NOT NULL, updated TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_stars (
                    paper_key TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS daily_paper_selection (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    day TEXT NOT NULL, papers_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS paper_abstracts (
                    source_id TEXT NOT NULL, paper_id TEXT NOT NULL, summary TEXT NOT NULL,
                    PRIMARY KEY (source_id, paper_id));''')
            if 'input_key' not in {row['name'] for row in db.execute('PRAGMA table_info(batches)')}:
                db.execute('ALTER TABLE batches ADD COLUMN input_key TEXT')
            has_legacy_stars = db.execute("SELECT 1 FROM paper_states WHERE state='star' LIMIT 1").fetchone() is not None
            legacy_rows = db.execute(
                "SELECT id,groups_json FROM batches WHERE groups_json GLOB '*conferences/20[0-9][0-9]/*' "
                "OR groups_json GLOB '*arxiv/20[0-9][0-9]/*' OR groups_json LIKE '%journals/%'"
            ).fetchall()
            if has_legacy_stars or legacy_rows:
                db.execute('BEGIN IMMEDIATE')
                if has_legacy_stars:
                    db.execute("INSERT OR IGNORE INTO paper_stars SELECT paper_key FROM paper_states WHERE state='star'")
                    db.execute("DELETE FROM paper_states WHERE state='star'")
                # Migrate any legacy group folder paths (e.g. conferences/2026/OSDI -> conferences/OSDI/2026).
                for row in legacy_rows:
                    groups = json.loads(row['groups_json'])
                    changed = False
                    for group in groups:
                        folder = self.group_folder(group)
                        if group.get('folder') != folder:
                            group['folder'] = folder
                            changed = True
                    if changed:
                        db.execute('UPDATE batches SET groups_json=? WHERE id=?', (packed(groups), row['id']))
        with collection_lock(radar.data_dir / 'personalization.lock') as acquired:
            if acquired:
                with self.db() as db:
                    db.execute("UPDATE batches SET status='error',message='上次评估被中断，已保留缓存，请继续 / 重试。' WHERE status='evaluating'")
                self.backfill_score_keys()
                self.publish_cached_waiting_batches()

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.database, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def paper_state_key(item):
        doi = (item.get('paper') or {}).get('doi')
        if doi:
            return 'doi:' + doi.lower()
        url = canonical_url(item.get('url', ''))
        if url:
            return 'url:' + url
        return 'title:' + title_key(item.get('title', ''))

    def paper_states(self):
        with self.db() as db:
            return {row['paper_key']: row['state'] for row in db.execute('SELECT paper_key,state FROM paper_states')}

    def starred_papers(self):
        with self.db() as db:
            return {row['paper_key'] for row in db.execute('SELECT paper_key FROM paper_stars')}

    def daily_paper_selection(self, day, select):
        day = day.isoformat()
        with self.db() as db:
            saved = db.execute('SELECT day,papers_json FROM daily_paper_selection WHERE id=1').fetchone()
        if saved and saved['day'] >= day:
            return json.loads(saved['papers_json'])
        papers = select()
        with self.db() as db:
            db.execute('''INSERT INTO daily_paper_selection VALUES (1,?,?)
                          ON CONFLICT(id) DO UPDATE SET day=excluded.day, papers_json=excluded.papers_json
                          WHERE daily_paper_selection.day < excluded.day''', (day, packed(papers)))
            return json.loads(db.execute('SELECT papers_json FROM daily_paper_selection WHERE id=1').fetchone()[0])

    def set_paper_state(self, paper_key, state, active=True):
        if not isinstance(paper_key, str) or not 1 <= len(paper_key) <= 300:
            raise ValueError('论文标识无效')
        if state not in ('read', 'star', 'skip'):
            raise ValueError('阅读状态无效')
        with self.db() as db:
            if state == 'star':
                if active:
                    db.execute('INSERT OR IGNORE INTO paper_stars VALUES(?)', (paper_key,))
                else:
                    db.execute('DELETE FROM paper_stars WHERE paper_key=?', (paper_key,))
            elif active:
                db.execute('INSERT OR REPLACE INTO paper_states VALUES(?,?,?)',
                           (paper_key, state, utcnow().isoformat()))
            else:
                db.execute('DELETE FROM paper_states WHERE paper_key=? AND state=?', (paper_key, state))
            reading = db.execute('SELECT state FROM paper_states WHERE paper_key=?', (paper_key,)).fetchone()
            starred = db.execute('SELECT 1 FROM paper_stars WHERE paper_key=?', (paper_key,)).fetchone()
        return {'reading_state': reading['state'] if reading else '', 'starred': starred is not None}

    def load(self, batch_id):
        with self.db() as db:
            row = db.execute('SELECT * FROM batches WHERE id=?', (batch_id,)).fetchone()
        if not row:
            raise ValueError('找不到论文批次')
        result = dict(row)
        for field in ('groups', 'papers', 'ranking'):
            result[field] = json.loads(result.pop(field + '_json') or '[]')
        for group in result['groups']:
            group['folder'] = self.group_folder(group)
        return result

    def latest(self, kind, period, year):
        with self.db() as db:
            row = db.execute('SELECT id FROM batches WHERE kind=? AND period=? AND year=? ORDER BY id DESC LIMIT 1',
                             (kind, period, year)).fetchone()
        return self.load(row[0]) if row else None

    def profile_key(self):
        ai = self.radar.personalizer
        cfg = ai.load()
        from .personalization import PAPER_PROMPT
        return fingerprint([PAPER_PROMPT, ai.context(cfg), {k: cfg['settings'][k] for k in ('base_url', 'model', 'json_mode')}])

    def scopes(self, kind, year, cutoff, period=None):
        sources = [s for s in self.radar.sources if s.get('enabled', True)]
        if kind == 'conferences':
            return [s for s in sources if s['kind'] == 'conference' and s['year'] == year]
        allowed = (PERIOD_SOURCE[period],) if period in PERIOD_SOURCE else ('arxiv', 'journal')
        return [s for s in sources if s['kind'] in allowed]

    def completed_conferences(self, year):
        # Cache result by (year, latest published_at stamp) to avoid repeated full-table scans.
        with self.db() as db:
            stamp = db.execute(
                "SELECT MAX(published_at) FROM batches WHERE kind='conferences' AND year=? AND published_at IS NOT NULL",
                (year,)).fetchone()[0]
        cache_attr = '_completed_cache'
        cache = getattr(self, cache_attr, {})
        cache_key = (year, stamp)
        if cache_key in cache:
            return cache[cache_key]
        completed = {}
        with self.db() as db:
            rows = db.execute("SELECT groups_json FROM batches WHERE kind='conferences' AND year=? AND published_at IS NOT NULL ORDER BY id DESC", (year,))
            for row in rows:
                for group in json.loads(row[0]):
                    if (not group['future'] and group.get('ready') and not group.get('missing') and
                            all(p.get('title') and p.get('summary') for p in group['papers'])):
                        completed.setdefault(group['id'], group)
        # Keep only the most recent entry to avoid unbounded growth.
        setattr(self, cache_attr, {cache_key: completed})
        return completed

    def folder(self, kind, source, year, issue=''):
        return folder_parts(source, year, issue or ('current' if source['kind'] == 'journal' else ''))

    def group_folder(self, group):
        issue = ('v' + group.get('volume', '') + '-i' + group['issue']
                 if group['kind'] == 'journal' and group.get('issue') else
                 Path(group.get('folder', '')).name if group['kind'] == 'arxiv' else '')
        if group['kind'] == 'arxiv' and not issue.startswith(('week-', 'month-')):
            issue = ''
        return self.folder('', group, group['year'], issue)

    def raw_groups(self, kind, period, year, cutoff, start, pins=None):
        groups = []
        archived = self.completed_conferences(year) if kind == 'conferences' else {}
        with self.radar.reader() as reader:
            for source in self.scopes(kind, year, cutoff, period):
                catalogue = reader.get_tag(source['url'], 'radar.catalogue', {})
                saved = archived.get(source['id'])
                saved_ids = {p['id'].removeprefix(source['id'] + ':') for p in
                             saved['papers'] + saved.get('other_papers', []) if not p.get('manual_only')} if saved else set()
                if saved and set(catalogue.get('ids', [])) == saved_ids:
                    group = archived[source['id']]
                    group.update(error='', warning='', archived=True)
                    groups.append(group)
                    continue
                health = reader.get_tag(source['url'], 'radar.health', {})
                group = {'id': source['id'], 'name': source['name'], 'url': source['url'], 'kind': source['kind'],
                         'venue': source.get('venue', ''), 'year': year, 'expected': None, 'complete': False,
                         'basis': catalogue.get('basis', ''), 'error': health.get('error') or '',
                         'warning': health.get('warning') or '',
                         'papers': [], 'errors': [], 'confirmed': False}
                if kind == 'conferences':
                    end = source.get('event_end')
                    group['event_end'] = end or ''
                    group['future'] = bool(end and date.fromisoformat(end) >= cutoff.astimezone(self.radar.zone).date())
                    if group['future']:
                        group['folder'] = self.folder(kind, source, year)
                        groups.append(group)
                        continue
                    if not end:
                        group['error'] = '未核验会议结束日期，需先确认会议已结束'
                else:
                    group['future'] = False
                ids = set(catalogue.get('ids', []))
                entries = list(reader.get_entries(feed=source['url']))
                if source['kind'] == 'journal':
                    choices = []
                    for entry in entries:
                        paper = reader.get_tag(entry, 'radar.paper', {})
                        dates = [d['value'] for d in paper.get('dates', []) if d['kind'] in ('published_print', 'publication')]
                        stamp = max(dates, default='')
                        if paper.get('issue') and stamp and stamp <= cutoff.astimezone(self.radar.zone).date().isoformat():
                            choices.append((stamp, paper.get('volume', ''), paper['issue']))
                    latest = max(choices, default=('', '', ''), key=journal_issue_order)
                    volume, issue = latest[1:]
                    pinned = (pins or {}).get(source['id'], {})
                    if pinned.get('issue') and not (pinned.get('manually_selected_issue') and volume.isdigit() and
                            issue.isdigit() and pinned.get('volume', '').isdigit() and pinned['issue'].isdigit() and
                            (int(volume), int(issue)) > (int(pinned['volume']), int(pinned['issue']))):
                        volume, issue = pinned.get('volume', ''), pinned['issue']
                        if pinned.get('manually_selected_issue'):
                            group['manually_selected_issue'] = True
                    group.update(volume=volume, issue=issue)
                    issue_name = 'v' + volume + '-i' + issue if issue else 'current'
                    group['folder'] = self.folder(kind, source, year, issue_name)
                    group['basis'] = JOURNAL_CATALOGUE_BASIS
                else:
                    window = period.removeprefix('arxiv-')
                    scope = window + '-' + start.strftime('%Y-%m-%d' if window == 'week' else '%Y-%m') if source['kind'] == 'arxiv' else ''
                    group['folder'] = self.folder(kind, source, year, scope)
                for entry in entries:
                    paper = reader.get_tag(entry, 'radar.paper', {})
                    if source['kind'] == 'conference' and ids and entry.id not in ids:
                        continue
                    if source['kind'] == 'journal' and (not group.get('issue') or paper.get('volume', '') != volume or paper.get('issue', '') != issue):
                        continue
                    if source['kind'] == 'arxiv' and (
                        (catalogue.get('complete') and 'ids' in catalogue and entry.id not in ids)
                        or not entry.published or not start <= entry.published <= cutoff
                    ):
                        continue
                    group['papers'].append({
                        'id': source['id'] + ':' + entry.id, 'title': plain(entry.title or ''),
                        'summary': plain(entry.summary or ''), 'url': safe_url(entry.link) or source['url'],
                        'source': source['name'], 'sources': [source['name']], 'source_id': source['id'],
                        'category': '论文', 'stage': source.get('stage', '论文'), 'paper': paper,
                        'summary_source': paper.get('abstract_source') or source['name'],
                        'authors': [a.name for a in entry.authors if a.name], '_paper_full': True,
                        'date': entry.published.isoformat() if entry.published else '', 'manual': False})
                if source['kind'] == 'conference':
                    group['expected'] = catalogue.get('expected')
                    group['complete'] = bool(catalogue.get('complete')) and len(group['papers']) == group['expected'] and bool(end)
                elif source['kind'] == 'arxiv':
                    covers = bool(not catalogue.get('basis', '').startswith('arXiv 时间范围查询') and
                                  catalogue.get('start') and catalogue.get('cutoff') and
                                  parse_time(catalogue['start']) <= start and parse_time(catalogue['cutoff']) >= cutoff)
                    group['expected'] = len(group['papers']) if covers else None
                    group['complete'] = bool(catalogue.get('complete') and covers)
                    if not covers:
                        group['error'] = group['error'] or '尚未核齐本时间范围内 arXiv 首次公开的论文'
                groups.append(group)
        return groups

    def capture(self, kind, period='week', year=None, force=False, reuse_unchanged=False):
        if kind not in KINDS or period not in ('week', 'month', *PAPER_PERIODS) or (kind == 'conferences' and period in PAPER_PERIODS):
            raise ValueError('论文范围无效')
        now = utcnow().replace(second=0, microsecond=0)
        local = now.astimezone(self.radar.zone)
        year = year or local.year
        if not 2000 <= year <= local.year:
            raise ValueError('年份无效')
        if kind == 'papers':
            year = local.year
        else:
            period = 'year'
        old = self.latest(kind, period, year)
        journal_base = old or (self.latest('papers', 'month', year) if period == 'journals' else None)
        if old and kind == 'conferences' and old['status'] == 'published' and not force:
            fresh = self.raw_groups(kind, period, year, now, parse_time(old['start']))
            def inventory(groups):
                return [(g['id'], g['future'], self.group_key(g), g.get('expected')) for g in groups]
            if inventory(fresh) == inventory(old['groups']):
                return old
        if old and not force and not reuse_unchanged and old['status'] != 'published':
            fresh = self.raw_groups(kind, period, year, parse_time(old['cutoff']), parse_time(old['start']),
                                    {g['id']: g for g in old['groups']})
            by_id = {g['id']: g for g in fresh}
            for index, group in enumerate(old['groups']):
                if group['future'] or group['confirmed']:
                    continue
                updated = by_id.get(group['id'])
                if not updated:
                    continue
                if group['complete']:
                    original_ids = {p['id'] for p in group['papers'] + group.get('other_papers', []) if not p.get('manual_only')}
                    updated['papers'] = [p for p in updated['papers'] if p['id'] in original_ids]
                    updated['expected'] = group.get('catalogue_expected', group['expected'])
                old['groups'][index] = updated
            with self.db() as db:
                db.execute('UPDATE batches SET groups_json=? WHERE id=?', (packed(old['groups']), old['id']))
            return self.import_manual(old['id'])
        start = (local.replace(month=1, day=1, hour=0, minute=0) if kind == 'conferences' or period == 'journals' else
                 local.replace(day=1, hour=0, minute=0) if period.endswith('month') else
                 (local - timedelta(days=local.weekday())).replace(hour=0, minute=0))
        # A successful arXiv snapshot ends at its actual query boundary, never at a later wall clock.
        if kind == 'papers':
            with self.radar.reader() as reader:
                cuts = [reader.get_tag(s['url'], 'radar.catalogue', {}).get('cutoff') for s in self.scopes(kind, year, now, period)
                        if s['kind'] == 'arxiv']
            if cuts and all(cuts):
                available = min(now, *(parse_time(value) for value in cuts))
                if available >= start:
                    now = available
        pins = {g['id']: g for g in journal_base['groups'] if g.get('manually_selected_issue')} if journal_base else None
        groups = self.raw_groups(kind, period, year, now, start, pins)
        input_key = self.capture_key(groups, start) if reuse_unchanged or kind == 'papers' else None
        if reuse_unchanged and not force and old and old['input_key'] == input_key and input_key:
            return old
        with self.db() as db:
            id_ = db.execute('''INSERT INTO batches(kind,period,year,cutoff,start,status,groups_json,papers_json,input_key)
                                VALUES(?,?,?,?,?,?,?,?,?)''',
                             (kind, period, year, now.isoformat(), start.isoformat(), 'waiting', packed(groups), '[]', input_key)).lastrowid
        batch = self.import_manual(id_)
        # A verified journal issue stays verified while its title/abstract inventory is unchanged.
        if journal_base and period not in ('arxiv-week', 'arxiv-month') and kind == 'papers':
            previous = {g['id']: g for g in journal_base['groups'] if g.get('confirmed')}
            for group in batch['groups']:
                before = previous.get(group['id'])
                if (before and group['kind'] == 'journal' and
                        group.get('volume') == before.get('volume') and group.get('issue') == before.get('issue') and
                        self.group_key(group) == before.get('confirmation_key')):
                    group.update({k: before[k] for k in ('confirmed', 'expected', 'confirmation', 'confirmation_key',
                                                       'catalogue_expected') if k in before})
            with self.db() as db:
                db.execute('UPDATE batches SET groups_json=? WHERE id=?', (packed(batch['groups']), id_))
            batch = self.import_manual(id_)
        return batch

    def capture_key(self, groups, start):
        files = []
        for group in groups:
            if group['future']:
                continue
            try:
                folder = checked_folder(self.materials_root, group['folder'])
            except ValueError:
                continue
            for path in sorted(folder.iterdir()) if folder.is_dir() else ():
                name = path.name.lower()
                if path.suffix not in ('.md', '.pdf') or name in GENERATED_MARKDOWN or name == 'pdf-extracted.md':
                    continue
                try:
                    stat = path.lstat()
                except FileNotFoundError:
                    continue
                files.append((group['id'], path.name, stat.st_size, stat.st_mtime_ns))
        return fingerprint([start.isoformat(), groups, files])

    def supplement_abstract(self, batch_id, source_id, paper_id, summary):
        if not summary or len(summary.encode('utf-8')) > 24000:
            raise ValueError('请粘贴完整摘要，最多 24 KB')
        with collection_lock(self.radar.data_dir / 'paper-library.lock') as acquired:
            if not acquired:
                raise ValueError('论文库正在更新，请稍后保存摘要')
            with collection_lock(self.radar.data_dir / 'collect.lock') as collecting:
                if not collecting:
                    raise ValueError('正在采集，请稍后保存摘要')
                batch = self.load(batch_id)
                latest = self.latest(batch['kind'], batch['period'], batch['year'])
                if latest['id'] != batch_id or batch['status'] in ('published', 'evaluating'):
                    raise ValueError('当前批次已变更，请刷新页面')
                group = next((g for g in batch['groups'] if g['id'] == source_id and not g['future']), None)
                paper = next((p for p in group['papers'] if p['id'] == paper_id), None) if group else None
                if not paper or not paper['title'].strip():
                    raise ValueError('未找到要补充的论文')
                with self.db() as db:
                    saved = db.execute('SELECT summary FROM paper_abstracts WHERE source_id=? AND paper_id=?',
                                       (source_id, paper_id)).fetchone()
                    if (saved and saved[0] != summary) or (paper['summary'].strip() and not saved):
                        raise ValueError('这篇论文已有摘要，请刷新页面')
                    db.execute('INSERT OR IGNORE INTO paper_abstracts VALUES (?,?,?)', (source_id, paper_id, summary))
                return self.import_manual(batch_id)

    def import_manual(self, batch_id):
        batch = self.load(batch_id)
        if batch['status'] == 'evaluating':
            raise ValueError('本批正在评估，完成后再读取文档')
        if batch['status'] == 'published':
            return batch
        with self.db() as db:
            supplements = {(r[0], r[1]): r[2] for r in db.execute('SELECT source_id,paper_id,summary FROM paper_abstracts')}
        for group in batch['groups']:
            if group['future']:
                continue
            try:
                folder = checked_folder(self.materials_root, group['folder'])
            except ValueError as error:
                group.update(errors=[str(error)], missing=[], count=0, abstracts=0, ready=False)
                continue
            folder.mkdir(parents=True, exist_ok=True)
            group['papers'] += group.pop('other_papers', [])
            # Rebuild overlays each time, so editing or removing a file cannot leave stale imported text.
            for item in group['papers']:
                item.pop('catalogue_exclusion', None)
                if '_original' in item:
                    item.update(item.pop('_original'))
            group['papers'] = [p for p in group['papers'] if not p.get('manual_only')]
            source = next((s for s in self.radar.sources if s['id'] == group['id'] and
                           (s['kind'] != 'conference' or s.get('year') == group['year'])), {})
            exclusions = {row['id']: row for row in source.get('paper_exclusions', [])}
            ignored = [{**p, 'catalogue_exclusion': exclusions[p['id']]} for p in group['papers'] if p['id'] in exclusions]
            from .paper_pdf import extract_folder
            group['errors'] = extract_folder(folder, group['papers'], ignored)
            group['import_stats'] = {'added': 0, 'filled': 0, 'matched': 0}
            lookup = {}
            for item in group['papers']:
                lookup.setdefault(title_key(item['title']), []).append(item)
            for path in sorted(folder.glob('*.md')):
                if path.name.lower() in GENERATED_MARKDOWN:
                    continue
                try:
                    resolved = path.resolve()
                    if not resolved.is_relative_to(self.materials_root.resolve()) or path.is_symlink():
                        raise ValueError('文件位于资料目录之外或为符号链接')
                    values, errors = read_markdown(path)
                    group['errors'].extend(errors)
                    for value in values:
                        matches = lookup.get(title_key(value.get('original_title', value['title'])), [])
                        if value.get('original_title') and not matches:
                            matches = lookup.get(title_key(value['title']), [])
                            if not matches:
                                group['errors'].append(f"{path.name}：原目录标题 {value['original_title']} 未匹配，未新增重复论文")
                                continue
                        if value['doi'] and len(matches) > 1:
                            matches = [p for p in matches if p['paper'].get('doi') == value['doi']]
                        if len(matches) > 1:
                            group['errors'].append(f"{path.name}：{value['title']} 对应多条记录，请补 DOI 或核对标题")
                            continue
                        if matches:
                            item = matches[0]
                            if item.get('manual') and (item['summary'] != value['summary'] or item['title'] != value['title']):
                                group['errors'].append(f"{path.name}：{value['title']} 在多个文件中的摘要冲突")
                                continue
                            if value['doi'] and item['paper'].get('doi') and value['doi'] != item['paper']['doi']:
                                group['errors'].append(f"{path.name}：{value['title']} 的 DOI 与目录不一致")
                                continue
                            if '_original' not in item:
                                item['_original'] = {k: item.get(k) for k in ('title', 'url', 'summary', 'summary_source', 'manual', 'paper')}
                            group['import_stats']['matched' if item['summary'] else 'filled'] += 1
                            if value['doi']:
                                item['paper'] = {**item['paper'], 'doi': value['doi']}
                            item.update(title=value['title'], url=value['url'] or item['url'],
                                        summary=value['summary'], summary_source='手动文档：' + value['file'], manual=True)
                            if item not in lookup.setdefault(title_key(value['title']), []):
                                lookup[title_key(value['title'])].append(item)
                        else:
                            item = {'id': 'manual:' + hashlib.sha256((group['id'] + value['title']).encode()).hexdigest(),
                                    'title': value['title'], 'summary': value['summary'], 'source': group['name'],
                                    'sources': [group['name']], 'source_id': group['id'], 'category': '论文',
                                    'stage': '会议论文' if group['kind'] == 'conference' else '期刊论文' if group['kind'] == 'journal' else '预印本',
                                    'url': value['url'] or ('https://doi.org/' + value['doi'] if value['doi'] else group['url'] + '#manual-' + title_key(value['title'])),
                                    'paper': {'venue': group['venue'], 'year': group['year'], 'doi': value['doi'], 'list_entry': True},
                                    'summary_source': '手动文档：' + value['file'], 'authors': [], 'date': '',
                                    'manual': True, 'manual_only': True, '_paper_full': True}
                            group['papers'].append(item)
                            group['import_stats']['added'] += 1
                            lookup[title_key(value['title'])] = [item]
                except (OSError, UnicodeError, ValueError) as error:
                    group['errors'].append(f'{path.name}：{error}')
            for item in group['papers']:
                item['_paper_full'] = True
                summary = supplements.get((group['id'], item['id']))
                if summary and not item['summary'].strip():
                    item.setdefault('_original', {k: item.get(k) for k in ('title', 'url', 'summary', 'summary_source', 'manual', 'paper')})
                    item.update(summary=summary, summary_source='网页补充摘要', manual=True)
                    group['import_stats']['filled'] += 1
            if group['kind'] in ('conference', 'journal'):
                group['other_papers'] = []
                for item in group['papers']:
                    if item['id'] in exclusions:
                        item['catalogue_exclusion'] = exclusions[item['id']]
                        group['other_papers'].append(item)
                group['papers'] = [p for p in group['papers'] if 'catalogue_exclusion' not in p]
                group.setdefault('catalogue_expected', group['expected'])
                group['expected'] = (max(0, group['catalogue_expected'] - len(group['other_papers']))
                                     if group['catalogue_expected'] is not None else None)
            group['missing'] = [p['title'] for p in group['papers'] if not p['title'].strip() or not p['summary'].strip()]
            group['count'] = len(group['papers'])
            group['abstracts'] = group['count'] - len(group['missing'])
            # Manual imports supersede the collector's earlier missing-abstract count.
            group['warning'] = catalogue_warning(group.get('warning'))
            if group['confirmed'] and group.get('confirmation_key') != self.group_key(group):
                group['confirmed'] = False
            group['ready'] = bool((group['complete'] and not group['error'] or group['confirmed']) and
                                  not group['errors'] and not group['missing'] and
                                  (group['expected'] == group['count'] or group['confirmed']))
            missing_text = [f"# {group['name']} · 待补资料", '',
                            '本文件为系统清单，不参与导入。请将论文写入 papers.md。', '',
                            f"标题 {group['count']} 篇；摘要 {group['abstracts']} 篇；总数核对：{group['expected'] if group['expected'] is not None else '未知'}。", '',
                            group['error'], group.get('warning', '') if not group['ready'] else '', '']
            missing_text += ['- 缺摘要：' + title for title in group['missing']]
            if group.get('other_papers'):
                missing_text += ['', f"另存不纳入排名的其他文献 {len(group['other_papers'])} 篇，不计入等待补齐数量。"]
            if not group['complete'] and not group['confirmed']:
                missing_text += ['- 官方目录覆盖范围尚未验证。']
            atomic_text(folder / 'missing.md', '\n'.join(missing_text) + '\n')
            self.export_group(folder, group)
        groups = [g for g in batch['groups'] if not g['future']]
        papers, conflicts = self.deduplicate(groups)
        ready = bool(groups) and all(g['ready'] for g in groups) and not conflicts
        message = '；'.join(conflicts)
        status = 'ready' if ready else 'waiting'
        if ready and batch['status'] in ('budget', 'error', 'disabled', 'missing_key', 'busy', 'day_changed') and batch['papers'] == papers:
            status = batch['status']
        with self.db() as db:
            db.execute('UPDATE batches SET groups_json=?,papers_json=?,status=?,message=? WHERE id=?',
                       (packed(batch['groups']), packed(papers), status, message, batch_id))
        return self.load(batch_id)

    def group_key(self, group):
        return fingerprint(sorted((p['title'], p['summary']) for p in group['papers']))

    def export_group(self, folder, group):
        """Readable full abstracts, including supplements; never reimport this generated file."""
        lines = [f"# {group['name']} · 已收集资料", '', '系统生成；补充请另建 papers.md 或放入 PDF。', '']
        for item in group['papers'] + group.get('other_papers', []):
            lines += [f"## {item['title']}", '', item['url'], '',
                      '已忽略：' + item['catalogue_exclusion']['reason'] if item.get('catalogue_exclusion') else '',
                      f"摘要来源：{item['summary_source']}", '', item['summary'] or '待补摘要', '']
        atomic_text(folder / 'collected.md', '\n'.join(lines))

    def confirm(self, batch_id, group_id, expected, evidence):
        batch = self.import_manual(batch_id)
        if batch['status'] in ('published', 'evaluating'):
            raise ValueError('已发布或正在评估的批次不能修改目录')
        group = next((g for g in batch['groups'] if g['id'] == group_id and not g['future']), None)
        if not group or type(expected) is not int or not 0 <= expected <= 100000 or expected != group['count'] or (not expected and group['kind'] != 'arxiv'):
            raise ValueError('确认总数须与当前收录数量一致；请先补齐目录')
        if not evidence.strip() or len(evidence) > 1000:
            raise ValueError('请填写核对依据，例如官方卷期链接或已手动核对完整目录')
        if group['errors'] or group['missing']:
            raise ValueError('仍有缺失摘要或文件错误，不能确认完整')
        group.update(confirmed=True, expected=expected, confirmation=evidence.strip(), confirmation_key=self.group_key(group))
        if group['kind'] in ('conference', 'journal'):
            group['catalogue_expected'] = expected + len(group.get('other_papers', []))
        with self.db() as db:
            db.execute('UPDATE batches SET groups_json=? WHERE id=?', (packed(batch['groups']), batch_id))
        return self.import_manual(batch_id)

    def choose_issue(self, batch_id, group_id, volume, issue):
        batch = self.load(batch_id)
        if batch['status'] in ('published', 'evaluating'):
            raise ValueError('已发布或正在评估的批次不能修改卷期，请建立新批次')
        if any(not re.fullmatch(r'[\w.\-]{1,40}', value) or value in ('.', '..') for value in (volume, issue)):
            raise ValueError('请填写有效卷号和期号，例如 14 和 4')
        old = next((g for g in batch['groups'] if g['id'] == group_id and g['kind'] == 'journal'), None)
        if not old:
            raise ValueError('找不到本批次的期刊')
        pins = {group_id: {**old, 'volume': volume, 'issue': issue, 'manually_selected_issue': True}}
        fresh = self.raw_groups(batch['kind'], batch['period'], batch['year'], parse_time(batch['cutoff']), parse_time(batch['start']), pins)
        group = next(g for g in fresh if g['id'] == group_id)
        batch['groups'] = [group if g['id'] == group_id else g for g in batch['groups']]
        with self.db() as db:
            db.execute("UPDATE batches SET groups_json=?,status='waiting' WHERE id=?", (packed(batch['groups']), batch_id))
        return self.import_manual(batch_id)

    def deduplicate(self, groups):
        unique, dois, titles, urls, conflicts = [], {}, {}, {}, []
        for group in groups:
            for source_item in group['papers']:
                item = {k: v for k, v in source_item.items() if k != '_original'}
                doi, title = item['paper'].get('doi'), title_key(item['title'])
                match = dois.get(doi) if doi else None
                if not match and group['kind'] == 'arxiv':
                    match = urls.get(canonical_url(item['url']))
                for other in titles.get(title, []):
                    if match:
                        break
                    other_doi = other['paper'].get('doi')
                    if doi and other_doi and doi != other_doi:
                        continue
                    if doi and other_doi == doi or set(item['authors']) & set(other['authors']):
                        match = other
                    else:
                        conflicts.append(f"同名论文需核对：{item['title']}（请在手动文档补 DOI）")
                if match:
                    match['sources'] = list(dict.fromkeys(match['sources'] + item['sources']))
                    if len(item['summary']) > len(match['summary']):
                        match.update(summary=item['summary'], summary_source=item['summary_source'])
                else:
                    unique.append(item)
                    titles.setdefault(title, []).append(item)
                    if doi:
                        dois[doi] = item
                    if group['kind'] == 'arxiv':
                        urls[canonical_url(item['url'])] = item
        return unique, list(dict.fromkeys(conflicts))

    def evaluation_state(self, papers, config):
        ai = self.radar.personalizer
        with ai.db() as db:
            cached = {row[0] for row in db.execute('SELECT key FROM cache')}
        current, pending = [], []
        for paper in papers:
            (current if ai.key(paper, config) in cached else pending).append(paper)
        if not pending:
            return current, [], []

        with ai.db() as db:
            scored = {row[0] for row in db.execute(
                'SELECT DISTINCT paper_key FROM paper_score_keys JOIN cache ON cache.key=paper_score_keys.cache_key')}
        by_identity, by_title = {}, {}
        with self.db() as db:
            for row in db.execute('SELECT ranking_json FROM batches WHERE ranking_json IS NOT NULL'):
                for paper in json.loads(row[0]):
                    by_identity.setdefault(self.paper_state_key(paper), []).append(paper)
                    by_title.setdefault(title_key(paper['title']), []).append(paper)
        first, previous = [], []
        for paper in pending:
            identity = self.paper_state_key(paper)
            matches = by_identity.get(identity, []) + by_title.get(title_key(paper['title']), [])
            history = identity in scored or any(same_ranked_paper(paper, old) for old in matches)
            (previous if history else first).append(paper)
        return current, first, previous

    def remember_scores(self, papers, config):
        ai = self.radar.personalizer
        with ai.db() as db:
            db.executemany('INSERT OR IGNORE INTO paper_score_keys VALUES (?,?)',
                           ((self.paper_state_key(p), ai.key(p, config)) for p in papers))

    def backfill_score_keys(self):
        ai = self.radar.personalizer
        with ai.db() as db:
            if db.execute('SELECT 1 FROM paper_score_keys LIMIT 1').fetchone():
                return
            cached = {row[0] for row in db.execute("SELECT key FROM cache WHERE length(key)=64")}
            if not cached:
                return
            config = ai.load()
            with self.db() as library:
                for row in library.execute('SELECT papers_json FROM batches WHERE ranking_json IS NULL'):
                    scores = []
                    for paper in json.loads(row[0]):
                        key = ai.key(paper, config)
                        if key in cached:
                            scores.append((self.paper_state_key(paper), key))
                    db.executemany('INSERT OR IGNORE INTO paper_score_keys VALUES (?,?)', scores)

    def evaluation_queue(self, batch_id, config, retry_failed=False, reevaluate=False):
        batch = self.load(batch_id)
        if batch['status'] not in ('ready', 'budget', 'error', 'disabled', 'missing_key', 'busy', 'day_changed', 'published'):
            raise ValueError('本批尚未收齐，不能调用模型')
        if any(not p['title'].strip() or not p['summary'].strip() for p in batch['papers']):
            raise ValueError('本批存在缺失标题或摘要，不能调用模型')
        ai = self.radar.personalizer
        current, first, previous = self.evaluation_state(batch['papers'], config)
        pending = previous if reevaluate else first
        with ai.db() as db:
            day = utcnow().astimezone(self.radar.zone).date().isoformat()
            errors = {key for row in db.execute("SELECT keys FROM calls WHERE day=? AND status='error'", (day,))
                      for key in json.loads(row[0])}
        if not retry_failed and any(ai.key(p, config) in errors for p in pending):
            raise ValueError('本批今日已有失败记录，请检查配置后点击重试失败批次')
        self.remember_scores(current + pending, config)
        if pending:
            with self.db() as db:
                db.execute("UPDATE batches SET status='evaluating',message='' WHERE id=?", (batch_id,))
        return pending

    def finish(self, batch_id, result, partial=False):
        batch = self.load(batch_id)
        ai, cfg = self.radar.personalizer, self.radar.personalizer.load()
        paper_keys = [ai.key(item, cfg) for item in batch['papers']]
        cached_map = ai.get_cached(paper_keys)
        ranking = [{**item, 'ai': cached_map[k]} for item, k in zip(batch['papers'], paper_keys) if k in cached_map]
        complete = (batch['status'] != 'waiting' and result['status'] == 'ok'
                    and len(ranking) == len(batch['papers']))
        ranking.sort(key=lambda p: (-p['ai']['score'], title_key(p['title']), p['id']))
        for index, item in enumerate(ranking, 1):
            item['rank'] = index
        with self.db() as db:
            if complete:
                db.execute("UPDATE batches SET status='published',ranking_json=?,profile_key=?,published_at=?,message='' WHERE id=?",
                           (packed(ranking), self.profile_key(), utcnow().isoformat(), batch_id))
            elif partial and ranking:
                profile = self.profile_key()
                data = packed(ranking)
                db.execute("""UPDATE batches SET ranking_json=?,profile_key=?,published_at=?
                              WHERE id=? AND (ranking_json IS NOT ? OR profile_key IS NOT ?)""",
                           (data, profile, utcnow().isoformat(), batch_id, data, profile))
            elif not partial and result['status'] == 'ok':
                state = 'published' if batch['published_at'] else 'ready'
                db.execute('UPDATE batches SET status=?,message=? WHERE id=?',
                           (state, f"当前配置已有 {len(ranking)}/{len(batch['papers'])} 篇评分，评齐后更新榜单。", batch_id))
            elif not partial:
                db.execute('UPDATE batches SET status=?,message=? WHERE id=?',
                           (result['status'], f"当前配置已有 {len(ranking)}/{len(batch['papers'])} 篇评分。", batch_id))
        return self.load(batch_id)

    def publish_cached_waiting_batches(self):
        with self.db() as db:
            rows = db.execute("""SELECT id FROM batches WHERE status='waiting' AND ranking_json IS NULL
                               AND id IN (SELECT MAX(id) FROM batches GROUP BY kind, period, year)""").fetchall()
        for row in rows:
            self.finish(row['id'], {'status': 'ok'}, partial=True)

    def published_board(self, kind, period, year):
        periods = [period]
        if period in PERIOD_SOURCE:
            periods.extend(('month', 'week') if period == 'journals' else (period.removeprefix('arxiv-'),))
        with self.db() as db:
            for value in periods:
                row = db.execute('SELECT id FROM batches WHERE kind=? AND period=? AND year=? AND ranking_json IS NOT NULL ORDER BY id DESC LIMIT 1',
                                 (kind, value, year)).fetchone()
                if row:
                    return self.load(row[0])
        return None

    def board_ranking(self, batch, period):
        if not batch:
            return []
        if period not in PERIOD_SOURCE:
            return batch['ranking']
        groups = [g for g in batch['groups'] if g['kind'] == PERIOD_SOURCE[period]]
        by_name = {g['name']: g for g in groups}
        rows = []
        for item in batch['ranking']:
            group = next((g for name in item['sources'] if (g := by_name.get(name))), None)
            if group is None:
                continue
            # Carry the proper version link when a legacy mixed batch combined both versions.
            if item['source_id'] != group['id'] and item['source'] not in by_name:
                match = next((p for p in group['papers'] if same_ranked_paper(p, item)), None)
                if match is None:
                    continue
                item = {**match, 'ai': item['ai']}
            rows.append({**item, 'rank': len(rows) + 1, 'journal': group['venue'] if group['kind'] == 'journal' else '',
                         'volume': group.get('volume'), 'issue': group.get('issue')})
        return rows

    def view(self, kind, period='week', year=None):
        now = utcnow().astimezone(self.radar.zone)
        year = year or now.year
        current_profile = self.profile_key()
        cache_key = (
            kind, period, year,
            database_stamp(self.database),
            database_stamp(self.radar.database),
            database_stamp(self.radar.personalizer.database),
            current_profile,
        )
        view_cache = getattr(self, '_view_cache', None)
        if view_cache is not None and cache_key in view_cache:
            return {**view_cache[cache_key], 'library_running': self.running.is_set(), 'library_progress': self.progress}
        batch = self.latest(kind, 'year' if kind == 'conferences' else period, year)
        if batch:
            for group in batch['groups']:
                group['warning'] = catalogue_warning(group.get('warning'))
                if group.get('basis') in (
                    'Crossref 最新已登记卷期，须人工核对是否为最新完整卷期；Early Access 不混入',
                    '采用 Crossref 最新已登记卷期。出版方完整目录尚未验证。Early Access 单独处理。',
                ):
                    group['basis'] = JOURNAL_CATALOGUE_BASIS
            with self.radar.reader() as reader:
                for group in batch['groups']:
                    if not group.get('archived') and not group['future'] and reader.get_feed(group['url'], None) is not None:
                        health = reader.get_tag(group['url'], 'radar.health', {})
                        if health.get('attempted'):
                            group['error'] = health.get('error') or ''
                            if not group['error'] and group['kind'] == 'arxiv' and not group['complete']:
                                group['error'] = '尚未核齐本时间范围内 arXiv 首次公开的论文'
        previous = self.published_board(kind, 'year' if kind == 'conferences' else period, year)
        stale = bool(previous and previous['profile_key'] != current_profile)
        ranking = self.board_ranking(previous, period)
        groups = [g for g in batch['groups'] if not g['future']] if batch else []
        ready_groups = [g for g in groups if g.get('ready')]
        ai = self.radar.personalizer
        cfg = ai.load()
        current, first, previous_scores = [], [], []
        if batch:
            papers = self.deduplicate(groups)[0] if batch['status'] == 'waiting' else batch['papers']
            available = [p for p in papers if p['title'].strip() and p['summary'].strip()]
            current, first, previous_scores = self.evaluation_state(available, cfg)
        assessed = len(current)
        ready_preview = []
        cached_ranking_published = previous and batch and previous['id'] == batch['id'] and not stale and len(ranking) == assessed
        if batch and current and not cached_ranking_published and (
            batch['status'] == 'waiting' or assessed < len(batch['papers'])
        ):
            paper_keys = [ai.key(p, cfg) for p in current]
            cached_map = ai.get_cached(paper_keys)
            for p, k in zip(current, paper_keys):
                if k in cached_map:
                    ready_preview.append({**p, 'ai': cached_map[k]})
            ready_preview.sort(key=lambda p: (-p['ai']['score'], title_key(p['title']), p['id']))
            for idx, item in enumerate(ready_preview, 1):
                item['rank'] = idx
        totals = {'titles': sum(g['count'] for g in groups), 'abstracts': sum(g['abstracts'] for g in groups),
                  'missing_abstracts': sum(len(g['missing']) for g in groups),
                  'missing_titles': sum(max(0, g['expected'] - g['count']) for g in groups if g['expected'] is not None),
                  'unverified': sum(not (g['complete'] or g['confirmed']) for g in groups),
                  'other': sum(len(g.get('other_papers', [])) for g in groups)}
        status_label = STATUS.get(batch['status'], batch['status']) if batch else ''
        if batch and batch['status'] == 'waiting':
            if any(g.get('errors') for g in groups):
                status_label = '待处理文档错误'
            elif totals['missing_abstracts'] or totals['missing_titles']:
                status_label = '等待补齐标题或摘要'
            elif totals['unverified']:
                status_label = '摘要已齐'
            else:
                status_label = '待核对论文重复项'
        result = {'batch': batch, 'previous': previous, 'ranking': ranking, 'stale': stale, 'collection_totals': totals,
                  'batch_status_label': status_label, 'ready_groups_count': len(ready_groups),
                  'ready_preview': ready_preview, 'first_pending': len(first), 'reevaluation_pending': len(previous_scores),
                  'status_labels': STATUS, 'kind': kind, 'title': KINDS[kind], 'period': period, 'year': year,
                  'materials_root': str(self.materials_root), 'assessed': assessed}
        cache = getattr(self, '_view_cache', None)
        if cache is None:
            cache = self._view_cache = {}
        elif len(cache) >= 16:
            cache.clear()
        cache[cache_key] = result
        return {**result, 'library_running': self.running.is_set(), 'library_progress': self.progress}

    def export(self, batch_id, missing=False, collected=False, period=None):
        batch = self.load(batch_id)
        lines = [f"# {KINDS[batch['kind']]} · 批次 {batch_id}", '', f"截止：{batch['cutoff']}", '']
        if collected:
            for group in batch['groups']:
                if group['future']:
                    continue
                lines += [f"## {group['name']}", '']
                for item in group['papers']:
                    lines += [f"### {item['title']}", '', item['summary'] or '待补摘要', '', item['url'], '']
                if group.get('other_papers'):
                    lines += ['### 其他文献（不计入本批排名）', '']
                    for item in group['other_papers']:
                        review = item['catalogue_exclusion']
                        lines += [f"#### {item['title']}", '', review['reason'], '', item['summary'] or '未取得摘要', '', review['evidence'], '']
            return '\n'.join(lines)
        if missing:
            for group in batch['groups']:
                if group['future']:
                    continue
                lines += [f"## {group['name']}", '', f"目录：materials/{group['folder']}", '',
                          f"已收录 {group['count']}；摘要 {group['abstracts']}；预期 {group['expected'] if group['expected'] is not None else '未知'}。", '',
                          group.get('error', ''), group.get('warning', ''), *group.get('errors', []), '']
                lines += ['- 缺摘要：' + title for title in group['missing']]
                if group.get('other_papers'):
                    lines += [f"- 另存其他论文 {len(group['other_papers'])} 篇，不计入本届排名及缺失数量。"]
                if not group['complete'] and not group['confirmed']:
                    lines += ['- 尚未核对目录完整性，请补完整目录或在页面确认。']
            return '\n'.join(lines)
        if not batch['published_at'] or batch['profile_key'] != self.profile_key():
            raise ValueError('本批尚无当前画像下的排名')
        for item in self.board_ranking(batch, period):
            issue = f" · 第 {item['volume']} 卷第 {item['issue']} 期" if item.get('volume') and item.get('issue') else ''
            lines += [f"## {item['rank']}. {item['title']}", '', f"相关度：{item['ai']['score']}/100；来源：{'、'.join(item['sources'])}{issue}", '',
                      '推荐理由：' + item['ai']['reason'], '', '原始摘要：' + item['summary'], '', item['url'], '']
        return '\n'.join(lines)

    def evaluate_available(self, batch, automatic=False, reevaluate=False, paper=None):
        ai = self.radar.personalizer
        result = {'status': 'ok', 'processed': 0}
        available = [p for p in batch['papers'] if p['title'].strip() and p['summary'].strip()]
        if paper is not None:
            source_id, paper_id = paper
            original = next((p for g in batch['groups'] if g['id'] == source_id
                             for p in g['papers'] if p['id'] == paper_id), None)
            available = [p for p in available if original and (
                (p['source_id'], p['id']) == paper or same_ranked_paper(p, original))]
        if not available:
            return result
        with collection_lock(self.radar.data_dir / 'personalization.lock') as acquired:
            if not acquired:
                return {**result, 'status': 'busy'}
            cfg, status = ai.load(), ai.status()
            if not status['enabled'] or (automatic and not status['automatic']):
                if batch['status'] == 'waiting':
                    self.finish(batch['id'], result, partial=True)
                return {**result, 'status': 'disabled'}
            if not status['key_ready'] and not status['local']:
                if batch['status'] == 'waiting':
                    self.finish(batch['id'], result, partial=True)
                return {**result, 'status': 'missing_key'}
            current, first, previous = self.evaluation_state(available, cfg)
            if paper is not None:
                queue = first + previous
            else:
                queue = previous if reevaluate else first
            if automatic and queue:
                with ai.db() as db:
                    failed = {key for row in db.execute(
                        "SELECT keys FROM calls WHERE day=? AND status='error'", (status['day'],))
                              for key in json.loads(row[0])}
                queue = [p for p in queue if ai.key(p, cfg) not in failed]
            self.remember_scores(current + queue, cfg)
            if not queue:
                if batch['status'] == 'waiting' or (paper is not None and current and batch['status'] != 'published'):
                    self.finish(batch['id'], result, partial=True)
                return result
            ai.running.set()
            ai.progress = {'started': utcnow().isoformat(), 'phase': 'prepare', 'processed': 0, 'total': len(queue)}
            try:
                self.progress = f'正在评估已有摘要的论文（{len(queue)} 篇）'
                result = ai.evaluate_queue(queue, cfg, status, batch_size=5, request_timeout=180,
                                           on_progress=lambda p: self.set_progress(
                                               f"已评估 {p['processed']}/{p['total']} 篇"))
                if batch['status'] == 'waiting' or paper is not None:
                    self.finish(batch['id'], result, partial=True)
            finally:
                ai.progress = {**ai.progress, 'phase': 'done', 'request_started': None}
                ai.running.clear()
        return result

    def perform(self, action, kind, period, year, batch_id=None, retry=False, paper=None):
        with collection_lock(self.radar.data_dir / 'paper-library.lock') as acquired:
            if not acquired:
                return
            try:
                if action == 'collect':
                    with collection_lock(self.radar.data_dir / 'collect.lock') as collecting:
                        if not collecting:
                            self.progress = '已有采集任务，请稍后重试'
                            return
                        from .papers import check_conference, check_journal, discover_editions
                        from .arxiv import collect_arxiv
                        now = utcnow()
                        with self.radar.reader() as reader:
                            if kind == 'conferences':
                                discover_editions(self.radar, reader)
                            for source in self.scopes(kind, year, now, period):
                                if source['kind'] == 'conference' and not self.radar.collectible(source):
                                    continue
                                self.progress = source['name']
                                try:
                                    if source['kind'] == 'conference':
                                        result = check_conference(reader, source, self.radar.zone, progress=self.set_progress)
                                    elif source['kind'] == 'journal':
                                        profile = (self.radar.personalizer.load()['profile']
                                                   if source.get('prioritize_profile') else None)
                                        result = check_journal(reader, source, progress=self.set_progress, profile=profile)
                                    else:
                                        result = collect_arxiv(reader, source, self.radar.zone, self.set_progress)
                                    self.radar.set_health(reader, source, new=result[0], modified=result[1], warning=result[2])
                                except (Exception,) as error:
                                    self.radar.set_health(reader, source, error=f'{type(error).__name__}：公开渠道采集失败，请查看缺失清单或手动补充')
                    from .materials import export_sources
                    export_sources(self.radar, self.scopes(kind, year, now, period))
                    batch = self.capture(kind, period, year, force=True)
                elif action == 'import':
                    batch = self.import_manual(batch_id)
                else:
                    batch = self.load(batch_id)
                if paper is not None or (batch['status'] == 'waiting' and (
                    action in ('evaluate', 'evaluate_ready', 'reevaluate', 'collect', 'import', 'issue')
                )):
                    result = self.evaluate_available(
                        batch, automatic=action in ('collect', 'import', 'issue'), reevaluate=action == 'reevaluate',
                        paper=paper)
                    self.progress = {
                        'ok': '本轮评估完成，榜单已更新',
                        'budget': '模型预算不足，已保留本轮评分',
                        'error': '模型调用失败，已保留本轮评分',
                        'day_changed': '已跨零点，已保留本轮评分',
                        'busy': '模型正在处理其他任务',
                        'disabled': '模型评估未启用',
                        'missing_key': '请检查模型密钥',
                    }[result['status']]
                    return
                if batch['status'] in ('ready', 'budget', 'error', 'disabled', 'missing_key', 'busy', 'day_changed') or action in ('evaluate', 'reevaluate'):
                    self.progress = '收集齐全，开始按研究画像评估'
                    result = self.radar.personalizer.run(library_batch=batch['id'], retry_failed=retry,
                                                          reevaluate=action == 'reevaluate')
                    if result['status'] == 'busy':
                        self.finish(batch['id'], result)
                self.progress = '处理完成，请查看采集进度和缺失清单'
            except Exception as error:
                self.progress = str(error) if isinstance(error, ValueError) else '处理失败，请重试；已有数据保留'

    def set_progress(self, message):
        self.progress = message

    def start(self, **arguments):
        with self._start_lock:
            if self.running.is_set() or self.radar.is_collecting() or self.radar.personalizer.running.is_set() or (self.radar.ranking_history and self.radar.ranking_history.running.is_set()):
                return False
            self.running.set()
            def work():
                try:
                    self.perform(**arguments)
                finally:
                    self.running.clear()
            threading.Thread(target=work, name='paper-library', daemon=True).start()
            return True
