from datetime import date
from html import unescape
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from .personalization import fingerprint
from .topics import canonical_url, plain, safe_url, title_key

CALENDAR = 'https://events.linuxfoundation.org/calendar/cloud-native-devops-conferences/'
OFFICIAL_HOSTS = {
    'events.linuxfoundation.org', 'www.lfopensource.cn', 'cncf.io', 'www.cncf.io', 'www.usenix.org',
    'platformcon.com', 'sanfrancisco.platformcon.com', 'www.containerdays.io', 'www.kubecrash.io',
    'www.cloudnative.ai', 'cloud-native.rejekts.io', 'promcon.io',
}
CONFERENCES = re.compile(
    r'kubecon|cloud\s*native|openinfra|opennexus|open nexus|srecon|sre kaigi|sre next|'
    r'platformcon|promcon|agnt(?:con|summit)|mcpcon|kubecrash|containerdays|kubernetes community day',
    re.I)
REGIONS = {
    'United States': ('北美', 'America/New_York'), 'Canada': ('北美', 'America/Toronto'),
    'Spain': ('欧洲', 'Europe/Madrid'), 'France': ('欧洲', 'Europe/Paris'),
    'Germany': ('欧洲', 'Europe/Berlin'), 'United Kingdom': ('欧洲', 'Europe/London'),
    'Netherlands': ('欧洲', 'Europe/Amsterdam'), 'Italy': ('欧洲', 'Europe/Rome'),
    'Poland': ('欧洲', 'Europe/Warsaw'), 'Switzerland': ('欧洲', 'Europe/Zurich'),
    'Japan': ('日本', 'Asia/Tokyo'), 'China': ('中国', 'Asia/Shanghai'),
    'India': ('印度', 'Asia/Kolkata'), 'Singapore': ('亚洲', 'Asia/Singapore'),
}
CITY_ZONES = {'san francisco': 'America/Los_Angeles', 'seattle': 'America/Los_Angeles',
              'los angeles': 'America/Los_Angeles', 'salt lake city': 'America/Denver',
              'new orleans': 'America/Chicago', 'chicago': 'America/Chicago'}


def edition_path(url):
    parts = urlsplit(canonical_url(url))
    return re.sub(r'-20\d{2}(?=/|$)', '', parts.path)


def calendar_events(html, today):
    candidates = {}
    page = BeautifulSoup(html, 'html.parser')
    for script in page.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or '')
        except ValueError:
            continue
        if isinstance(data, dict) and data.get('@type') == 'ItemList':
            candidates = data
            break
    items = candidates.get('itemListElement')
    if not isinstance(items, list) or not items or len(items) != candidates.get('numberOfItems'):
        raise ValueError('官方日历条目数无法核对')
    rows = []
    for entry in items:
        item = entry.get('item', {})
        name, href = unescape(item.get('name', '')).strip(), safe_url(item.get('url'))
        if not href or urlsplit(href).scheme != 'https' or item.get('eventStatus', '').endswith('EventCancelled'):
            continue
        if canonical_url(href) == 'https://usenix.org/conference/srecon':
            if match := re.match(r'SREcon(\d{2}) Americas\b', name):
                href = f'https://www.usenix.org/conference/srecon{match[1]}americas'
        path = edition_path(href)
        parent_path = path.split('/co-located-events/', 1)[0] if '/co-located-events/' in path else ''
        if not CONFERENCES.search(name) and not (parent_path and CONFERENCES.search(parent_path)):
            continue
        try:
            start = date.fromisoformat(item['startDate'][:10])
            end = date.fromisoformat((item.get('endDate') or item['startDate'])[:10])
        except (KeyError, ValueError, TypeError):
            continue
        if end < start or end.year < today.year - 1 or start.year > today.year + 3:
            continue
        location = item.get('location') or []
        if isinstance(location, dict):
            location = [location]
        place = next((p for p in location if p.get('@type') == 'Place'), {})
        address = place.get('address') or {}
        if not isinstance(address, dict):
            address = {}
        city = address.get('addressLocality') or place.get('name') or ''
        country = address.get('addressCountry') or ''
        region, zone = REGIONS.get(country, (country or ('线上' if location and not place else '待公布'), 'UTC'))
        if not city:
            city = '线上' if region == '线上' else '地点待公布'
        zone = CITY_ZONES.get(city.casefold(), zone)
        slug = re.sub(r'[^a-z0-9]+', '-', re.sub(r'\b20\d{2}\b', '', name.casefold())).strip('-')[:75].rstrip('-')
        ident = f"{slug}-{start.year}-{fingerprint([title_key(name), start.year, city.casefold()])[:8]}"
        rows.append({'id': ident, 'name': name, 'city': city, 'region': region, 'zone': zone, 'url': href,
                     'start': start.isoformat(), 'end': end.isoformat(), 'calendar_source': CALENDAR,
                     'description': plain(item.get('description') or '')[:900], 'parent_path': parent_path})
    return rows


