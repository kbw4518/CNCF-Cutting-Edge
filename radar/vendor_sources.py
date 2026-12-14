"""Official company pages without RSS; preserve source dates and excerpts."""

from datetime import datetime, timezone
import hashlib
import re
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import requests

from .papers import page
from .topics import plain, safe_url

PARSERS = ('anthropic', 'anthropic-models', 'deepseek', 'aliyun-pai', 'qwen', 'model-repositories',
           'gemini-notes', 'mistral-notes', 'grok-notes', 'seed-models')


def published_day(value):
    value = value.strip()
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:T\S+)?', value):
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    else:
        result = datetime.strptime(value, '%B %d, %Y' if len(value.split(' ', 1)[0]) > 3 else '%b %d, %Y')
    return result if result.tzinfo else result.replace(tzinfo=timezone.utc)


def parse_page(soup, source):
    rows = []
    if source['parser'] == 'mistral-notes':
        for anchor in soup.select('main a[href^="/resources/release-note/"]:has(time[datetime])'):
            heading = anchor.select_one('h3')
            if heading:
                path = anchor['href']
                rows.append({'id': path, 'url': urljoin(source['url'], path),
                             'title': heading.get_text(' ', strip=True), 'summary': '',
                             'published': published_day(anchor.select_one('time')['datetime'])})
    elif source['parser'] == 'grok-notes':
        main = soup.select_one('main')
        last_update = re.search(r'Last updated:\s+([A-Za-z]+ \d{1,2}, (\d{4}))', main.get_text(' ', strip=True)) if main else None
        if last_update:
            updated = published_day(last_update[1])
            for heading in main.select('h3[id]'):
                month = heading.find_previous('h2')
                content = heading.parent.parent
                stamp = content.find_previous_sibling()
                if not month or not stamp:
                    continue
                label = month.get_text(' ', strip=True)
                date = stamp.get_text(' ', strip=True)
                if not re.fullmatch(re.escape(label.split()[0]) + r' \d{1,2}', date):
                    continue
                year = re.search(r'\b\d{4}\b', label)
                published = published_day(f'{date}, {year[0] if year else updated.year}')
                if published > updated:
                    continue
                rows.append({'id': heading['id'], 'url': source['url'] + '#' + heading['id'],
                             'title': heading.get_text(' ', strip=True), 'published': published,
                             'summary': ' '.join(n.get_text(' ', strip=True) for n in content.select('p, ul')), 'listed': True})
    elif source['parser'] == 'seed-models':
        for anchor in soup.select('#latest-updates a[href^="/zh/blog/"]:has(h3)'):
            path = anchor['href']
            rows.append({'id': path, 'url': urljoin(source['url'], path),
                         'title': anchor.select_one('h3').get_text(' ', strip=True)})
    elif source['parser'] == 'anthropic-models':
        # The official news page has both featured articles and expandable listing rows.
        for node in soup.select('main article, main [role="region"]:has([class$="_details-meta"])'):
            anchor = node.select_one('a[class$="_details-title"], a[href^="/news/"]:has(h2), a[href^="/news/"]:has(h3)')
            stamp = node.select_one('time, [class$="_details-meta"] > div:first-child')
            description = node.select_one('a[class$="_details-description"] p, a[href^="/news/"] p')
            if anchor and stamp and re.match(r'^/(?:news/|claude-)[\w-]+$', anchor['href']):
                rows.append({'id': anchor['href'], 'url': urljoin(source['url'], anchor['href']),
                    'title': plain(anchor.get_text(' ', strip=True)), 'summary': plain(description.get_text(' ', strip=True)) if description else '',
                    'published': published_day(stamp.get('datetime') or stamp.get_text(' ', strip=True))})
    elif source['parser'] == 'anthropic':
        for article in soup.select('main article'):
            anchor = article.select_one('h2 a[href], h3 a[href]')
            stamp = article.select_one('time')
            if anchor and stamp:
                link = safe_url(urljoin(source['url'], anchor['href']))
                if not link or urlsplit(link).hostname != urlsplit(source['url']).hostname:
                    continue
                rows.append({'id': link, 'url': link, 'title': plain(anchor.get_text(' ', strip=True)),
                    'published': published_day(stamp.get('datetime') or stamp.get_text(' ', strip=True)),
                    'summary': ''})
    elif source['parser'] == 'deepseek':
        for heading in soup.select('article h2[id^="date-"]'):
            date = heading['id'].removeprefix('date-')
            sections = []
            for sibling in heading.next_siblings:
                name = getattr(sibling, 'name', None)
                if name == 'h2':
                    break
                if name == 'h3':
                    sections.append((sibling, []))
                elif sections and name:
                    sections[-1][1].append(sibling)
            for index, (title, nodes) in enumerate(sections):
                anchor = title.get('id', heading['id'])
                key = date if index == 0 else f'{date}-{title.get("id", index)}'
                rows.append({'id': key, 'url': source['url'].rstrip('/') + '/#' + anchor,
                    'title': 'DeepSeek · ' + title.get_text(' ', strip=True).strip('\u200b '),
                    'published': published_day(date),
                    'summary': plain(' '.join(str(n) for n in nodes)), 'listed': True})
    elif source['parser'] == 'aliyun-pai':
        for table in soup.select('table'):
            table_rows = table.select('tr')
            if not table_rows:
                continue
            headers = [plain(str(c)) for c in table_rows[0].select('td, th')]
            if not all(h in headers for h in ('发布时间', '功能', '说明')):
                continue
            for tr in table_rows[1:]:
                cells = tr.select('td')
                if len(cells) != len(headers):
                    continue
                fields = dict(zip(headers, cells))
                stamp, title = plain(str(fields['发布时间'])), plain(str(fields['功能']))
                # Historical month-only rows cannot establish a recent release day.
                if re.fullmatch(r'\d{4}-\d{2}', stamp):
                    continue
                row_id = hashlib.sha256((stamp + '\n' + title).encode()).hexdigest()[:24]
                rows.append({'id': row_id, 'url': source['url'] + ('#' + tr['id'] if tr.get('id') else ''),
                    'title': title, 'summary': plain(str(fields['说明'])),
                    'published': published_day(stamp), 'listed': True})
    if not rows:
        raise ValueError('未识别到带发布日期的官方条目；可能是页面改版、空页或访问验证，未覆盖已有内容')
    return rows


