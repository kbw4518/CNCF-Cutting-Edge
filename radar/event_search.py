"""Public search is discovery evidence, never a confirmed event calendar."""
import json
import re
import time
from urllib.parse import urlencode

from .topics import canonical_url, safe_url


def search_results(soup):
    cards = soup.select('article.result-card')
    if not cards:
        text = soup.get_text(' ', strip=True)
        if re.search(r'验证码|环境异常|访问异常|访问过于频繁|请求过于频繁|安全验证', text):
            raise ValueError('腾讯搜索要求验证或限制访问，已停止请求；请手动查看渠道')
        if re.search(r'没有找到|未找到相关|暂无相关', text):
            return []
        raise ValueError('搜索页没有可识别结果，未将空壳或登录页当作零条结果')
    rows = {}
    for card in cards:
        title = card.select_one('a[class*="text-yb-h2"][href]')
        source = None
        for anchor in card.select('a[data-log][href]'):
            try:
                kind = json.loads(anchor['data-log']).get('linkid')
            except (ValueError, AttributeError):
                continue
            if kind == 'title':
                title = anchor
            elif kind == 'source':
                source = anchor
        if title is None or not title.get_text(strip=True) or not safe_url(title['href']):
            continue
        url = canonical_url(title['href'])
        rows.setdefault(url, {'title': title.get_text(' ', strip=True)[:240], 'url': url,
                             'source': source.get_text(' ', strip=True)[:180] if source else '',
                             'excerpt': card.get_text(' ', strip=True)[:1800]})
    if not rows:
        raise ValueError('搜索结果结构变化，未提取到有效标题与公开链接')
    return list(rows.values())


def collect_search(collector, source, now, previous):
    from .events import TOPICS
    queries = [f'北京 {now.year}年{now.month}月 Agent 线下活动 开发者 沙龙 公众号',
               f'北京 开源 Meetup {now.year}年{now.month}月']
    if (previous.get('checked', '')[:10] == now.date().isoformat() and
            (previous.get('status') == 'error' or previous.get('queries') == queries)):
        return previous
    rows = []
    for index, query in enumerate(queries):
        if index:
            time.sleep(5)
        url = source['url'] + '?' + urlencode({'query': query, 'tab': 'weixin_article'})
        soup = collector.fetch(url, source)
        rows.extend(dict(row, query=query, search_url=url) for row in search_results(soup))
    unique = {}
    for row in rows:
        unique.setdefault(row['url'], row)
    leads = []
    rejected = {}
    for row in unique.values():
        text = row['title'] + '\n' + row['excerpt']
        title_date = re.search(r'(?<!\d)(1[0-2]|0?[1-9])(?:月|/)([0-3]?\d)', row['title'])
        if re.search(r'回顾|圆满|收官|成功举办|落幕|招聘|征稿', row['title']):
            reason = '回顾或非活动招募'
        elif re.search(r'\d+\s*(?:月|年)前', row['source']):
            reason = '搜索标注为较早文章'
        elif title_date and (int(title_date[1]), int(title_date[2])) < (now.month, now.day):
            reason = '标题中的活动或报名日期已过'
        elif not any(re.search(pattern, text, re.I) for pattern in TOPICS.values()):
            reason = '节选未发现目标技术方向'
        elif not re.search(r'沙龙|活动(?:预告|报名|招募)|(?:预告|报名|招募).{0,4}活动|meetup|工坊|大会|见面会|交流会|论坛|工作会议', row['title'], re.I):
            reason = '标题未明确为活动'
        else:
            reason = ''
        if reason:
            rejected[reason] = rejected.get(reason, 0) + 1
        else:
            leads.append(dict(row, checked=now.isoformat(),
                              beijing_mentioned=bool(re.search(r'北京|beijing', text, re.I))))
    # shortcut: search excerpts cannot establish event dates or fees; promote only after a human verifies the original.
    return {'checked': now.isoformat(), 'succeeded': now.isoformat(), 'status': 'ok',
            'query_month': now.strftime('%Y-%m'), 'queries': queries, 'listed': len(rows), 'parsed': len(unique), 'accepted': 0,
            'rejected': rejected, 'errors': [], 'note': source['coverage'], 'events': [],
            'leads': leads, 'search_results': rows}