def same_edition(first, second):
    if first['start'][:4] != second['start'][:4]:
        return False
    if canonical_url(first['url']) == canonical_url(second['url']):
        return first['start'] == second['start'] or title_key(first['name']) == title_key(second['name'])
    hosts = {urlsplit(canonical_url(e['url'])).hostname for e in (first, second)}
    return bool(
        hosts == {'events.linuxfoundation.org'} and edition_path(first['url']) == edition_path(second['url'])
        or title_key(first['name']) == title_key(second['name']) and first['city'].casefold() == second['city'].casefold()
    )


def official_links(html, url, event, include_recordings):
    page = BeautifulSoup(html, 'html.parser')
    main = page.select_one('main') or page
    base = urlsplit(url)
    event_path = base.path.rstrip('/')
    found = {}
    supplements = {}
    parser = ''
    for link in main.select('a[href]'):
        href = safe_url(urljoin(url, link['href']))
        if not href or urlsplit(href).scheme != 'https':
            continue
        parts = urlsplit(href)
        path = parts.path.rstrip('/')
        label = ' '.join(link.get_text(' ', strip=True).casefold().split())
        if parts.hostname == base.hostname and path.startswith(event_path + '/'):
            subpath = path[len(event_path) + 1:]
            if subpath in ('program/schedule', 'schedule') or (base.hostname == 'www.usenix.org' and subpath == 'program'):
                found.setdefault('主会', href)
                if base.hostname == 'www.usenix.org':
                    parser = 'usenix'
            elif subpath in ('co-located-events/cncf-hosted-co-located-schedule',
                             'co-located-events/sponsor-hosted-co-located-schedule'):
                title = 'CNCF 同场专题' if '/cncf-hosted-' in subpath else '赞助方同场专题'
                found.setdefault(title, href)
        if include_recordings and re.search(r'recordings|watch the|view.*video|回放|录像', label):
            if parts.hostname in {'www.youtube.com', 'youtube.com', 'youtu.be', 'www.bilibili.com'}:
                supplements.setdefault('官方回放入口', href)
        if re.search(r'view.*schedule|event schedule|official schedule|full agenda|日程|议程', label):
            if parts.hostname.endswith(('.sched.com', '.sessionize.com')):
                supplements.setdefault('官方外部议程', href)
        if parts.hostname == base.hostname and path and path != event_path and (
            re.search(r'/(?:agenda|program(?:me)?|schedule|talks|sessions)(?:/|$)', path)
            and re.fullmatch(r'(?:view (?:the )?)?(?:full )?(?:schedule|agenda|program(?:me)?|talks|sessions)|会议议程|日程', label)
        ):
            if base.hostname == 'www.kubecrash.io' and not re.search(r'\bfall\b', label) and ' fall ' in event['name'].casefold():
                continue
            supplements.setdefault('主办方议程', href)
    return dict(sorted(found.items(), key=lambda item: item[0] != '主会')), supplements, parser
