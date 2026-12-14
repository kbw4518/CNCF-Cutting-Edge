"""Public abstract enrichment; aggregator dates remain unverified evidence."""

from concurrent.futures import ThreadPoolExecutor
import re
import time
from urllib.parse import quote
from xml.etree import ElementTree

import requests

from .paper_dates import date_value, due
from .topics import plain, safe_url, title_key


def doi_value(value):
    value = re.sub(r'^https?://(?:dx\.)?doi\.org/', '', str(value or ''), flags=re.I).lower()
    return value if re.fullmatch(r'10\.\d{4,9}/[^\s<>]+', value) else ''


def openalex_json(params):
    response = requests.get('https://api.openalex.org/works', params=params, timeout=(8, 25),
                            allow_redirects=False, headers={'User-Agent': 'CNCFResearchRadar/1.0'})
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 8_000_000:
        raise ValueError('OpenAlex 响应无效或超过大小限制')
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get('results'), list) or any(not isinstance(r, dict) for r in data['results']):
        raise ValueError('OpenAlex 返回格式无效')
    return data['results']


def apply_openalex(record, work):
    title = work.get('title')
    if not isinstance(title, str) or title_key(title) != title_key(record['title']):
        return False
    doi = doi_value(work.get('doi'))
    expected = record['paper'].get('doi')
    if expected:
        if expected.lower() != doi:
            return False
    else:
        names = {title_key(row['author']['display_name']) for row in work.get('authorships', [])
                 if isinstance(row, dict) and isinstance(row.get('author'), dict) and isinstance(row['author'].get('display_name'), str)}
        if not names & {title_key(name) for name in record['authors']}:
            return False
    url = safe_url(work.get('id'))
    if not url or not re.fullmatch(r'https://openalex.org/W\d+', url):
        return False
    paper = record['paper']
    if doi:
        paper['doi'] = doi
    value = date_value(work.get('publication_date'))
    if value:
        paper['external_dates'] = [{'value': value[0], 'source_url': url, 'source': 'OpenAlex',
                                    'precision': 'unverified', 'note': '聚合日期未独立核验，可能补齐月初或年初；不用于发表时间筛选'}]
    inverted = work.get('abstract_inverted_index')
    if not isinstance(inverted, dict) or not inverted or len(inverted) > 10000:
        paper['abstract_status'] = '公开元数据已匹配，但暂无摘要'
        return True
    positions = {}
    for word, indices in inverted.items():
        if not isinstance(word, str) or not isinstance(indices, list) or len(word) > 1000:
            raise ValueError('OpenAlex 摘要字段无效')
        for index in indices:
            if type(index) is not int or not 0 <= index < 20000 or index in positions:
                raise ValueError('OpenAlex 摘要词位无效')
            positions[index] = word
    if not positions or sorted(positions) != list(range(len(positions))):
        raise ValueError('OpenAlex 摘要词位不完整')
    abstract = plain(' '.join(positions[i] for i in range(len(positions))))
    if not record['summary'] and abstract:
        record['summary'] = abstract
        paper.update(abstract_source='OpenAlex', abstract_url=url, abstract_status='已补充公开摘要')
    return True


