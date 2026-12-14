"""Evidence-backed dates; discovery and web-page timestamps are never publication dates."""

from datetime import datetime, timedelta
import re
import threading
import time
from urllib.parse import quote
from xml.etree import ElementTree

import requests

from .topics import canonical_url, plain, safe_url, title_key

LABELS = {'publication': '正式发表', 'published_online': '在线发表', 'published_print': '印刷出版',
          'proceedings_public': '论文集公开', 'preprint': '预印本首次公开', 'preprint_updated': '预印本修订'}
ARXIV_LOCK = threading.Lock()
ARXIV_LAST = 0


def wait_for_arxiv():
    global ARXIV_LAST
    with ARXIV_LOCK:
        time.sleep(max(0, 3 - (time.monotonic() - ARXIV_LAST)))
        ARXIV_LAST = time.monotonic()


def date_value(value):
    value = str(value or '').strip().replace('/', '-')
    if not re.fullmatch(r'\d{4}(?:-\d{2}){0,2}', value):
        return None
    try:
        parsed = datetime.strptime(value, {4: '%Y', 7: '%Y-%m', 10: '%Y-%m-%d'}[len(value)])
    except (ValueError, KeyError):
        return None
    if not 1900 <= parsed.year <= 2100:
        return None
    return value, {4: 'year', 7: 'month', 10: 'day'}[len(value)]


def remember_date(paper, value, kind, url):
    from .core import utcnow
    parsed = date_value(value)
    if not parsed or kind not in LABELS or not safe_url(url):
        return
    value, precision = parsed
    dates = paper.setdefault('dates', [])
    old = next((d for d in dates if d['kind'] == kind and d['source_url'] == url), None)
    if old and (old['value'] == value or len(old['value']) > len(value)):
        return
    if old:
        dates.remove(old)
    dates.append({'value': value, 'precision': precision, 'kind': kind, 'source_url': url,
                  'checked_at': utcnow().isoformat()})


def formal_day(paper):
    for kind in ('published_online', 'publication', 'published_print'):
        dates = [d['value'] for d in paper.get('dates', []) if d['kind'] == kind and d['precision'] == 'day']
        if dates:
            return min(dates) + 'T00:00:00+00:00'
    return None


def get_json(url, params=None):
    response = requests.get(url, params=params, timeout=(8, 40), allow_redirects=False,
                            headers={'User-Agent': 'CNCFResearchRadar/1.0'})
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 10_000_000:
        raise ValueError('论文日期元数据响应无效')
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get('message'), dict):
        raise ValueError('论文日期元数据格式无效')
    return data['message']


def same_paper(record, row):
    titles = row.get('title', [])
    if not isinstance(titles, list) or not titles or not isinstance(titles[0], str) or title_key(plain(titles[0])) != title_key(plain(record['title'])):
        return False
    doi = record['paper'].get('doi')
    if doi:
        return doi.casefold() == str(row.get('DOI', '')).casefold()
    names = {title_key(a.get('given', '') + ' ' + a.get('family', '')) for a in (row.get('author') or [])
             if isinstance(a, dict) and isinstance(a.get('given', ''), str) and isinstance(a.get('family', ''), str)}
    return bool(names & {title_key(a) for a in record['authors']})


def apply_crossref(record, row):
    if not same_paper(record, row):
        return False
    doi = row.get('DOI', '')
    if not re.fullmatch(r'10\.\d{4,9}/\S+', doi, re.I):
        return False
    paper = record['paper']
    paper['doi'] = doi.lower()
    for field, kind in (('published-online', 'published_online'), ('published-print', 'published_print'),
                        ('published', 'publication')):
        date = row.get(field)
        parts = date.get('date-parts') if isinstance(date, dict) else None
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], list):
            continue
        parts = parts[0]
        if 1 <= len(parts) <= 3 and all(type(p) is int for p in parts):
            value = '-'.join(str(p) if i == 0 else f'{p:02d}' for i, p in enumerate(parts))
            remember_date(paper, value, kind, 'https://api.crossref.org/works/' + quote(doi, safe='/'))
    record['published'] = formal_day(paper) or record['published']
    if not record['summary'] and isinstance(row.get('abstract'), str):
        from .topics import plain
        record['summary'] = plain(row['abstract'])
        if record['summary']:
            paper.update(abstract_source='Crossref', abstract_url='https://api.crossref.org/works/' + quote(doi, safe='/'))
    return True


def due(value, days):
    from .core import parse_time, utcnow
    return not value or utcnow() - parse_time(value) >= timedelta(days=days)


