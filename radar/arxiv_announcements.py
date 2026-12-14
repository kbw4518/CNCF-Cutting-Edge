"""Local matching for the title, abstract and category clauses in arXiv sources."""

import base64
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
import json
import re
from time import monotonic, sleep
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree
import zlib

import requests
from bs4 import BeautifulSoup

from .paper_dates import wait_for_arxiv
from .topics import plain


PHYSICS = ('astro-ph cond-mat gr-qc hep-ex hep-lat hep-ph hep-th math-ph '
           'nlin nucl-ex nucl-th physics quant-ph').split()
RSS_GROUPS = ('cs', 'math+stat+eess+econ+q-bio+q-fin', '+'.join(PHYSICS))
HISTORY_GROUPS = ('cs', 'stat', 'eess', 'math', 'econ', 'q-bio', 'q-fin', 'grp_physics')
RSS = 'https://rss.arxiv.org/rss/'
CATCHUP = 'https://arxiv.org/catchup'
LAST_HISTORY_REQUEST = None
_LEDGER_CACHE = (None, None)


def _decode_days(saved):
    global _LEDGER_CACHE
    days_z = saved.get('days_z')
    if isinstance(days_z, str) and days_z:
        token = (saved.get('checked'), len(days_z), days_z[:64])
        if _LEDGER_CACHE[0] == token:
            return _LEDGER_CACHE[1]
        decoded = json.loads(zlib.decompress(base64.b64decode(days_z)).decode('utf-8'))
        _LEDGER_CACHE = (token, decoded)
        return decoded
    return saved.get('days', {})