def enrich_openalex(reader, records, progress=None):
    from .core import utcnow
    pending = [r for r in records if not r['summary'] and due(r['paper'].get('abstract_attempted'), 1)]
    if not pending:
        return []
    if not due(reader.get_tag((), 'radar.openalex_paused', None), 1 / 24):
        return ['OpenAlex 暂不可用，摘要保留待补查；暂停一小时后随采集重试。']
    errors = 0
    with_doi = [r for r in pending if r['paper'].get('doi')]
    without_doi = [r for r in pending if not r['paper'].get('doi')]
    completed = 0
    for offset in range(0, len(with_doi), 50):
        batch = with_doi[offset:offset + 50]
        if progress:
            progress(f'OpenAlex 补摘要 {completed}/{len(pending)} 篇（按 DOI 批量核验）')
        try:
            works = openalex_json({'filter': 'doi:' + '|'.join(r['paper']['doi'] for r in batch),
                                    'per-page': 100, 'select': 'id,doi,title,authorships,abstract_inverted_index,publication_date'})
            for record in batch:
                matches = [work for work in works if doi_value(work.get('doi')) == record['paper']['doi']]
                matched = len(matches) == 1 and apply_openalex(record, matches[0])
                if not matched:
                    record['paper']['abstract_status'] = '未找到标题与 DOI 一致的公开摘要'
                record['paper']['abstract_attempted'] = utcnow().isoformat()
        except (requests.RequestException, ValueError, KeyError, TypeError):
            reader.set_tag((), 'radar.openalex_paused', utcnow().isoformat())
            for record in batch:
                record['paper'].pop('abstract_attempted', None)
                record['paper']['abstract_status'] = '公开摘要接口暂不可用，等待重试'
            return ['OpenAlex 批量补摘要失败，已有内容保留；暂停一小时后随采集重试。']
        completed += len(batch)

    if without_doi and not due(reader.get_tag((), 'radar.openalex_search_paused', None), 1 / 24):
        return ['OpenAlex 标题检索暂停一小时，DOI 批量查询继续；缺少 DOI 的摘要后续补查。']

    def query(record):
        try:
            return record, openalex_json({'search': record['title'][:240], 'per-page': 3,
                                          'select': 'id,doi,title,authorships,abstract_inverted_index,publication_date'}), False
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return record, [], True

    # Small parallel batches keep a failed service from triggering one request per paper.
    for offset in range(0, len(without_doi), 3):
        batch = without_doi[offset:offset + 3]
        if progress:
            progress(f'OpenAlex 补摘要 {completed}/{len(pending)} 篇（核验标题与作者）')
        with ThreadPoolExecutor(max_workers=3) as pool:
            for record, works, failed in pool.map(query, batch):
                try:
                    matches = [w for w in works if title_key(w.get('title') or '') == title_key(record['title'])]
                    matched = not failed and len(matches) == 1 and apply_openalex(record, matches[0])
                    if not matched:
                        record['paper']['abstract_status'] = '公开摘要接口暂不可用，等待重试' if failed else '未找到标题与作者一致的公开摘要'
                    if not failed:
                        record['paper']['abstract_attempted'] = utcnow().isoformat()
                except (ValueError, KeyError, TypeError):
                    failed = True
                    record['paper']['abstract_status'] = '公开摘要格式无效，等待重试'
                if failed:
                    record['paper'].pop('abstract_attempted', None)
                errors += failed
        completed += len(batch)
        if errors >= 3:
            # Expensive title searches can fail while DOI lookups still work.
            reader.set_tag((), 'radar.openalex_search_paused', utcnow().isoformat())
            break
    return ['部分公开摘要补查失败，已有结果保留；失败条目后续采集重试。'] if errors else []


def apply_semantic_scholar(record, work):
    if not isinstance(work.get('title'), str) or title_key(work['title']) != title_key(record['title']):
        return False
    external = work.get('externalIds')
    doi = doi_value(external.get('DOI')) if isinstance(external, dict) else ''
    expected = doi_value(record['paper'].get('doi'))
    if expected:
        if doi != expected:
            return False
    else:
        names = {title_key(a['name']) for a in work.get('authors', [])
                 if isinstance(a, dict) and isinstance(a.get('name'), str)}
        if not names & {title_key(a) for a in record['authors']}:
            return False
    identifier = work.get('paperId')
    if not isinstance(identifier, str) or not re.fullmatch(r'[0-9a-f]{40}', identifier):
        return False
    abstract = work.get('abstract')
    if abstract is not None and (not isinstance(abstract, str) or len(abstract) > 100000):
        raise ValueError('Semantic Scholar 摘要字段无效')
    if not record['summary'] and abstract:
        record['summary'] = plain(abstract)
        if record['summary']:
            record['paper'].update(abstract_source='Semantic Scholar',
                                   abstract_url='https://www.semanticscholar.org/paper/' + identifier,
                                   abstract_status='已补充公开摘要')
    return True