def crossref_dates(reader, source, records, progress=None):
    from .core import utcnow
    warning = []
    rows = []
    prefix = source.get('crossref_prefix')
    if prefix:
        cache = reader.get_tag(source['url'], 'radar.crossref_dates', {})
        identity = [prefix, source['crossref_title'], source['year']]
        if cache.get('identity') != identity:
            cache = {}
        if due(cache.get('attempted'), 1) and due(cache.get('checked'), 7):
            cache['identity'] = identity
            cache['attempted'] = utcnow().isoformat()
            try:
                if progress:
                    progress('Crossref 核验本届论文集日期')
                message = get_json('https://api.crossref.org/works', {
                    'query.container-title': source['crossref_title'], 'rows': 1000,
                    'filter': f"prefix:10.1145,type:proceedings-article,from-pub-date:{source['year']}-01-01,until-pub-date:{source['year']}-12-31",
                    'select': 'DOI,title,author,published,published-online,published-print,abstract'})
                items = message.get('items')
                if not isinstance(items, list) or len(items) > 1000 or any(not isinstance(r, dict) for r in items):
                    raise ValueError('Crossref 论文目录无效')
                cache.update(identity=identity, rows=[r for r in items if str(r.get('DOI', '')).startswith(prefix)],
                             checked=utcnow().isoformat(), error=False)
            except (requests.RequestException, ValueError, KeyError, TypeError):
                cache['error'] = True
            reader.set_tag(source['url'], 'radar.crossref_dates', cache)
        rows = cache.get('rows', [])
        if cache.get('error'):
            warning.append('Crossref 批量日期补查失败，已保留缓存，至少 24 小时后重试。')
    by_title = {}
    for row in rows:
        if row.get('title'):
            by_title.setdefault(title_key(plain(row['title'][0])), []).append(row)
    pending = []
    for record in records:
        if formal_day(record['paper']):
            continue
        matches = [row for row in by_title.get(title_key(record['title']), []) if same_paper(record, row)]
        if len(matches) == 1 and apply_crossref(record, matches[0]):
            continue
        if due(record['paper'].get('crossref_attempted'), 7):
            pending.append(record)
    # Bound fallback requests; older attempts sort first so later papers are not starved.
    pending.sort(key=lambda r: r['paper'].get('crossref_attempted', ''))
    if len(pending) > 5:
        warning.append(f'Crossref 本轮补查 5 篇，其余 {len(pending) - 5} 篇后续轮次继续。')
    for index, record in enumerate(pending[:5], 1):
        if progress:
            progress(f'Crossref 日期补查 {index}/{min(5, len(pending))} 篇')
        paper = record['paper']
        paper['crossref_attempted'] = utcnow().isoformat()
        doi = paper.get('doi')
        try:
            if doi:
                rows = [get_json('https://api.crossref.org/works/' + quote(doi, safe='/'))]
            else:
                rows = get_json('https://api.crossref.org/works', {'query.title': record['title'][:240], 'rows': 3}).get('items', [])
                if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                    raise ValueError('Crossref 论文检索结果无效')
                rows = [r for r in rows if r.get('type') == 'proceedings-article' and any(
                    source['venue'].casefold() in name.casefold() for name in r.get('container-title', []))]
            matches = [row for row in rows if same_paper(record, row)]
            if len(matches) == 1:
                apply_crossref(record, matches[0])
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
            warning.append('部分 Crossref 日期补查失败，已有日期保留，后续轮次继续补查。')
    return warning


def arxiv_match(record):
    wait_for_arxiv()
    response = requests.get('https://export.arxiv.org/api/query', timeout=(8, 30), allow_redirects=False,
                            params={'search_query': 'ti:"' + record['title'][:240].replace('"', ' ') + '"', 'max_results': 3},
                            headers={'User-Agent': 'CNCFResearchRadar/1.0'})
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 3_000_000:
        raise ValueError('arXiv 日期响应无效')
    root = ElementTree.fromstring(response.content)
    ns = {'a': 'http://www.w3.org/2005/Atom'}
    if root.tag != '{http://www.w3.org/2005/Atom}feed':
        raise ValueError('arXiv 返回内容不是论文目录')
    for entry in root.findall('a:entry', ns):
        title = entry.findtext('a:title', '', ns)
        people = {title_key(a.findtext('a:name', '', ns)) for a in entry.findall('a:author', ns)}
        if title_key(title) != title_key(record['title']) or not people & {title_key(a) for a in record['authors']}:
            continue
        url = canonical_url(entry.findtext('a:id', '', ns))
        if not url.startswith('https://arxiv.org/abs/'):
            continue
        for field, kind in (('published', 'preprint'), ('updated', 'preprint_updated')):
            value = entry.findtext('a:' + field, '', ns)
            try:
                datetime.fromisoformat(value.replace('Z', '+00:00'))
            except ValueError:
                continue
            remember_date(record['paper'], value[:10], kind, url)
        if not record['summary']:
            from .topics import plain
            record['summary'] = plain(entry.findtext('a:summary', '', ns))
            if record['summary']:
                record['paper'].update(abstract_source='arXiv', abstract_url=url)
        return True
    return False


def enrich_dates(reader, source, records, progress=None):
    from .core import utcnow
    try:
        warnings = crossref_dates(reader, source, records, progress=progress)
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
        warnings = ['Crossref 日期响应无效，已有日期保留。']
    pending = [r for r in records if not r['published'] and not any(
        d['kind'] == 'preprint' for d in r['paper'].get('dates', [])) and due(r['paper'].get('arxiv_attempted'), 7)]
    pending.sort(key=lambda r: r['paper'].get('arxiv_attempted', ''))
    if not pending:
        return list(dict.fromkeys(warnings))
    # Cache a shared cooldown so a 429 does not cause one retry per conference.
    cooldown = reader.get_tag((), 'radar.arxiv_dates_paused', None)
    if not due(cooldown, 1):
        return warnings + ['arXiv 日期补查暂停中，已有结果保留，至少 24 小时后继续。']
    if len(pending) > 5:
        warnings.append(f'arXiv 本轮最多补查 5 篇，其余 {len(pending) - 5} 篇后续轮次继续。')
    for index, record in enumerate(pending[:5], 1):
        if progress:
            progress(f'arXiv 日期与摘要补查 {index}/{min(5, len(pending))} 篇')
        record['paper']['arxiv_attempted'] = utcnow().isoformat()
        try:
            arxiv_match(record)
        except (requests.RequestException, ValueError, ElementTree.ParseError):
            reader.set_tag((), 'radar.arxiv_dates_paused', utcnow().isoformat())
            warnings.append('arXiv 日期补查失败或限流，已有结果保留，至少 24 小时后继续。')
            break
    return list(dict.fromkeys(warnings))
