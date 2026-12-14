"""Public Beijing event discovery. No sign-in, registration or model calls."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta
import json
import re
import threading
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import requests

from .topics import canonical_url, plain, safe_url, title_key

ZONE = ZoneInfo('Asia/Shanghai')
TOPICS = {
    'CNCF / 云原生': r'cncf|cloud.native|kubernetes|\bk8s\b|\bkcd\b|云原生|容器|\bvllm\b',
    '开源': r'open.source|开源|开放原子',
    'Agent': r'(?<![a-z0-9])agents?(?![a-z0-9])|agentic|multi.agent|智能体',
    'AI': r'(?<![a-z0-9])ai(?![a-z0-9])|aigc|人工智能|大模型|机器学习|深度学习|推理|算力|智能组织|devfest',
}
RESTRICTED = r'需审核|需要.*审核|报名.{0,20}审核|资质审核|审核通过|审核制|通过审核|邀请制|定向邀请|闭门|仅限|拒绝报名|会员|资格|入围|学生认证|学生身份认证'
COMPANIES = {
    'tencent': ('腾讯', r'腾讯|tencent|workbuddy'),
    'alibaba': ('阿里 / 魔搭', r'阿里|魔搭|modelscope|\bqwen\b'),
    'baidu': ('百度 / 飞桨', r'百度|baidu|飞桨|paddlepaddle'),
    'huawei': ('华为', r'华为|huawei|昇腾|ascend'),
    'bytedance': ('字节 / 火山引擎', r'字节|火山引擎|volcengine|扣子|coze|掘金'),
    'aws': ('亚马逊 AWS', r'亚马逊|amazon|\baws\b'),
    'microsoft': ('微软', r'微软|microsoft|azure'),
    'google': ('Google', r'google|谷歌|\bgdg\b|devfest'),
    'nvidia': ('NVIDIA', r'nvidia|英伟达'),
    'jd': ('京东', r'京东|jdcloud'),
    'meituan': ('美团', r'美团|meituan'),
    'kuaishou': ('快手', r'快手|kuaishou'),
}
EVENT_KINDS = {'meetup': '沙龙 / Meetup', 'workshop': '实战工坊 / 训练营',
               'hackathon': '黑客松 / 比赛', 'conference': '大会 / 峰会', 'other': '其他交流'}
CLOSED_STATES = ('报名已满', '报名已截止', '报名尚未开放', '当前不可报名')


def event_facets(event, company=''):
    text = event['title'] + '\n' + event.get('description', '')
    kind = event.get('event_kind', '')
    if kind not in EVENT_KINDS:
        for part in (event['title'], event.get('description', '')):
            kind = next((key for key, pattern in (
                ('hackathon', r'hackathon|黑客松|比赛|大赛'), ('conference', r'峰会|大会|summit|conference|devfest|年会'),
                ('workshop', r'workshop|工坊|实战营|训练营|精英班|小班课'),
                ('meetup', r'meet.?up|沙龙|夜话|小聚|交流会|分享会|fireside\s*chat')) if re.search(pattern, part, re.I)), '')
            if kind:
                break
        kind = kind or 'other'
    related = text + '\n' + event.get('organizer', '')
    companies = [key for key, (_, pattern) in COMPANIES.items() if key == company or re.search(pattern, related, re.I)]
    student = bool(re.search(r'欢迎.{0,130}(?:学生|在校|在读)|面向.{0,80}学生|(?:学生|研究生).{0,20}(?:可报名|均可|欢迎)|welcome.{0,60}students|students.{0,40}welcome', plain(text), re.I))
    if re.search(r'仅限.{0,30}(?:博士|企业|会员)', plain(text)):
        student = False
    return {'event_kind': kind, 'kind_label': EVENT_KINDS[kind], 'companies': companies,
            'company_labels': [COMPANIES[key][0] for key in companies], 'student_friendly': student}


def stamp(value, end=False):
    if not isinstance(value, str) or not value:
        return None
    dotnet = re.fullmatch(r'/Date\((\d+)(?:[+-]\d+)?\)/', value)
    if dotnet:
        return datetime.fromtimestamp(int(dotnet[1]) / 1000, ZONE)
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        return None
    result = result.replace(tzinfo=ZONE) if result.tzinfo is None else result.astimezone(ZONE)
    return result + timedelta(days=1) - timedelta(microseconds=1) if end and len(value) == 10 else result


def json_nodes(value):
    if isinstance(value, list):
        for item in value:
            yield from json_nodes(item)
    elif isinstance(value, dict):
        yield value
        for key in ('@graph', 'itemListElement', 'item'):
            if key in value:
                yield from json_nodes(value[key])


def schemas(soup):
    for node in soup.select('script[type="application/ld+json"]'):
        try:
            yield from json_nodes(json.loads(node.get_text()))
        except (ValueError, TypeError):
            continue


def variable(soup, name):
    # Decode JSON literals only; never execute remote JavaScript or retain account variables.
    for node in soup.select('script'):
        match = re.search(r'\bvar\s+' + re.escape(name) + r'\s*=\s*', node.get_text())
        if match:
            try:
                return json.JSONDecoder().raw_decode(node.get_text()[match.end():])[0]
            except ValueError:
                pass
    return None


def tencent_data(soup):
    for script in soup.select('script:not([src])'):
        match = re.search(r'window\.\$render\s*\(\s*', script.get_text())
        if match:
            return json.JSONDecoder().raw_decode(script.get_text()[match.end():])[0]
    raise ValueError('腾讯公开活动数据结构变化，未读取账户字段')


def tencent_event(soup, url):
    detail = tencent_data(soup)['detail']
    basic = detail['basicInfo']
    intro = basic.get('intro', '')
    venue = ' · '.join(str(basic.get(k) or '') for k in ('cityName', 'address', 'place', 'customPlace') if basic.get(k))
    organizer = ' / '.join(p['name'] for group in detail.get('partnerGroups', [])
                           if group.get('name') == '主办方' for p in group.get('partners', []) if p.get('name'))
    state = next((text.strip() for text in soup.stripped_strings if text.strip() in ('报名已满', '报名截止', '报名尚未开放', '报名现场参会')), '')
    return {'title': basic['title'], 'start': datetime.fromtimestamp(basic['beginTime'], ZONE).isoformat(),
            'end': datetime.fromtimestamp(basic['endTime'], ZONE).isoformat(), 'venue': venue,
            'mode': 'offline' if detail['type'] == 1 else 'online', 'url': url, 'registration_url': url,
            'description': intro, 'text': intro + '\n' + venue, 'organizer': organizer,
            'event_kind': 'workshop' if re.search(r'精英班|训练营|工坊', basic['title']) else 'meetup',
            'registration_state': {'报名截止': '报名已截止'}.get(state, state),
            'tickets': [], 'fee_text': '', 'deadline': ''}


def segmentfault_event(soup, url, start):
    title = soup.select_one('h1')
    content = soup.select_one('article.article-content, article.fmt')
    if title is None or content is None:
        raise ValueError('思否详情结构变化，保留人工核验入口')
    header = soup.get_text(' ', strip=True).split('活动介绍')[0]
    dates = re.findall(r'(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*周.\s*(\d{2}:\d{2})', header)
    end = start[:10]
    if len(dates) >= 2:
        month, day, time = dates[1]
        year = int(start[:4]) + (int(month) < int(start[5:7]))
        end = f'{year}-{int(month):02}-{int(day):02}T{time}:00+08:00'
    text = content.get_text('\n', strip=True)
    return {'title': title.get_text(' ', strip=True), 'start': start, 'end': end,
            'venue': '北京（具体场地请查看活动原文）', 'mode': 'offline', 'url': url,
            'registration_url': url, 'description': text, 'text': text, 'tickets': [], 'fee_text': ''}


def reactor_event(item):
    venue = ' · '.join(str(item.get(k) or '') for k in ('locationDisplayCity', 'locationDisplayAddress', 'location'))
    if not re.search(r'北京|beijing', venue, re.I):
        return None
    text = plain(item.get('description') or '')
    if item.get('prerequisites'):
        text += '\n参与要求：' + plain(item['prerequisites'])
    offline = item.get('hasInPersonSession') is True or 'In person' in item.get('formats', [])
    url = 'https://developer.microsoft.com/reactor/events/' + str(item['id'])
    return {'title': item['title'], 'start': item['startDateTimeUtc'], 'end': item['endDateTimeUtc'],
            'venue': venue, 'mode': 'mixed' if offline and item.get('hasLivestreamSession') else 'offline' if offline else 'online',
            'url': url, 'registration_url': safe_url(item.get('primaryRegistrationUrl') or url),
            'description': text, 'text': text, 'organizer': 'Microsoft Reactor', 'tickets': [], 'fee_text': '',
            'registration_state': '当前不可报名' if item.get('isRegistrable') is False else ''}


def requirements(text):
    parts = [p.strip(' -*#\t') for p in re.split(r'[\n。；]|(?<=[！!])\s+', re.sub(r'\*\*', '', text)) if p.strip(' -*#\t')]
    for index, part in enumerate(parts[:-1]):
        if re.fullmatch(r'(?:面向人群|招募对象|参与要求|报名要求)[：:]?', part):
            parts[index] = part.rstrip('：:') + '：' + parts[index + 1]
    pattern = RESTRICTED + r'|限额|名额|面向|招募对象|参与要求|报名要求|需[要在携]|自带|携带|团队人数|学生|在读'
    return list(dict.fromkeys(p.strip(' -*#\t')[:450] for p in parts
                             if 4 < len(p.strip()) < 700 and re.search(pattern, p)))[:12]


def ticket_fields(rows):
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        price = row.get('Price', row.get('price'))
        if price is not None and (isinstance(price, bool) or not re.fullmatch(r'\d+(?:\.\d+)?', str(price))):
            price = None
        name = plain(str(row.get('Title', row.get('name', '门票'))))[:300]
        membership = bool(re.search(r'会员年费|年度会员|年卡|购买会员', name) and '报名' not in name)
        result.append({'name': name, 'kind': 'membership' if membership else 'admission',
                       'price': str(price) if price is not None else '',
                       'currency': str(row.get('Currency', row.get('priceCurrency')) or 'CNY'),
                       'conditions': plain(str(row.get('Description', row.get('description', ''))))[:900],
                       'availability': str(row.get('availability') or '')[:150]})
    return result


def fee_info(tickets, explicit=''):
    priced = [t for t in tickets if t['price'] != '' and t.get('kind') != 'membership']
    prices = [float(t['price']) for t in priced]
    if prices:
        low, high = min(prices), max(prices)
        currency = priced[0]['currency']
        prefix = '￥' if currency in ('CNY', 'RMB') else currency + ' '
        text = f'{prefix}{low:g}' if low == high else f'{prefix}{low:g}—{high:g}'
        kind = 'mixed' if low == 0 < high else 'paid' if high > 0 else 'free'
        return kind, text + ('（含条件票，查看票种）' if kind == 'mixed' else '（查看票种条件）')
    match = re.search(r'[￥¥]\s*\d+(?:\.\d+)?(?:\s*[-—~至]\s*[￥¥]?\s*\d+(?:\.\d+)?)?', explicit)
    if match:
        nums = [float(n) for n in re.findall(r'\d+(?:\.\d+)?', match[0])]
        return ('mixed' if min(nums) == 0 < max(nums) else 'paid' if max(nums) else 'free'), match[0] + '（来源标价）'
    if re.search(r'(?<!不)(?:免费入场|免费参与|免费报名|免费票|免费)', explicit):
        return 'free', '免费（来源标注，资格另见门槛）'
    return 'unknown', '费用未公布 / 未取得'


def event_from_schema(node, soup, url):
    main = soup.select_one('main') or soup
    text = main.get_text('\n', strip=True)
    location = node.get('location', {})
    if isinstance(location, list):
        location = next((x for x in location if isinstance(x, dict) and x.get('@type') == 'Place'), {})
    if not isinstance(location, dict):
        location = {'name': str(location)}
    address = location.get('address', '')
    if isinstance(address, dict):
        address = ' · '.join(str(address.get(k) or '') for k in ('addressLocality', 'streetAddress', 'name') if address.get(k))
    name, address = str(location.get('name', '')), str(address)
    place = address if name in address else name if address in name else ' · '.join((name, address))
    offers = node.get('offers', [])
    offers = [offers] if isinstance(offers, dict) else offers
    tickets = ticket_fields(offers)
    registration = next((o.get('url', '') for o in offers if isinstance(o, dict) and safe_url(o.get('url', ''))), '')
    return {'title': plain(node.get('name', '')), 'start': node.get('startDate', ''), 'end': node.get('endDate', ''),
            'venue': place, 'mode': node.get('eventAttendanceMode', ''), 'url': url,
            'description': plain(node.get('description', '')), 'text': text,
            'organizer': plain(str(node.get('organizer', {}).get('name', ''))) if isinstance(node.get('organizer'), dict) else '',
            'tickets': tickets, 'registration_url': registration, 'status': node.get('eventStatus', ''),
            'fee_text': text[:300], 'deadline': ''}


def huodongjia_event(soup, url):
    node = soup.select_one('#__NEXT_DATA__')
    data = json.loads(node.get_text())['props']['pageProps']['initialData'] if node else {}
    if not isinstance(data, dict) or not data.get('event_name'):
        raise ValueError('活动家详情未返回公开活动数据')
    text = BeautifulSoup(data.get('description') or '', 'html.parser').get_text('\n', strip=True)
    return {'title': plain(data['event_name']), 'url': url,
            'start': data.get('begin_time', ''), 'end': data.get('end_time', ''),
            'venue': ' · '.join(str(data[k]) for k in ('province_name', 'city_name', 'venue_name') if data.get(k)),
            'mode': '', 'text': text, 'description': text,
            'organizer': plain((data.get('organizer') or {}).get('name', '')),
            'tickets': ticket_fields(data.get('tickets')), 'registration_url': url,
            'fee_text': '', 'deadline': '', 'status': ''}


def bagevent_event(soup, url):
    def value(selector):
        node = soup.select_one(selector)
        return node.get_text(' ', strip=True) if node else ''
    date_text = value('[name="event_time"]')
    dates = re.findall(r'20\d{2}-\d{2}-\d{2}', date_text)
    times = re.findall(r'(?<!\d)\d{2}:\d{2}(?!\d)', date_text)
    title = value('.information .name')
    if not title or not dates:
        raise ValueError('百格详情缺少可核对的活动名称或活动时间')
    start, end = dates[0], dates[-1]
    if times:
        start += 'T' + times[0] + ':00+08:00'
        end += 'T' + times[-1] + ':00+08:00'
    text = value('[name="event_content"]') or value('.event_content')
    return {'title': title, 'url': url, 'start': start, 'end': end,
            'venue': value('[name="event_location"]').removeprefix('地址').strip(),
            'mode': '', 'text': text, 'description': text,
            'organizer': value('[name="org_text"] a'), 'tickets': [], 'registration_url': url,
            'fee_text': value('.information .price'), 'deadline': '', 'status': ''}


def hdx_event(soup, url):
    data = variable(soup, 'ativityJson')
    if not isinstance(data, dict) or not data.get('Title'):
        raise ValueError('未识别活动行公开活动字段；未读取账号或报名资料')
    content = soup.select_one('script[type="text/template"], script[type="text/html"]')
    text = BeautifulSoup(content.get_text(), 'html.parser').get_text('\n', strip=True) if content else ''
    # Public description is an HTML template on this platform, separate from account scripts.
    if not text:
        for tag in soup.select('script'):
            if tag.get_text().lstrip().startswith('<!-- iframe'):
                text = BeautifulSoup(tag.get_text(), 'html.parser').get_text('\n', strip=True)
                break
    organizer = data.get('Organizers') or []
    keywords = soup.select_one('meta[name="keywords"]')
    keywords = keywords.get('content', '') if keywords else ''
    mode = 'offline' if '线下活动' in keywords else 'online' if '线上活动' in keywords else ''
    return {'title': plain(data['Title']), 'start': data.get('Start', ''), 'end': data.get('End', ''),
            'venue': ' '.join(str(data.get(k) or '') for k in ('City', 'Address', 'AddrRemark')),
            'mode': mode, 'url': url, 'text': text,
            'description': text[:1000], 'organizer': ' / '.join(plain(x.get('Name', '')) for x in organizer if isinstance(x, dict)),
            'tickets': ticket_fields(variable(soup, 'eventTicketsJson')), 'registration_url': url,
            'fee_text': '', 'deadline': '', 'status': ''}


def normalize(row, source, now):
    start, end = stamp(row.get('start')), stamp(row.get('end') or row.get('start'), end=True)
    if not row.get('title') or start is None or end is None or end < start:
        return None, '缺少可靠标题或日期'
    venue = plain(row.get('venue', ''))
    if not re.search(r'北京|beijing', venue, re.I):
        return None, '地点未确认是北京'
    mode = row.get('mode', '')
    if 'OnlineEventAttendanceMode' in mode or mode == 'online':
        return None, '纯线上活动'
    if not venue.strip() or (not mode and re.search(r'腾讯会议|线上直播|在线会议', venue)):
        return None, '线下地点未确认'
    text = row.get('text', '')
    searchable = row['title'] + '\n' + row.get('description', '')
    topics = [name for name, pattern in TOPICS.items() if re.search(pattern, searchable, re.I)]
    if not topics:
        return None, '与 CNCF、开源、Agent、AI 无明确关联'
    if start.year < now.year or (end and end < now - timedelta(days=120)):
        return None, '历史活动超出保留窗口'
    tickets = row.get('tickets', [])
    fee, fee_label = fee_info(tickets, row.get('fee_text', ''))
    rules = requirements(text)
    for ticket in tickets:
        if ticket['conditions'] and ticket['conditions'] not in rules:
            rules.append(ticket['conditions'])
    restricted = bool(re.search(RESTRICTED, '\n'.join(rules) + '\n' + '\n'.join(t['name'] for t in tickets)))
    deadline = stamp(row.get('deadline'))
    status = '已取消' if 'Cancelled' in row.get('status', '') else '已结束' if end < now else '报名已截止' if deadline and deadline < now else '报名尚未开放' if re.search(r'报名(?:通道)?即将开放|报名尚未开放', text) else '需审核 / 核对资格' if restricted else '查看报名页'
    if status not in ('已取消', '已结束', '报名已截止') and row.get('registration_state') in CLOSED_STATES:
        status = row['registration_state']
    registration = safe_url(row.get('registration_url', ''))
    notes = []
    if 'Mixed' in mode or mode in ('mixed', 'hybrid'):
        notes.append('日期为整体活动周期，北京线下场次和入场资格请核对原文。')
    if any(re.search(r'线上|online', t['name'] + t['conditions'], re.I) for t in tickets):
        notes.append('包含线上票种，参加北京现场需核对线下票的费用与资格。')
    for match in re.finditer(r'(?:活动时间|活动日期|举办时间|举办日期|(?m:^时间)|(?m:^日期))[\s：:]*(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})', row.get('description', '') or text):
        if tuple(map(int, match.groups())) != (start.year, start.month, start.day):
            notes.append('正文活动日期与页面日期字段不一致，请向主办方确认。')
            break
    if source.get('authority', 50) < 50:
        notes.append('社区共建活动线索，日期与报名安排需核对主办方。')
    return {'title': row['title'], 'url': safe_url(row['url']), 'start': row['start'], 'end': row.get('end') or row['start'],
            'venue': venue, 'organizer': row.get('organizer', ''), 'topics': topics,
            'mode': '线上 + 北京线下' if 'Mixed' in mode or mode in ('mixed', 'hybrid') else '北京线下',
            'description': row.get('description', '')[:1800], 'tickets': tickets,
            'fee': fee, 'fee_label': fee_label, 'requirements': list(dict.fromkeys(rules))[:18],
            'restricted': restricted, 'registration_status': status, 'registration_url': registration,
            'deadline': row.get('deadline', ''), 'source_id': source['id'], 'source_name': source['name'],
            'event_kind': row.get('event_kind') if row.get('event_kind') in EVENT_KINDS else '',
            'capacity': row.get('capacity') if type(row.get('capacity')) is int and row['capacity'] > 0 else None,
            'authority': source.get('authority', 50), 'checked': now.isoformat(), 'stale': False, 'notes': notes}, ''


class EventCollector:
    def __init__(self, radar):
        self.radar = radar
        self.path = radar.data_dir / 'events.json'
        self.config = json.loads((radar.config_path.parent / 'event-sources.json').read_text(encoding='utf-8'))
        self.running = threading.Event()
        self._start_lock = threading.Lock()
        self.progress = ''
        for s in self.config['sources']:
            if not re.fullmatch(r'[a-z0-9-]+', s['id']) or not safe_url(s['url']):
                raise ValueError('活动来源配置无效')
            if s['parser'] not in ('bevy', 'waytoagi', 'jsonld', 'hdx', 'monitor', 'tencent', 'reactor', 'segmentfault', 'huodongjia', 'bagevent', 'qq_search'):
                raise ValueError('活动解析器无效')

    def load(self):
        return json.loads(self.path.read_text(encoding='utf-8')) if self.path.exists() else {'sources': {}, 'finished': '', 'status': 'new'}

    def status(self):
        from .core import collection_lock
        running = self.running.is_set()
        lock = self.radar.data_dir / 'events.lock'
        if not running and lock.exists():
            with collection_lock(lock) as acquired:
                running = not acquired
        return {'running': running, 'progress': self.progress,
                'revision': str(self.path.stat().st_mtime_ns) if self.path.exists() else ''}

    def fetch(self, url, source, as_json=False):
        allowed = set(source.get('hosts', [])) | {urlsplit(source['url']).hostname}
        for direct in (False, True):
            try:
                with requests.Session() as session:
                    session.trust_env = not direct
                    for _ in range(5):
                        if not safe_url(url) or urlsplit(url).hostname not in allowed:
                            raise ValueError('活动链接超出已核验渠道，保留原文人工查看')
                        response = session.get(url, timeout=(5, 18), allow_redirects=False, stream=True,
                                               headers={'User-Agent': 'ResearchRadar/1.0 (public events)'})
                        if response.is_redirect:
                            url = urljoin(url, response.headers['Location'])
                            response.close()
                            if urlsplit(url).hostname == 'verify.huodongxing.com':
                                raise ValueError('活动行要求人机验证，本轮停止读取此页；保留上次资料，可手动查看原页')
                            continue
                        response.raise_for_status()
                        chunks, size = [], 0
                        for chunk in response.iter_content(65536):
                            size += len(chunk)
                            if size > 5_000_000:
                                raise ValueError('活动页面超过 5 MB，未覆盖旧数据')
                            chunks.append(chunk)
                        body = b''.join(chunks).decode('utf-8', errors='replace')
                        return json.loads(body) if as_json else BeautifulSoup(body, 'html.parser')
                    raise ValueError('活动页面重定向过多')
            except requests.RequestException as error:
                if isinstance(error, requests.HTTPError) and error.response is not None and error.response.status_code in (401, 403, 429):
                    raise
                if direct:
                    raise
        raise ValueError('活动页面无法读取')

    def detail(self, url, source):
        soup = self.fetch(url, source)
        if urlsplit(url).hostname == 'www.huodongxing.com':
            row = hdx_event(soup, url)
        elif source['parser'] == 'huodongjia':
            row = huodongjia_event(soup, url)
        elif source['parser'] == 'bagevent':
            row = bagevent_event(soup, url)
        elif source['parser'] == 'tencent':
            row = tencent_event(soup, url)
        else:
            node = next((n for n in schemas(soup) if n.get('@type') == 'Event' or isinstance(n.get('@type'), list) and 'Event' in n['@type']), None)
            if node is None:
                raise ValueError('详情页没有可解析的 Event 元数据，需人工查看')
            row = event_from_schema(node, soup, url)
            next_data = soup.select_one('#__NEXT_DATA__')
            if next_data:
                data = json.loads(next_data.get_text()).get('props', {}).get('pageProps', {}).get('eventData', {})
                if urlsplit(url).hostname == 'www.meetup.com':
                    data = json.loads(next_data.get_text()).get('props', {}).get('pageProps', {}).get('event', {})
                    row['registration_url'] = url
                if data:
                    row['text'] = BeautifulSoup(data.get('description', ''), 'html.parser').get_text('\n', strip=True)
                    row['description'] = plain(data.get('description', ''))
            registration = row['registration_url']
            if urlsplit(registration).hostname == 'www.huodongxing.com':
                try:
                    extra = hdx_event(self.fetch(registration, source), registration)
                    row['tickets'] = extra['tickets']
                    row['text'] += '\n' + extra['text']
                except (requests.RequestException, ValueError):
                    row['text'] += '\n报名页未取得，费用与门槛待核对。'
        return row

    def source_rows(self, source):
        parser = source['parser']
        soup = self.fetch(source['url'], source, as_json=parser in ('waytoagi', 'reactor'))
        list_dates = {}
        if parser == 'reactor':
            if not isinstance(soup, dict) or not isinstance(soup.get('items'), list) or type(soup.get('totalPages')) is not int:
                raise ValueError('Reactor 公开列表格式变化')
            pages = soup['totalPages']
            if not 1 <= pages <= 30:
                raise ValueError('Reactor 分页超出已验证范围，未覆盖旧数据')
            items = list(soup['items'])
            def read_page(page):
                data = self.fetch(source['url'] + '?page=' + str(page), source, as_json=True)
                if data.get('currentPage') != page or data.get('totalPages') != pages or not isinstance(data.get('items'), list):
                    raise ValueError('Reactor 分页在采集时变化，请稍后重试')
                return data['items']
            with ThreadPoolExecutor(max_workers=3) as pool:
                for page_items in pool.map(read_page, range(2, pages + 1)):
                    items.extend(page_items)
            # The official API repeats the boundary event across adjacent pages.
            items = list({str(x['id']): x for x in items}.values())
            if len(items) != soup.get('totalItems'):
                raise ValueError('Reactor 分页不完整，未覆盖旧数据')
            rows = [row for item in items if (row := reactor_event(item)) is not None]
            return rows, len(rows), [], f'已遍历公开目录 {pages} 页、{len(items)} 条，匹配北京 {len(rows)} 条；纯线上活动另行排除。'
        if parser == 'tencent':
            data = tencent_data(soup).get('activityData', {})
            if not isinstance(data.get('list'), list):
                raise ValueError('腾讯活动目录结构变化')
            items = [x for x in data['list'] if x.get('type') == 1 and re.search(r'北京|beijing', x.get('basicInfo', {}).get('cityName', ''), re.I)]
            urls = ['https://cloud.tencent.com/developer/salon/salon-' + str(x['id']) for x in items]
        elif parser in ('huodongjia', 'bagevent'):
            pattern = r'^/event-\d+\.html$' if parser == 'huodongjia' else r'^/event/\d+(?:\?|$)'
            urls = [urljoin(source['url'], a['href'].split('?')[0]) for a in soup.select('a[href]')
                    if re.search(pattern, urlsplit(a['href']).path) and re.search(r'北京|beijing', a.get_text(), re.I)]
            if not soup.select('a[href*="event-"]' if parser == 'huodongjia' else 'a[href*="/event/"]'):
                raise ValueError('活动平台目录结构变化，不能视为空目录')
        elif parser == 'segmentfault':
            urls = []
            if not soup.select('.card a[href^="/e/"]'):
                raise ValueError('思否目录未返回可识别活动，需人工核验')
            for card in soup.select('.card'):
                text = card.get_text(' ', strip=True)
                anchor = card.select_one('a[href^="/e/"]')
                date = re.search(r'(20\d{2}-\d{2}-\d{2})\s*周.\s*(\d{2}:\d{2})', text)
                if anchor and date and '北京' in text and '线下活动' in text:
                    url = urljoin(source['url'], anchor['href'])
                    urls.append(url)
                    list_dates[url] = date[1] + 'T' + date[2] + ':00+08:00'
        elif parser == 'waytoagi':
            if not isinstance(soup, dict) or soup.get('ok') is not True or not isinstance(soup.get('items'), list):
                raise ValueError('公开活动列表格式变化')
            items = [x for x in soup['items'] if re.search(r'北京|beijing', str(x.get('city', '')), re.I)]
            urls = ['https://events.waytoagi.com/events/' + x['id'] for x in items]
        elif parser == 'bevy':
            node = soup.select_one('#__NEXT_DATA__')
            if node is None:
                raise ValueError('社区目录未返回预渲染数据')
            data = json.loads(node.get_text())['props']['pageProps']['prerenderData']
            if 'upcomingEvents' not in data:
                raise ValueError('社区活动目录结构变化')
            urls = [x['url'] for key in ('upcomingEvents', 'pastEvents') for x in data.get(key, {}).get('results', [])]
        elif parser == 'hdx':
            urls = []
            for anchor in soup.select('a.item-title[href*="/event/"]'):
                card = anchor.find_parent(class_=re.compile(r'search-tab-content-item-(?:mesh|list)'))
                if card and '北京' in card.get_text():
                    urls.append(urljoin(source['url'], anchor['href'].split('?')[0]))
        elif parser == 'monitor':
            nodes = [n for n in schemas(soup) if n.get('@type') == 'Event']
            if not nodes and not re.search(r'Help organize|upcoming events', soup.get_text(), re.I):
                raise ValueError('未确认空目录状态，需人工查看')
            return [event_from_schema(n, soup, source['url']) for n in nodes], len(nodes), [], '页面可读；未发布可识别活动，不代表没有其他渠道公告。'
        else:
            pattern = source['detail_pattern']
            urls = [urljoin(source['url'], a['href']) for a in soup.select('a[href]') if re.search(pattern, a['href'])]
            urls = [u.split('?')[0] for u in urls]
        urls = list(dict.fromkeys(urls))
        if not urls and parser not in ('bevy', 'waytoagi', 'tencent', 'segmentfault', 'huodongjia', 'bagevent'):
            raise ValueError('未发现可解析的活动链接，不能视为已覆盖')
        errors = []
        rows = []
        def read(url):
            try:
                row = segmentfault_event(self.fetch(url, source), url, list_dates[url]) if parser == 'segmentfault' else self.detail(url, source)
                if parser == 'waytoagi':
                    event_id = re.search(r'e_[a-zA-Z0-9]+', url).group()
                    payload = self.fetch('https://events.waytoagi.com/api/events/' + event_id, source, as_json=True)
                    event = payload.get('event', {})
                    if payload.get('ok') is not True or not event.get('title'):
                        raise ValueError('公开活动详情接口格式变化')
                    row.update(text=event.get('description', ''), description=plain(event.get('description', '')),
                               deadline=event.get('deadline', ''), registration_url=safe_url(event.get('externalRegUrl', '')),
                               mode=event.get('eventMode', row['mode']), event_kind=event.get('eventKind', ''), capacity=event.get('capacity'))
                    if event.get('requireApproval'):
                        row['text'] += '\n报名需要主办方审核。'
                    if event.get('requireStudentVerification'):
                        row['text'] += '\n需要学生身份认证。'
                if parser == 'hdx' and not re.search(r'北京|beijing', row['venue'], re.I):
                    row['venue'] = '北京 · ' + row['venue']
                return row, None
            except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                return None, {'url': url, 'error': type(error).__name__ + ': ' + str(error)[:350]}
        with ThreadPoolExecutor(max_workers=3) as pool:
            for row, error in pool.map(read, urls[:80]):
                if error:
                    errors.append(error)
                elif row:
                    rows.append(row)
        note = source.get('coverage', '')
        if len(urls) > 80:
            note += f' 本轮仅检查前 80/{len(urls)} 条，覆盖不完整。'
        return rows, len(urls), errors, note

    def collect(self, inside_collection=False):
        from .core import atomic_text, collection_lock, utcnow
        gate = nullcontext(True) if inside_collection else collection_lock(self.radar.data_dir / 'collect.lock')
        with gate as acquired:
            if not acquired:
                return {'status': 'busy', 'message': '已有采集任务'}
            with collection_lock(self.radar.data_dir / 'events.lock') as acquired:
                if not acquired:
                    return {'status': 'busy', 'message': '活动正在更新'}
                self.running.set()
                try:
                    previous = self.load()
                    now = utcnow().astimezone(ZONE)
                    results = dict(previous['sources'])
                    enabled = [s for s in self.config['sources'] if s.get('enabled')]
                    def gather(source):
                        self.progress = '正在检查：' + source['name']
                        try:
                            if source['parser'] == 'qq_search':
                                from .event_search import collect_search
                                return source['id'], collect_search(self, source, now, results.get(source['id'], {}))
                            rows, listed, errors, note = self.source_rows(source)
                            events, rejected = [], {}
                            for row in rows:
                                event, reason = normalize(row, source, now)
                                if event:
                                    events.append(event)
                                else:
                                    rejected[reason] = rejected.get(reason, 0) + 1
                            old = results.get(source['id'], {})
                            seen = {e['url'] for e in events}
                            retained = [dict(e, stale=True) for e in old.get('events', []) if e['url'] not in seen and
                                        stamp(e['end'], end=True) >= now - timedelta(days=120)]
                            return source['id'], {'checked': now.isoformat(), 'succeeded': now.isoformat(),
                                'status': 'partial' if errors or (listed > 80 and source['parser'] != 'reactor') else 'ok', 'listed': listed,
                                'parsed': len(rows), 'accepted': len(events), 'rejected': rejected,
                                'errors': errors, 'note': note, 'events': events + retained}
                        except (requests.RequestException, ValueError, KeyError, TypeError) as error:
                            old = results.get(source['id'], {})
                            return source['id'], {**old, 'checked': now.isoformat(), 'status': 'error',
                                'errors': [{'url': source['url'], 'error': type(error).__name__ + ': ' + str(error)[:350]}],
                                'events': [dict(e, stale=True) for e in old.get('events', [])]}
                    with ThreadPoolExecutor(max_workers=3) as pool:
                        for key, value in pool.map(gather, enabled):
                            results[key] = value
                    failed = sum(results[s['id']]['status'] != 'ok' for s in enabled)
                    state = {'finished': utcnow().astimezone(ZONE).isoformat(),
                             'status': 'partial' if failed else 'ok', 'sources': results}
                    atomic_text(self.path, json.dumps(state, ensure_ascii=False, indent=2))
                    for source in enabled:
                        folder = self.radar.materials_root / 'frontier' / 'beijing-events' / source['id'] / str(now.year) / f'{now.month:02}'
                        atomic_text(folder / 'raw.json', json.dumps(results[source['id']], ensure_ascii=False, indent=2))
                    return {'status': state['status'], 'sources': len(enabled), 'needs_attention': failed,
                            'events': len(self.view()['events'])}
                finally:
                    self.progress = ''
                    self.running.clear()

    def start(self):
        with self._start_lock:
            if self.running.is_set() or self.radar.is_collecting() or self.radar.personalizer.running.is_set() or self.radar.paper_library.running.is_set() or (self.radar.ranking_history and self.radar.ranking_history.running.is_set()):
                return False
            self.running.set()
            def run():
                try:
                    self.collect()
                finally:
                    self.running.clear()
            threading.Thread(target=run, name='beijing-events', daemon=True).start()
            return True

    def view(self):
        from .core import utcnow
        try:
            st = self.path.stat()
            file_stamp = (st.st_ino, st.st_size, st.st_mtime_ns)
        except FileNotFoundError:
            file_stamp = None
        minute_key = utcnow().astimezone(ZONE).strftime('%Y-%m-%d %H:%M')
        cache_key = (file_stamp, minute_key, self.config.get('verified_on', ''))
        cached = getattr(self, '_view_cache', None)
        if cached is not None and cached[0] == cache_key:
            return {**cached[1], **self.status()}
        state = self.load()
        rows = [e for s in state['sources'].values() for e in s.get('events', [])]
        merged = []
        for event in sorted(rows, key=lambda e: (not e.get('stale', False), e['authority']), reverse=True):
            key = re.sub(r'北京|beijing|20\d\d', '', title_key(event['title']), flags=re.I)
            start, end = stamp(event['start']), stamp(event['end'], end=True)
            day = start.date()
            # A bilingual title can place the same event name before or after its translation.
            words = re.findall(r'[a-z]{2,}', event['title'].casefold())
            phrases = set(zip(words, words[1:], words[2:]))
            venue = title_key(re.split(r'[，,]', event['venue'], maxsplit=1)[0])
            organizer = title_key(event['organizer'])
            match = next((e for e in merged if (e['_key'] == key and stamp(e['start']).date() == day) or
                          (event['registration_url'] and canonical_url(e['registration_url']) == canonical_url(event['registration_url']) and stamp(e['start']).date() == day) or
                          (len(event['start']) > 10 and len(e['start']) > 10 and
                           start == stamp(e['start']) and end == stamp(e['end'], end=True) and
                           phrases & e['_phrases'] and venue and e['_venue'] and
                           min(len(organizer), len(e['_organizer'])) >= 3 and
                           (organizer in e['_organizer'] or e['_organizer'] in organizer) and
                           (venue in e['_venue'] or e['_venue'] in venue))), None)
            if match:
                match['sources'].append({'name': event['source_name'], 'url': event['url'], 'checked': event['checked']})
                if event['fee'] != 'unknown' and match['fee'] == 'unknown':
                    match.update(fee=event['fee'], fee_label=event['fee_label'], tickets=event['tickets'], fee_source=event['url'])
                if not match['registration_url']:
                    match['registration_url'] = event['registration_url']
                match['requirements'] = list(dict.fromkeys(match['requirements'] + event['requirements']))
                match['restricted'] = match['restricted'] or event['restricted']
                match['notes'] = list(dict.fromkeys(match['notes'] + event.get('notes', [])))
                if start != stamp(match['start']) or end != stamp(match['end'], end=True):
                    match['notes'].append('其他渠道时间不同，请以活动官网或报名确认为准：' + event['source_name'])
                continue
            row = dict(event, _key=key, _phrases=phrases, _venue=venue, _organizer=organizer,
                       sources=[{'name': event['source_name'], 'url': event['url'], 'checked': event['checked']}],
                       notes=list(event.get('notes', [])), fee_source=event['url'])
            if row.get('stale'):
                row['notes'].append('本轮未重新确认此活动，保留上次资料。')
            row['past'] = stamp(row['end'], end=True) < utcnow().astimezone(ZONE)
            if row['registration_status'] != '已取消':
                if row['past']:
                    row['registration_status'] = '已结束'
                elif stamp(row['deadline']) and stamp(row['deadline']) < utcnow().astimezone(ZONE):
                    row['registration_status'] = '报名已截止'
                elif row['restricted'] and row['registration_status'] not in CLOSED_STATES:
                    row['registration_status'] = '需审核 / 核对资格'
            row['date_label'] = stamp(row['start']).strftime('%m月%d日') + (stamp(row['start']).strftime(' %H:%M') if len(row['start']) > 10 else '')
            row['time_unknown'] = len(row['start']) == 10
            if row['mode'] == '线上 + 北京线下' and not any('整体活动周期' in note for note in row['notes']):
                row['notes'].append('日期为整体活动周期，北京线下场次和入场资格请核对原文。')
            row['end_label'] = stamp(row['end']).strftime('%m月%d日 %H:%M') if len(row['end']) > 10 else stamp(row['end']).strftime('%m月%d日')
            row['deadline_label'] = stamp(row['deadline']).strftime('%m月%d日 %H:%M') if stamp(row['deadline']) else ''
            merged.append(row)
        companies = {s['id']: s.get('company', '') for s in self.config['sources']}
        for event in merged:
            event.update(event_facets(event, companies.get(event['source_id'], '')))
            if event['restricted'] and event['registration_status'] == '查看报名页':
                event['registration_status'] = '需审核 / 核对资格'
        channels = [dict(s, health=state['sources'].get(s['id'], {})) for s in self.config['sources'] if not s.get('retired')]
        groups = {'automatic': [], 'manual': [], 'pending': []}
        for source in channels:
            health = source['health'].get('status')
            group = 'manual' if not source.get('enabled') or health in ('error', 'partial') else 'automatic' if health == 'ok' else 'pending'
            groups[group].append(source)
        search_leads = []
        seen_leads = set()
        month = utcnow().astimezone(ZONE).strftime('%Y-%m')
        for source in channels:
            if source['health'].get('query_month') != month:
                continue
            for lead in source['health'].get('leads', []):
                url = safe_url(lead.get('url', ''))
                if not url or url in seen_leads:
                    continue
                seen_leads.add(url)
                search_leads.append(dict(lead, url=url, stale=source['health'].get('status') != 'ok'))
        result = {'events': sorted(merged, key=lambda e: stamp(e['start'])), 'channels': channels, 'channel_groups': groups,
                  'search_leads': search_leads,
                  'needs_attention': sum(s['health'].get('status') in ('partial', 'error') for s in channels if s.get('enabled')),
                  'verified_on': self.config.get('verified_on', ''), 'finished': state['finished'], 'status': state['status']}
        self._view_cache = (cache_key, result)
        return {**result, **self.status()}