def parse_gemini_notes(markdown, url):
    rows = []
    day_heading = r'^## ([A-Za-z]+ \d{1,2}, \d{4})\s+\{% id="([\w-]+)" %\}[ \t]*$'
    sections = re.split(day_heading, markdown, flags=re.M)
    for date, anchor, section in zip(sections[1::3], sections[2::3], sections[3::3]):
        for bullet in re.split(r'^[*-][ \t]+', section, flags=re.M)[1:]:
            match = re.match(r'\*\*(.+?)\*\*\s*:?\s*(.*)', ' '.join(bullet.split()))
            if not match:
                continue
            title = match[1].replace(chr(96), '').rstrip(':')
            summary = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', match[2]).replace(chr(96), '')
            key = hashlib.sha256(title.casefold().encode()).hexdigest()[:16]
            rows.append({'id': f'{anchor}-{key}', 'url': url + '#' + anchor, 'title': title,
                         'summary': summary, 'published': published_day(date), 'listed': True})
    if not rows:
        raise ValueError('Gemini API 日志未返回带日期的更新条目')
    return rows


def gemini_notes(url):
    response = requests.get(url, timeout=(8, 25),
                            headers={'Accept': 'text/markdown', 'User-Agent': 'CNCFResearchRadar/1.0'})
    response.raise_for_status()
    if not response.headers.get('Content-Type', '').lower().startswith('text/markdown') or len(response.content) > 3_000_000:
        raise ValueError('Gemini API 日志未返回有效的 Markdown')
    return parse_gemini_notes(response.content.decode('utf-8'), url)


def seed_details(reader, source, rows):
    from .model_news import MODEL

    result = []
    for row in {row['id']: row for row in rows if MODEL.search(row['title'])}.values():
        old = reader.get_entry((source['url'], row['id']), None)
        if old and old.published and old.summary:
            result.append({**row, 'title': old.title, 'published': old.published, 'summary': old.summary})
            continue
        main = page(row['url']).select_one('main')
        stamp = main.find('p', string=re.compile(r'^\d{4}-\d{2}-\d{2}$')) if main else None
        if not stamp or not (heading := main.select_one('h1')):
            raise ValueError('Seed 文章未提供有效标题或正文日期：' + row['url'])
        paragraphs = [p.get_text(' ', strip=True) for p in stamp.find_all_next('p', limit=8)]
        summary = ' '.join(p for p in paragraphs if len(p) >= 18)[:650]
        result.append({**row, 'title': heading.get_text(' ', strip=True), 'summary': summary,
                       'published': published_day(stamp.get_text(strip=True))})
    return result