def semantic_scholar_match(record):
    # The anonymous search/batch routes may be throttled; exact DOI lookups avoid fuzzy matches.
    time.sleep(1)
    response = requests.get('https://api.semanticscholar.org/graph/v1/paper/DOI:' +
                            quote(record['paper']['doi'], safe='/'),
                            params={'fields': 'title,abstract,authors,externalIds'}, timeout=(8, 25),
                            allow_redirects=False, headers={'User-Agent': 'CNCFResearchRadar/1.0'})
    if response.status_code == 404:
        return False
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 3_000_000:
        raise ValueError('Semantic Scholar 响应无效或超过大小限制')
    work = response.json()
    if not isinstance(work, dict):
        raise ValueError('Semantic Scholar 返回格式无效')
    return apply_semantic_scholar(record, work)


def crossref_abstract_match(record):
    from .paper_dates import apply_crossref, get_json, same_paper
    rows = get_json('https://api.crossref.org/works',
                    {'query.title': record['title'][:240], 'rows': 3}).get('items')
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError('Crossref 摘要检索格式无效')
    matches = [row for row in rows if row.get('type') in ('journal-article', 'proceedings-article')
               and same_paper(record, row)]
    if len(matches) != 1 or not apply_crossref(record, matches[0]):
        return False
    # A newly verified DOI permits a cheap batch lookup despite an earlier title-search miss.
    record['paper'].pop('abstract_attempted', None)
    return True


def enrich_alternatives(reader, records, progress=None):
    from .core import utcnow
    from .paper_dates import arxiv_match
    warnings = []
    for name, match in [('Crossref', crossref_abstract_match),
                        ('Semantic Scholar', semantic_scholar_match), ('arXiv', arxiv_match)]:
        pending = [r for r in records if not r['summary'] and
                   (name != 'Crossref' or not r['paper'].get('doi')) and
                   (name != 'Semantic Scholar' or doi_value(r['paper'].get('doi'))) and
                   due(r['paper'].get('abstract_checks', {}).get(name, {}).get('checked_at'), 7)]
        if not pending:
            continue
        tag = 'radar.abstracts_paused.' + name
        if not due(reader.get_tag((), tag, None), 1 / 24):
            warnings.append(f'{name} 摘要补查暂停一小时，其他渠道继续。')
            continue
        for index, record in enumerate(pending, 1):
            if progress:
                progress(f'{name} 补摘要 {index}/{len(pending)} 篇')
            checks = record['paper'].setdefault('abstract_checks', {})
            try:
                matched = match(record)
            except (requests.RequestException, ValueError, KeyError, TypeError, ElementTree.ParseError):
                # A failed endpoint never prevents trying the next independent source.
                checks[name] = {'attempted_at': utcnow().isoformat(), 'status': '接口不可用或响应无效，待重试'}
                reader.set_tag((), tag, utcnow().isoformat())
                warnings.append(f'{name} 摘要补查失败或限流，暂停一小时，已有结果保留。')
                break
            checks[name] = {'checked_at': utcnow().isoformat(),
                            'status': '已补齐' if record['summary'] else '已匹配但没有摘要' if matched else '没有精确匹配'}
            if record['summary']:
                record['paper']['abstract_status'] = '已补充公开摘要'
        if name == 'Crossref':
            identified = [r for r in pending if r['paper'].get('doi') and not r['summary']]
            warnings += enrich_openalex(reader, identified, progress)
    return warnings


def enrich_abstracts(reader, records, progress=None):
    warnings = enrich_openalex(reader, records, progress)
    warnings += enrich_alternatives(reader, records, progress)
    return warnings if any(not r['summary'] for r in records) else []
