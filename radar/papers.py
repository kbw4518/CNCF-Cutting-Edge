"""Public conference lists and abstracts; dates are never inferred from discovery."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import re
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .topics import canonical_url, plain, safe_url, title_key
from .paper_dates import date_value, enrich_dates, formal_day, remember_date
from .paper_metadata import doi_value, enrich_abstracts

PARSERS = ("usenix", "mlsys", "eurosys", "sosp", "socc", "asplos", "sigcomm", "atc")

# The 2026 schedule retained two working titles after the proceedings were published.
ATC_2026_TITLES = {
    'UBASE: An AI Search Engine for Trillion-Scale Vector Data Management':
        'UBASE: An AI Search Engine for Trillion-Scale Vector Data Management at ByteDance',
    'EBFuzz: Breaking Hidden Structural Assumptions in Compilers via Extended Assembly Injection':
        'EBFuzz: Fuzzing Hidden Structural Assumptions in Compilers with Extended Inline Assembly',
}


def authors(value):
    value = re.sub(r"\([^)]*\)", "", value)
    return [name.strip(' ,;-') for name in re.split(r"[;,]|\band\b", value) if name.strip(' ,;-')][:100]


def publication_day(value):
    # A year or month is not a publication day; never substitute January 1.
    if not re.fullmatch(r"\d{4}[-/]\d{2}[-/]\d{2}", value or ""):
        return None
    return datetime.strptime(value.replace('/', '-'), '%Y-%m-%d').replace(tzinfo=timezone.utc).isoformat()


def page(url):
    with requests.Session() as session:
        session.mount('https://', HTTPAdapter(max_retries=Retry(total=1, backoff_factor=0.5,
                      status_forcelist=(429, 502, 503, 504), respect_retry_after_header=False)))
        response = session.get(url, timeout=(8, 30), headers={"User-Agent": "CNCFResearchRadar/1.0"})
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 3_000_000:
        raise ValueError("会议页面响应异常或超过大小限制")
    response.encoding = 'utf-8'
    return BeautifulSoup(response.text, 'html.parser')


def parse_index(soup, source):
    parser, url = source['parser'], source['url']
    records = []

    def add(title, link, people='', abstract='', listed=False):
        title = plain(title)
        link = safe_url(urljoin(url, link))
        if len(title) < 8 or not link:
            return
        doi = re.search(r'/doi/(10\.[^?#]+)', link)
        records.append({'title': title, 'url': link, 'summary': plain(abstract), 'authors': authors(people),
                        'published': None, 'paper': {'venue': source['venue'], 'year': source['year'],
                        'doi': doi[1].lower() if doi else '', 'list_entry': listed}})

    if parser == 'usenix':
        for node in soup.select('article.node-paper'):
            anchor = node.select_one('h2 a[href*="/presentation/"]')
            if not anchor or '/keynote' in anchor['href']:
                continue
            if re.search(r'\b(keynote|award presentation)\b', anchor.get_text(' ', strip=True), re.I):
                continue
            people = node.select_one('.field-name-field-paper-people-text')
            if people:
                for affiliation in people.select('em'):
                    affiliation.decompose()
            abstract = node.select_one('.field-name-field-paper-description-long')
            add(anchor.get_text(' ', strip=True), anchor['href'], people.get_text(';', strip=True) if people else '',
                str(abstract) if abstract else '')
    elif parser == 'mlsys':
        for node in soup.select('li.conference'):
            anchor = node.select_one('a[title="paper title"][href*="-Abstract-"]')
            people = node.select_one('.paper-authors')
            if anchor:
                add(anchor.get_text(' ', strip=True), anchor['href'], people.get_text(' ', strip=True) if people else '')
    elif parser == 'eurosys':
        for row in soup.select('tr'):
            anchor = row.select_one('td a[href*="/doi/10."]')
            cells = row.select('td')
            if anchor and len(cells) >= 2:
                add(anchor.get_text(' ', strip=True), anchor['href'], cells[1].get_text(' ', strip=True))
    elif parser == 'sosp':
        for node in soup.select('ul.paperlist > li'):
            title, people = node.select_one('b'), node.select_one('em')
            if title:
                add(title.get_text(' ', strip=True), url, people.get_text(' ', strip=True) if people else '', listed=True)
    elif parser == 'atc':
        titles = ATC_2026_TITLES if source['year'] == 2026 else {}
        for node in soup.select('main td:has(> em)'):
            title, people = node.select_one(':scope > strong'), node.select_one(':scope > em')
            if title:
                name = title.get_text(' ', strip=True)
                add(titles.get(name, name), url, people.get_text(' ', strip=True), listed=True)
    elif parser == 'socc':
        for node in soup.select('li[id^="paper-"]'):
            title, people = node.select_one('.ptitle'), node.select_one('.authors')
            if title:
                for badge in title.select('.badge, .tag, .paper-type, .ptype'):
                    badge.decompose()
                add(title.get_text(' ', strip=True), '#' + node['id'], people.get_text(' ', strip=True) if people else '', listed=True)
    elif parser == 'asplos':
        for node in soup.select('.paper'):
            title, people = node.select_one('.paper-title'), node.select_one('.paper-authors')
            if title:
                add(title.get_text(' ', strip=True), url, people.get_text(' ', strip=True) if people else '', listed=True)
    elif parser == 'sigcomm':
        for title in soup.select('.paper-title[data-pdf]'):
            if not safe_url(title.get('data-pdf')):
                continue
            people = title.parent.select_one('.table-description')
            abstract = title.parent.find_next_sibling()
            abstract = abstract if abstract and 'paper-abstract' in abstract.get('class', []) else None
            add(title.get_text(' ', strip=True), title['data-pdf'], people.get_text(' ', strip=True) if people else '',
                str(abstract) if abstract else '')
    else:
        raise ValueError('不支持的会议页面解析器')
    if not records:
        raise ValueError('未识别到有效论文列表，可能是页面改版、访问校验或尚未发布；不会当作采集成功')
    unique = {}
    for record in records:
        record['id'] = 'paper:' + hashlib.sha256((title_key(record['title']) if record['paper']['list_entry']
                                                else canonical_url(record['url'])).encode()).hexdigest()
        unique[record['id']] = record
    return list(unique.values())


def mlsys_detail(record):
    soup = page(record['url'])
    meta = lambda name: soup.select_one(f'meta[name="{name}"]')
    title = meta('citation_title')
    if not title or title_key(title.get('content', '')) != title_key(record['title']):
        raise ValueError('单篇摘要页与论文标题不匹配')
    abstract = soup.select_one('.paper-abstract, #abstract')
    date = meta('citation_publication_date')
    if abstract:
        record['summary'] = plain(str(abstract))
        if record['summary']:
            record['paper'].update(abstract_source=record['paper']['venue'], abstract_url=record['url'])
    paper = record['paper']
    if date:
        remember_date(paper, date.get('content'), 'publication', record['url'])
    bibtex = soup.get_text('\n')
    year = re.search(r'\byear\s*=\s*[{\"]?(\d{4})', bibtex)
    month = re.search(r'\bmonth\s*=\s*[{\"]?([a-zA-Z]+|\d{1,2})', bibtex)
    if year and month:
        months = ['jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec']
        token = month[1].lower()[:3]
        number = months.index(token) + 1 if token in months else int(token) if token.isdigit() else 0
        remember_date(paper, f'{year[1]}-{number:02d}', 'publication', record['url'])
    record['published'] = formal_day(paper) or record['published']
    people = [m.get('content', '') for m in soup.select('meta[name="citation_author"]')]
    if people:
        record['authors'] = [' '.join(reversed(name.split(', ', 1))) for name in people]
    record['paper']['detail_checked'] = True
    pdf = meta('citation_pdf_url')
    record['paper']['pdf'] = safe_url(pdf.get('content')) if pdf else ''
    return record


def proceedings_date(soup, source):
    # Only explicit availability wording is evidence; never use an event schedule or page metadata.
    text = soup.get_text(' ', strip=True)
    match = re.search(r'to everyone (?:beginning )?on\s+(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday),?\s+'
                      r'([A-Z][a-z]+)\s+(\d{1,2})(?:,?\s+(20\d{2}))?', text)
    if not match:
        return None
    try:
        value = datetime.strptime(f"{match[1]} {match[2]} {match[3] or source['year']}", '%B %d %Y').strftime('%Y-%m-%d')
        return value if date_value(value) else None
    except ValueError:
        return None


def collect_conference(reader, source, progress=None, index=None):
    from .core import parse_time, utcnow

    index = index if index is not None else page(source['url'])
    records = parse_index(index, source)
    public_day = proceedings_date(index, source) if source['parser'] == 'usenix' else None
    old = {entry.id: entry for entry in reader.get_entries(feed=source['url'])}
    old_links = {entry.link: entry for entry in old.values()} if source['parser'] == 'socc' else {}
    details = []
    for record in records:
        official_summary = bool(record['summary'])
        # Cleaned badge text must not create a second copy or lose saved/read state.
        legacy = old_links.get(record['url'])
        if record['id'] not in old and legacy:
            record['id'] = legacy.id
        entry = old.get(record['id'])
        metadata = reader.get_tag(entry, 'radar.paper', {}) if entry else {}
        same_title = entry and (title_key(entry.title or '') == title_key(record['title']) or
                              (legacy and title_key(re.sub(r'\s+(?:Industry|Short)(?:\s+Paper)?$', '', entry.title or '', flags=re.I)) == title_key(record['title'])))
        if same_title:
            record['paper'] = {**metadata, **{k: v for k, v in record['paper'].items() if v or k not in metadata}}
            record['published'] = entry.published.isoformat() if entry.published else None
            record['summary'] = record['summary'] or entry.summary or ''
            if record['published'] and not formal_day(record['paper']):
                remember_date(record['paper'], record['published'][:10], 'publication', record['url'])
        if record['summary'] and (official_summary or not same_title or not metadata.get('abstract_source')):
            record['paper'].update(abstract_source=source['name'], abstract_url=record['url'])
        if public_day:
            remember_date(record['paper'], public_day, 'proceedings_public', source['url'])
        if source['parser'] == 'mlsys' or (source.get('enrich_dates') and source['parser'] == 'usenix'):
            # shortcut: published details are stable; recheck when the indexed title changes.
            if same_title and metadata.get('detail_checked'):
                record['authors'] = [a.name for a in entry.authors]
            else:
                if urlsplit(record['url']).hostname != urlsplit(source['url']).hostname:
                    raise ValueError('摘要链接不属于会议论文官网')
                details.append(record)
    failures = 0

    def enrich(record):
        try:
            mlsys_detail(record)
            if record['paper'].get('abstract_source') == source['venue']:
                record['paper']['abstract_source'] = source['name']
            return record, False
        except (requests.RequestException, ValueError):
            return record, True

    with ThreadPoolExecutor(max_workers=3) as pool:
        for _, failed in pool.map(enrich, details):
            failures += failed
    warnings = enrich_dates(reader, source, records, progress=progress) if source.get('enrich_dates') else []
    if source.get('enrich_abstracts'):
        warnings += enrich_abstracts(reader, records, progress)
    if source['parser'] == 'atc':
        for record in records:
            doi = doi_value(record['paper'].get('doi'))
            if doi:
                record['url'] = 'https://doi.org/' + quote(doi, safe='/')
    new = modified = 0
    for record in records:
        entry = old.get(record['id'])
        signature = hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if entry and reader.get_tag(entry, 'radar.paper.signature', '') == signature:
            continue
        first_seen = reader.get_tag(entry, 'radar.first_seen', entry.added.isoformat()) if entry else utcnow().isoformat()
        reader.add_entry({'feed_url': source['url'], 'id': record['id'], 'link': record['url'],
                          'title': record['title'], 'summary': record['summary'],
                          'published': parse_time(record['published']),
                          'authors': [{'name': name} for name in record['authors']]}, overwrite=bool(entry))
        ref = (source['url'], record['id'])
        reader.set_tag(ref, 'radar.first_seen', first_seen)
        reader.set_tag(ref, 'radar.paper', record['paper'])
        reader.set_tag(ref, 'radar.stage', source['stage'])
        reader.set_tag(ref, 'radar.paper.signature', signature)
        new += entry is None
        modified += entry is not None
    missing = sum(not record['summary'] for record in records)
    warning = f'{missing} 篇仅提供标题与作者，未取得摘要；不会补写内容。' if missing else None
    if failures:
        warning = f'{failures} 篇详情补查失败，已保存目录信息，下轮重试。' + (warning or '')
    if warnings:
        warning = (warning or '') + ''.join(warnings)
    reader.set_tag(source['url'], 'radar.catalogue', {
        'checked': utcnow().isoformat(), 'complete': not bool(index.select('a[rel="next"], .pagination .next')),
        'expected': len(records), 'ids': [r['id'] for r in records], 'basis': '官方本届论文目录'})
    return new, modified, warning


def discover_editions(radar, reader):
    from .core import atomic_text, utcnow
    from .paper_dates import due
    if not due(reader.get_tag((), 'radar.editions_checked', None), 1):
        return []
    latest = {}
    for source in radar.sources:
        if source['kind'] == 'conference' and source.get('edition_url_template') and source.get('enabled', True):
            if source['year'] > latest.get(source['venue'], {}).get('year', 0):
                latest[source['venue']] = source
    added = []
    for source in latest.values():
        for year in range(source['year'] + 1, utcnow().astimezone(radar.zone).year + 1):
            url = source['edition_url_template'].format(year=year, yy=str(year)[-2:])
            candidate = {**source, 'id': source['venue'].lower() + '-' + str(year), 'year': year,
                         'name': f"{source['venue']} {year} 论文", 'url': url}
            if url in radar.by_url:
                continue
            for key in ('crossref_prefix', 'crossref_title', 'previous_urls', 'event_end', 'paper_exclusions'):
                candidate.pop(key, None)
            try:
                soup = page(url)
                text = soup.get_text(' ', strip=True)
                if str(year) not in text or source['venue'].casefold() not in text.casefold():
                    continue
                # A new edition can open before its paper programme is available.
                for tag in soup.select('script[type="application/ld+json"]'):
                    try:
                        values = json.loads(tag.string or tag.get_text())
                        values = values if isinstance(values, list) else [values]
                        for value in values:
                            if not isinstance(value, dict) or value.get('@type') not in ('Event', 'EducationEvent', 'BusinessEvent'):
                                continue
                            end = date_value(str(value.get('endDate', ''))[:10])
                            if end and end[1] == 'day' and int(end[0][:4]) == year:
                                candidate['event_end'] = end[0]
                    except (ValueError, TypeError):
                        continue
            except (requests.RequestException, ValueError):
                continue
            reader.add_feed(url, exist_ok=True)
            reader.set_feed_user_title(url, candidate['name'])
            reader.disable_feed_updates(url)
            radar.sources.append(candidate)
            radar.by_url[url] = candidate
            added.append(candidate['name'])
    if added:
        atomic_text(radar.config_path, json.dumps(radar.config, ensure_ascii=False, indent=2))
    reader.set_tag((), 'radar.editions_checked', utcnow().isoformat())
    return added


def collect_journal(reader, source, progress=None, issue=None, profile=None, indexed_since=None):
    from datetime import timedelta
    from .core import utcnow, parse_time
    from .paper_dates import get_json, apply_crossref
    old = {entry.id: entry for entry in reader.get_entries(feed=source['url'])}
    records, cursor, seen, cursors = [], '*', set(), set()
    now = utcnow().date()
    date_filter = (f'from-index-date:{indexed_since}' if indexed_since else
                   f'from-pub-date:{now - timedelta(days=180)},until-pub-date:{now + timedelta(days=365)}')
    while True:
        # Early-access papers may already be assigned to a future print issue.
        data = get_json(source['url'], {'filter': f'type:journal-article,{date_filter}',
                                       'rows': 100, 'cursor': cursor})
        rows = data.get('items')
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError('期刊公开元数据格式无效')
        for row in rows:
            if issue and (str(row.get('volume') or ''), str(row.get('issue') or '')) != tuple(issue):
                continue
            doi = doi_value(row.get('DOI'))
            titles = row.get('title')
            if not doi or not isinstance(titles, list) or not titles or not isinstance(titles[0], str):
                continue
            if doi in seen:
                continue
            seen.add(doi)
            id = 'paper:' + hashlib.sha256(doi.lower().encode()).hexdigest()
            entry = old.get(id)
            paper = reader.get_tag(entry, 'radar.paper', {}) if entry else {}
            paper.update(doi=doi, venue=source['venue'], journal=True)
            paper.update(volume=str(row.get('volume') or ''), issue=str(row.get('issue') or ''))
            record = {'id': id, 'title': plain(titles[0]), 'url': 'https://doi.org/' + quote(doi, safe='/'),
                      'summary': entry.summary or '' if entry else '', 'authors': [
                          ' '.join(v for v in [a.get('given'), a.get('family')] if isinstance(v, str))
                          for a in (row.get('author') or []) if isinstance(a, dict)],
                      'published': None, 'paper': paper}
            if not apply_crossref(record, row):
                continue
            dated = next((d['value'] for d in paper.get('dates', []) if d['kind'] == 'publication'), None)
            paper['year'] = int(dated[:4]) if dated else now.year
            records.append(record)
        if len(rows) < 100:
            break
        next_cursor = data.get('next-cursor')
        cursors.add(cursor)
        if not isinstance(next_cursor, str) or next_cursor in cursors:
            raise ValueError('期刊分页未前进，未将不完整结果视为成功')
        cursor = next_cursor
    if not records and indexed_since:
        return 0, 0, None
    if profile:
        from .personalization import profile_boost
        records.sort(key=lambda record: profile_boost(record, profile), reverse=True)
    warnings = enrich_abstracts(reader, records, progress)
    if not records:
        warnings.append('本范围未取得已登记的期刊论文；公开元数据可能延迟，不代表期刊没有新论文。')
    new = modified = 0
    for record in records:
        entry = old.get(record['id'])
        signature = hashlib.sha256(json.dumps(record, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if entry and reader.get_tag(entry, 'radar.paper.signature', '') == signature:
            continue
        first_seen = reader.get_tag(entry, 'radar.first_seen', entry.added.isoformat()) if entry else utcnow().isoformat()
        reader.add_entry({'feed_url': source['url'], 'id': record['id'], 'link': record['url'], 'title': record['title'],
                          'summary': record['summary'], 'published': parse_time(record['published']),
                          'authors': [{'name': name} for name in record['authors']]}, overwrite=bool(entry))
        ref = (source['url'], record['id'])
        reader.set_tag(ref, 'radar.first_seen', first_seen)
        reader.set_tag(ref, 'radar.paper', record['paper'])
        reader.set_tag(ref, 'radar.stage', source['stage'])
        reader.set_tag(ref, 'radar.paper.signature', signature)
        new += entry is None
        modified += entry is not None
    inventory = {record['id']: record['summary'] for record in records}
    if indexed_since:
        for id, entry in old.items():
            if id in inventory:
                continue
            paper = reader.get_tag(entry, 'radar.paper', {})
            if [paper.get('volume'), paper.get('issue')] == issue:
                inventory[id] = entry.summary
    missing = sum(not summary for summary in inventory.values())
    if missing:
        warnings.append(f'{missing} 篇尚无公开摘要，保留待补查；不会按低相关直接略过。')
    reader.set_tag(source['url'], 'radar.catalogue', {
        'checked': utcnow().isoformat(), 'complete': False, 'expected': None,
        'ids': sorted(inventory), 'basis': 'Crossref 索引，尚需核对最新卷期及完整目录'})
    return new, modified, ''.join(warnings) or None


def check_conference(reader, source, zone, progress=None):
    """Check a programme once; only a changed, finished edition needs full retrieval."""
    from .core import utcnow
    state = reader.get_tag(source['url'], 'radar.monitor', {})
    index = page(source['url'])
    try:
        records = parse_index(index, source)
    except ValueError:
        message = '尚未识别到论文目录；若官网已展出，请手动补充标题与摘要并核对目录。'
        reader.set_tag(source['url'], 'radar.monitor', {**state, 'checked': utcnow().isoformat(),
                       'status': 'waiting', 'message': message})
        return 0, 0, message
    signature = hashlib.sha256(json.dumps(sorted((r['id'], r['title']) for r in records)).encode()).hexdigest()
    end = source.get('event_end')
    if not end or end >= utcnow().astimezone(zone).date().isoformat():
        message = ('论文目录已展出，但未核验会议结束日期；请核验日期后再导入。' if not end else
                   f'论文目录已展出（{len(records)} 篇）；会议尚未结束，保留占位，结束后采集。')
        reader.set_tag(source['url'], 'radar.monitor', {**state, 'checked': utcnow().isoformat(),
                       'status': 'announced', 'message': message, 'papers': len(records)})
        return 0, 0, None
    if state.get('collected_signature') == signature:
        reader.set_tag(source['url'], 'radar.monitor', {**state, 'checked': utcnow().isoformat(),
                       'message': '论文目录未变化；不重复检索摘要，缺失部分等待手动补齐。'})
        return 0, 0, state.get('warning')
    result = collect_conference(reader, source, progress=progress, index=index)
    reader.set_tag(source['url'], 'radar.monitor', {'checked': utcnow().isoformat(),
                   'status': 'manual' if result[2] else 'collected', 'collected_signature': signature,
                   'message': '发现新论文目录，已采集；缺失资料见会议页及手动目录。' if result[2] else '新论文目录已采集。',
                   'warning': result[2], 'papers': len(records)})
    return result


def journal_issue_order(row):
    stamp, volume, issue = row
    return stamp, int(volume) if volume.isdecimal() else -1, int(issue) if issue.isdecimal() else -1, volume, issue


def check_journal(reader, source, progress=None, profile=None):
    """Find new issues and merge newly indexed papers into the current issue."""
    from datetime import timedelta
    from .core import parse_time, utcnow
    from .paper_dates import get_json
    started = utcnow()
    today = started.date().isoformat()
    data = get_json(source['url'], {'filter': f'type:journal-article,until-pub-date:{today}',
                    'sort': 'published-print', 'order': 'desc', 'rows': 100,
                    'select': 'DOI,volume,issue,published-print,published,title'})
    rows = data.get('items')
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('期刊新卷期检查响应无效')
    choices = []
    for row in rows:
        date = row.get('published-print') or row.get('published')
        values = date.get('date-parts') if isinstance(date, dict) else None
        if not isinstance(values, list) or not values or not isinstance(values[0], list):
            continue
        parts = values[0]
        if not 1 <= len(parts) <= 3 or any(type(v) is not int for v in parts):
            continue
        stamp = '-'.join(f'{v:02d}' if i else str(v) for i, v in enumerate(parts))
        if row.get('volume') and row.get('issue') and date_value(stamp) and stamp <= today:
            choices.append((stamp, str(row['volume']), str(row['issue'])))
    previous = reader.get_tag(source['url'], 'radar.monitor', {})
    if not choices:
        message = '公开索引未提供可核验的最新卷期，无法确认是否更新；请手动核对期刊目录。'
        reader.set_tag(source['url'], 'radar.monitor', {**previous, 'checked': utcnow().isoformat(),
                       'status': 'unknown', 'message': message})
        return 0, 0, message
    _, volume, issue = max(choices, key=journal_issue_order)
    current = [volume, issue]
    known = previous.get('issue')
    watermark = parse_time(previous.get('indexed_through')) if known == current else None
    indexed_since = (watermark.date() - timedelta(days=1)).isoformat() if watermark else None
    result = collect_journal(reader, source, progress=progress, issue=current, profile=profile,
                             **({'indexed_since': indexed_since} if indexed_since else {}))
    new, modified, warning = result
    if known != current and not new and not modified and not any(
            [paper.get('volume'), paper.get('issue')] == current
            for entry in reader.get_entries(feed=source['url'])
            for paper in [reader.get_tag(entry, 'radar.paper', {})]):
        raise ValueError('检测到新卷期，但未取到对应论文；请手动补充目录，下一轮会重试')
    state = {'checked': utcnow().isoformat(), 'indexed_through': started.isoformat(),
             'issue': current, 'volume': volume, 'number': issue}
    if known != current:
        message = f'发现新一期：卷 {volume}，期 {issue}，已尽可能补充公开摘要。'
    elif new or modified:
        message = f'卷 {volume}，期 {issue} 有增补：新增 {new} 篇，更新 {modified} 篇。'
    else:
        message = f'公开索引未发现新一期或同一期增补（卷 {volume}，期 {issue}）。'
        warning = warning or previous.get('warning')
    status = ('manual' if warning else 'collected') if known != current or new or modified else 'unchanged'
    reader.set_tag(source['url'], 'radar.monitor', {**state, 'status': status, 'message': message, 'warning': warning})
    return new, modified, warning