def _encode_days(ledger, checked):
    global _LEDGER_CACHE
    raw = json.dumps(ledger, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    days_z = base64.b64encode(zlib.compress(raw, level=6)).decode('ascii')
    _LEDGER_CACHE = ((checked, len(days_z), days_z[:64]), ledger)
    return days_z


def article(link, title, summary, categories, authors, published):
    path = urlsplit(link).path
    if not re.fullmatch(r'/abs/(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?', path) or not title or not summary or not categories:
        raise ValueError(f'arXiv 公告缺少有效的编号、标题、摘要或学科：{path or "未知编号"}')
    identity = 'https://arxiv.org' + re.sub(r'v\d+$', '', path)
    return dict(id=identity, link=identity, title=plain(title), summary=plain(summary), published=published,
                authors=[{'name': name} for name in authors], categories=categories)


def rss_announcements(content, zone, group):
    channel = ElementTree.fromstring(content).find('channel')
    if channel is None:
        raise ValueError('arXiv RSS 缺少公告频道')
    subjects = channel.findtext('title', '').partition(' updates on arXiv.org')[0]
    if set(subjects.split(', ')) != set(group.split('+')):
        raise ValueError('arXiv RSS 未覆盖全部所选学科')
    day = parsedate_to_datetime(channel.findtext('pubDate')).date()
    stamp = datetime.combine(day, time.min, zone)
    papers = {}
    items = channel.findall('item')
    if len(items) >= 2000:
        return day, None
    for node in items:
        tag = node.findtext('{http://arxiv.org/schemas/atom}announce_type')
        if tag not in ('new', 'cross', 'replace', 'replace-cross'):
            raise ValueError('arXiv RSS 返回未知的公告类型')
        if tag != 'new':
            continue
        if parsedate_to_datetime(node.findtext('pubDate')).date() != day:
            raise ValueError('arXiv RSS 公告日期不一致')
        record = article(node.findtext('link', ''), node.findtext('title', ''),
                         node.findtext('description', '').partition('Abstract:')[2].strip(),
                         [n.text for n in node.findall('category') if n.text], [], stamp)
        creators = node.findtext('{http://purl.org/dc/elements/1.1/}creator', '')
        record['authors'] = [{'name': name} for name in creators.split(', ') if name]
        papers[record['id']] = record
    return day, list(papers.values())


def history_announcements(content, day, zone):
    page = BeautifulSoup(content, 'html.parser')
    header = page.find('h1')
    stamp = datetime.combine(day, time.min, zone)
    label = day.strftime('%a, %d %b %Y')
    if not header or label not in header.get_text(' ', strip=True):
        raise ValueError(f'arXiv 历史目录日期未核实：{day}')
    total = re.search(r'Total of (\d+) entries for', page.get_text(' ', strip=True))
    if total and int(total[1]) == 0:
        return []
    expected = 0
    for heading in page.find_all('h3'):
        match = re.fullmatch(r'New submissions \(showing (\d+) of (\d+) entries\)', heading.get_text(' ', strip=True))
        if match:
            expected = int(match[2])
            break
    else:
        other = [int(n) for n in re.findall(r'(?:Cross|Replacement) submissions \(showing \d+ of (\d+) entries\)', page.get_text(' ', strip=True))]
        if total and other and sum(other) == int(total[1]):
            return []
        raise ValueError(f'arXiv 历史目录缺少首次公开条目数：{day}')
    papers = []
    for row in heading.find_all_next(['dt', 'h3']):
        if row.name == 'h3' or len(papers) == expected:
            break
        data = row.find_next_sibling('dd')
        link = row.select_one('a[href^="/abs/"]')
        if data is None or link is None:
            raise ValueError('arXiv 历史目录条目不完整')
        title = data.select_one('.list-title')
        abstract = data.select_one('p.mathjax')
        subjects = data.select_one('.list-subjects')
        papers.append(article(link['href'], title.get_text(' ', strip=True).removeprefix('Title:').strip() if title else '',
                              abstract.get_text(' ', strip=True) if abstract else '',
                              re.findall(r'\(([a-z-]+(?:\.[A-Za-z-]+)?)\)', subjects.get_text(' ', strip=True)) if subjects else [],
                              [a.get_text(' ', strip=True) for a in data.select('.list-authors a')], stamp))
    if len({p['id'] for p in papers}) != expected:
        raise ValueError(f'arXiv 历史目录仅取到 {len(papers)}/{expected} 篇：{day}')
    return papers


def fetch_history(day, subject, zone):
    global LAST_HISTORY_REQUEST
    if LAST_HISTORY_REQUEST is not None:
        sleep(max(0, 15 - (monotonic() - LAST_HISTORY_REQUEST)))
    LAST_HISTORY_REQUEST = monotonic()
    response = requests.get(CATCHUP, params={'subject': subject, 'date': day.isoformat(), 'include_abs': 'True'}, timeout=(8, 30))
    response.raise_for_status()
    return history_announcements(response.content, day, zone)


def announcement_window(reader, start, now, zone, progress=None):
    """Persist verified day/group coverage so the second source and future runs reuse it."""
    key = 'radar.arxiv.announcements.v1'
    saved = reader.get_tag((), key, {})
    raw_days = _decode_days(saved)
    ledger = {d: dict(values) for d, values in raw_days.items()
              if d >= start.date().isoformat()}

    def store(day, group, papers):
        ledger.setdefault(day.isoformat(), {})[group] = [{k: v for k, v in p.items() if k != 'published'} for p in papers]

    last_check = saved.get('checked')
    if not last_check or now - datetime.fromisoformat(last_check) >= timedelta(minutes=10):
        latest = []
        for group in RSS_GROUPS:
            wait_for_arxiv()
            reply = requests.get(RSS + group, timeout=(8, 35))
            reply.raise_for_status()
            day, papers = rss_announcements(reply.content, zone, group)
            latest.append(day)
            if papers is not None and start.date() <= day <= now.date():
                for subject in (('grp_physics',) if group == RSS_GROUPS[-1] else group.split('+')):
                    # Combined feeds may include several primary subjects. Deduplication below is by paper ID.
                    store(day, subject, papers if subject == group.split('+')[0] or subject == 'grp_physics' else [])
        end = min(now.date(), *latest)
        checked_iso = now.isoformat()
        pending = []
        day = end
        while day >= start.date():
            if day.weekday() < 5:
                pending.extend((day, subject) for subject in HISTORY_GROUPS
                               if subject not in ledger.get(day.isoformat(), {}))
            day -= timedelta(days=1)
        history_err = None
        try:
            for day, subject in pending[:8]:
                if progress:
                    progress(f'arXiv 补核公告 {day} · {subject}')
                try:
                    store(day, subject, fetch_history(day, subject, zone))
                except (requests.RequestException, ValueError) as error:
                    history_err = f'{day} / {subject}：{error}'
                    break
        finally:
            saved = {'days_z': _encode_days(ledger, checked_iso), 'end': end.isoformat(), 'checked': checked_iso}
            if history_err:
                saved['history_error'] = history_err
            reader.set_tag((), key, saved)
    end = date.fromisoformat(saved['end'])
    if end < start.date():
        raise ValueError(f'arXiv 公告尚未覆盖当前范围，最新公告：{end}')
    records = {}
    day = end
    while day >= start.date():
        groups = ledger.get(day.isoformat(), {})
        if day.weekday() < 5 and not set(HISTORY_GROUPS).issubset(groups):
            break
        for papers in groups.values():
            for paper in papers:
                records.setdefault(paper['id'], {**paper, 'published': datetime.combine(day, time.min, zone)})
        day -= timedelta(days=1)
    coverage = datetime.combine(day + timedelta(days=1), time.min, zone)
    cutoff = min(now, datetime.combine(end + timedelta(days=1), time.min, zone) - timedelta(microseconds=1))
    if coverage > cutoff:
        raise ValueError(f'arXiv {end} 的公告目录尚未收齐：{saved.get("history_error", "待核对")}')
    return records.values(), coverage, cutoff, saved.get('history_error')


def announcement_filter(url):
    query = parse_qs(urlsplit(url).query)['search_query'][0]
    tokens = re.findall(r'(?:ti|abs|cat):(?:"[^"]+"|[^\s()"]+)|[()]|[^\s()]+', query)

    def take(value):
        if tokens and tokens[-1] == value:
            tokens.pop()
            return True
        return False

    def term():
        if take('('):
            matcher = expression()
            if not take(')'):
                raise ValueError('Invalid arXiv query: missing closing parenthesis')
            return matcher
        match = re.fullmatch(r'(ti|abs|cat):(?:"([^"]+)"|([^\s()"]+))', tokens.pop() if tokens else '')
        if not match:
            raise ValueError('Unsupported arXiv query clause')
        field, phrase, word = match.groups()
        if field == 'cat':
            return lambda item: (phrase or word) in item['categories']
        words = re.findall(r'\w+', (phrase or word).casefold())
        pattern = re.compile(r'\b' + r'\W+'.join(map(re.escape, words)) + r'\b', re.IGNORECASE)
        key = 'title' if field == 'ti' else 'summary'
        return lambda item: bool(pattern.search(item[key]))

    def conjunction():
        terms = [term()]
        while take('AND'):
            terms.append(term())
        return lambda item: all(test(item) for test in terms)

    def expression():
        terms = [conjunction()]
        while take('OR'):
            terms.append(conjunction())
        return lambda item: any(test(item) for test in terms)

    tokens.reverse()
    result = expression()
    if tokens:
        raise ValueError('Unsupported trailing arXiv query clauses')
    return result