def qwen_articles():
    from bs4 import BeautifulSoup
    with requests.Session() as session:
        response = session.get('https://qwen.ai/api/v2/article/retrieval',
            params={'type': 'qwen_ai', 'language': 'en-US'}, timeout=(8, 30),
            headers={'User-Agent': 'CNCFResearchRadar/1.0'})
    response.raise_for_status()
    if response.status_code != 200 or len(response.content) > 8_000_000:
        raise ValueError('Qwen 公开内容接口响应异常或过大')
    payload = response.json()
    data = payload.get('data') if isinstance(payload, dict) else None
    articles = data.get('articles') if isinstance(data, dict) else None
    if not isinstance(payload, dict) or payload.get('success') is not True or not isinstance(articles, list) or not articles:
        raise ValueError('Qwen 未返回有效的公开文章列表')
    rows = []
    for article in articles:
        if not isinstance(article, dict) or not isinstance(article.get('content'), str):
            raise ValueError('Qwen 返回的文章格式无效')
        soup = BeautifulSoup(article['content'], 'html.parser')
        stamp = soup.select_one('meta[property="article:published_time"]')
        description = soup.select_one('meta[name="description"]')
        if not stamp or not article.get('title') or not article.get('id'):
            raise ValueError('Qwen 文章缺少标题、标识或原始发布日期')
        rows.append({'id': article['id'], 'url': 'https://qwen.ai/blog?id=' + quote(article['id'], safe=''),
            'title': plain(article['title']), 'published': published_day(stamp['content']),
            'summary': plain(description.get('content', '')) if description else ''})
    return rows


def model_repositories(source):
    # The list endpoint reports repository creation, which can precede the release announcement.
    with requests.Session() as session:
        response = session.get(source['url'], timeout=(8, 20), headers={'User-Agent': 'CNCFResearchRadar/1.0'})
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list) or not payload:
        raise ValueError('官方模型目录未返回有效列表')
    org = parse_qs(urlsplit(source['url']).query)['author'][0]
    rows = []
    for model in payload:
        if not isinstance(model, dict):
            continue
        name = model.get('id', '')
        if not re.fullmatch(re.escape(org) + r'/[\w.-]+', name, re.I) or not model.get('createdAt'):
            continue
        title = name.split('/', 1)[1]
        if re.search(r'(?i)(?:^|[-_.])(?:fp8|bf16|fp16|int[48]|awq|gptq|nvfp4|gguf|embedding|reranker|guard|pe)(?:$|[-_.])', title):
            continue
        if model.get('pipeline_tag') not in ('text-generation', 'image-text-to-text', 'text-to-image', 'text-to-video'):
            continue
        rows.append({'id': name, 'url': 'https://huggingface.co/' + name, 'title': title,
                     'summary': '厂商官方模型仓库。日期为仓库创建日，具体能力与权重以模型卡为准。',
                     'published': published_day(model['createdAt'])})
    return rows


def collect_vendor(reader, source):
    if source['parser'] == 'qwen':
        rows = qwen_articles()
    elif source['parser'] == 'model-repositories':
        rows = model_repositories(source)
    elif source['parser'] == 'gemini-notes':
        rows = gemini_notes(source['url'])
    else:
        rows = parse_page(page(source['url']), source)
    if source['parser'] == 'seed-models':
        rows = seed_details(reader, source, rows)
    # Fetch descriptions once; the listing is still checked for new articles every day.
    if source['parser'] == 'anthropic':
        for row in rows:
            old = reader.get_entry((source['url'], row['id']), None)
            if old and old.summary:
                row['summary'] = old.summary
                continue
            soup = page(row['url'])
            description = soup.select_one('meta[name="description"], meta[property="og:description"]')
            row['summary'] = plain(description.get('content', '')) if description else ''
            if not row['summary']:
                raise ValueError('Anthropic 文章未提供有效摘要：' + row['url'])
    new = modified = 0
    for row in {row['id']: row for row in rows}.values():
        key = (source['url'], row['id'])
        old = reader.get_entry(key, None)
        if old and (old.title, old.summary, old.published, old.link) == (
                row['title'], row['summary'], row['published'], row['url']):
            continue
        first_seen = reader.get_tag(key, 'radar.first_seen', None) if old else None
        reader.add_entry({'feed_url': source['url'], 'id': row['id'], 'link': row['url'],
            'title': row['title'], 'summary': row['summary'], 'published': row['published']}, overwrite=bool(old))
        if old:
            reader.set_tag(key, 'radar.first_seen', first_seen or old.added.isoformat())
        if row.get('listed'):
            reader.set_tag(key, 'radar.list_entry', True)
        new += old is None
        modified += old is not None
    return new, modified
